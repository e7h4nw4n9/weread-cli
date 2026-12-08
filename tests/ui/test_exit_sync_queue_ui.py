"""离书零阻塞返回、同书重开衔接、书架补传避让、5 秒有界退出与登出本地收口 UI 回归测试。"""

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from time import monotonic, time

import httpx
import pytest
from test_decoupled_reader_sync_ui import (
    MultiChapterSyncServer,
    _attach_clock,
    visible_messages,
    wait_for_chapter,
)
from textual.pilot import Pilot
from textual_image._terminal import CellSize, get_cell_size
from textual_image.renderable.tgp import Image as TGPRenderable

from weread_cli.account.account import AccountService
from weread_cli.account.credentials import Credentials, CredentialStore
from weread_cli.storage.progress import ProgressStore
from weread_cli.terminal import terminal
from weread_cli.ui.app import WereadApp
from weread_cli.ui.library import LibraryScreen
from weread_cli.ui.reader import ReaderScreen


class MultiBookExitServer(MultiChapterSyncServer):
    """支持多本书（bookId 1 与 2）、按书门控读/写与请求追踪的真实 HTTP 传输桩。"""

    def __init__(self) -> None:
        """初始化两本书的云端进度与独立门控。"""
        super().__init__()
        self.clouds: dict[str, dict[str, int | float]] = {
            "1": dict(self.cloud),
            "2": {
                "chapterUid": 2,
                "chapterOffset": self.sources["2"].index("你好"),
                "updateTime": time() - 100,
                "progress": 17,
            },
        }
        self.book_read_gates: dict[str, tuple[asyncio.Event, asyncio.Event]] = {}
        self.book_progress_gates: dict[str, tuple[asyncio.Event, asyncio.Event]] = {}
        self.expire_web_for_books: set[str] = set()
        self.expire_key_for_books: set[str] = set()
        self.book_writes: list[tuple[str, dict[str, object]]] = []
        self.getprogress_books: list[str] = []
        self.chapter_fetches: list[tuple[str, str]] = []
        self.book_ids = ("1", "2")
        self.encoded_books: dict[str, str] = {}
        from weread_cli.weread.chapter_protocol import encode_id

        for bid in self.book_ids:
            self.encoded_books[encode_id(bid)] = bid

    def _decode_book_id(self, raw: object) -> str:
        """将编码或明文书籍标识 raw 还原为 '1'/'2'。"""
        text = str(raw)
        return self.encoded_books.get(text, text)

    async def respond(self, request: httpx.Request) -> httpx.Response:
        """按 request 路由两本书的书架、目录、正文、云端进度与写回请求。"""
        path = request.url.path
        if self.offline:
            raise httpx.ConnectError("offline", request=request)
        if path == "/r/weread-skills":
            return httpx.Response(503)
        if path.endswith("getLoginUid"):
            return httpx.Response(200, json={"uid": "login-uid"})
        if path.endswith("getLoginInfo"):
            return httpx.Response(200, json={})
        if path.startswith("/web/reader/"):
            raw = path.rsplit("/", 1)[1]
            encoded_book, encoded_ch = raw.split("k", 1)
            bid = self._decode_book_id(encoded_book)
            uid = self.encoded_uids[encoded_ch]
            self.requests.append((request.method, f"reader:{bid}:{uid}"))
            state = {
                "reader": {
                    "psvts": f"state-{bid}-{uid}",
                    "bookInfo": {"bookId": bid, "version": 3},
                    "currentChapter": {"chapterUid": int(uid), "chapterIdx": int(uid) - 1},
                    "token": f"token-{bid}-{uid}",
                }
            }
            return httpx.Response(
                200, text=f"<script>window.__INITIAL_STATE__={json.dumps(state)};</script>"
            )
        if path.startswith("/web/book/chapter/"):
            name = path.rsplit("/", 1)[1]
            body = json.loads(request.content)
            bid = self._decode_book_id(body["b"])
            uid = self.encoded_uids[body["c"]]
            self.requests.append((request.method, f"chapter:{bid}:{uid}:{name}"))
            self.chapter_fetches.append((bid, uid))
            if name == "e_2":
                return httpx.Response(200, json={})
            return httpx.Response(200, text=self.parts[uid][("e_0", "e_1", "e_3").index(name)])
        if path == "/web/login/renewal":
            self.requests.append((request.method, path))
            if self.expire_web_for_books:
                return httpx.Response(200, json={"errCode": -2012})
            return httpx.Response(200, json={"succ": 1})
        if path == "/web/book/read":
            body = json.loads(request.content)
            bid = self._decode_book_id(body["b"])
            self.requests.append((request.method, f"read:{bid}"))
            self.writes.append(body)
            self.book_writes.append((bid, body))
            gate = self.book_read_gates.get(bid) or self.read_gate
            if gate is not None:
                gate[0].set()
                await gate[1].wait()
            if bid in self.expire_web_for_books:
                return httpx.Response(200, json={"errCode": -2012})
            uid = self.encoded_uids.get(str(body["c"]), str(body["c"]))
            self.clouds[bid].update(
                chapterUid=int(uid), chapterOffset=int(body["co"]), updateTime=time()
            )
            return httpx.Response(200, json={"succ": 1})
        if path == "/api/agent/gateway":
            payload = json.loads(request.content)
            api = payload["api_name"]
            self.requests.append((request.method, api))
            if api == "/shelf/sync":
                return httpx.Response(
                    200,
                    json={
                        "books": [
                            {"bookId": "1", "title": "离书测试书一", "readUpdateTime": 200},
                            {"bookId": "2", "title": "离书测试书二", "readUpdateTime": 100},
                        ]
                    },
                )
            if api == "/book/chapterinfo":
                return httpx.Response(
                    200,
                    json={
                        "chapters": [
                            {"chapterUid": 2, "title": "第一章", "level": 1},
                            {"chapterUid": 3, "title": "第二章", "level": 1},
                            {"chapterUid": 4, "title": "第三章", "level": 1},
                        ]
                    },
                )
            if api == "/book/getprogress":
                bid = str(payload["bookId"])
                self.getprogress_books.append(bid)
                if self.fail_sync_presend:
                    raise httpx.ConnectError("sync-offline", request=request)
                gate = self.book_progress_gates.get(bid) or self.progress_gate
                if gate is not None:
                    gate[0].set()
                    await gate[1].wait()
                if bid in self.expire_key_for_books:
                    return httpx.Response(401)
                return httpx.Response(200, json={"bookId": bid, "book": self.clouds[bid]})
            if api == "/_list":
                return httpx.Response(200, json={})
        return await super().respond(request)


@asynccontextmanager
async def exit_sync_app(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    server: MultiBookExitServer,
) -> AsyncIterator[tuple[WereadApp, Pilot[None], ProgressStore]]:
    """通过 tmp_path 与 monkeypatch 隔离本机状态，结合 server 启动带有两本书书架的真实 WereadApp。"""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(terminal, "Image", TGPRenderable)
    monkeypatch.setattr(get_cell_size, "_result", CellSize(8, 16), raising=False)
    monkeypatch.setattr(ReaderScreen, "PREFETCH_DELAY_SECONDS", 5.0)
    credentials = CredentialStore()
    credentials.save(Credentials(vid="reader", skey="session", api_key="key"))
    store = ProgressStore(tmp_path / "progress.sqlite3")
    app = WereadApp(AccountService(credentials, httpx.MockTransport(server.respond)), store)
    async with app.run_test(size=(100, 40)) as pilot:
        async with asyncio.timeout(10):
            while not (isinstance(app.screen, LibraryScreen) and not app.screen.loading_books):
                await pilot.pause(0.02)
        yield app, pilot, store


async def _wait_for_library(app: WereadApp, pilot: Pilot[None], *, timeout: float = 5.0) -> None:
    """在 timeout 秒内通过 pilot 等待 app 前台屏幕回到 LibraryScreen。"""
    async with asyncio.timeout(timeout):
        while not isinstance(app.screen, LibraryScreen):
            await pilot.pause(0.02)


async def test_escape_returns_to_library_immediately_without_killing_inflight_60s_sync(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """按 Esc 返回书架零阻塞且立即销毁会话渲染缓存；不强杀已在途的 60 秒同步，离书增量在其后同书串行上传。"""
    server = MultiBookExitServer()
    async with exit_sync_app(tmp_path, monkeypatch, server) as (app, pilot, store):
        await pilot.press("enter")
        page = await wait_for_chapter(app, pilot, "2")
        reader = next(screen for screen in app.screen_stack if isinstance(screen, ReaderScreen))
        now = _attach_clock(reader, page, 100.0)

        # 1. 触发满 60 秒在线自动回传并卡在 /web/book/read（中途刷新活动避免触发 60 秒空闲阈值截断）。
        gate_60_entered, gate_60_release = asyncio.Event(), asyncio.Event()
        server.book_read_gates["1"] = (gate_60_entered, gate_60_release)
        now[0] += 30.4
        reader.reading_clock.activity()
        now[0] += 30.0
        reader.tick_reading_time()
        await asyncio.wait_for(gate_60_entered.wait(), 5)
        assert len(server.book_writes) == 1 and server.book_writes[0][1]["rt"] == 60

        # 2. 在 60 秒同步仍在途时，用户继续翻页并再读 5.3 秒后按 Esc 返回书架。
        await pilot.press("l")
        await pilot.pause(0.05)
        now[0] += 5.3
        started = monotonic()
        await pilot.press("escape")
        await _wait_for_library(app, pilot, timeout=1.5)
        elapsed = monotonic() - started

        # UI 零阻塞返回书架，且会话临时渲染 PDF/PNG 已立即销毁。
        assert elapsed < 1.0
        assert isinstance(app.screen, LibraryScreen)
        render_root = tmp_path / ".cache" / "weread-cli" / "render"
        assert not list(render_root.rglob("*.pdf")) if render_root.exists() else True
        assert not list(render_root.rglob("*.png")) if render_root.exists() else True
        # 在途 60 秒同步仍存活未被强杀，且第二笔离书 5 秒同步必须等其完成后再发出。
        assert len(server.book_writes) == 1

        # 3. 放行 60 秒同步后，离书 5 秒同步顺次执行并完成；0.7 秒小数余量留作 local。
        server.book_read_gates.pop("1", None)
        gate_60_release.set()
        await asyncio.wait_for(app.workers.wait_for_complete(), 10)

        assert [write["rt"] for _, write in server.book_writes] == [60, 5]
        records = store.time_intervals("reader", "1")
        accepted = sorted(item.seconds for item in records if item.status == "accepted")
        local = [item.seconds for item in records if item.status == "local"]
        assert accepted == [5.0, 60.0]
        assert sum(local) == pytest.approx(0.7)
        assert all(item.status != "current" for item in records)


async def test_background_exit_sync_failure_notifies_on_bookshelf_and_preserves_time_locally(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """离书后台回传失败时经统一浮层在书架提示用户，且冻结在线秒数转为本地保留不丢失。"""
    server = MultiBookExitServer()
    async with exit_sync_app(tmp_path, monkeypatch, server) as (app, pilot, store):
        await pilot.press("enter")
        page = await wait_for_chapter(app, pilot, "2")
        reader = next(screen for screen in app.screen_stack if isinstance(screen, ReaderScreen))
        now = _attach_clock(reader, page, 100.0)

        await pilot.press("l")
        await pilot.pause(0.05)
        now[0] += 4.2
        server.fail_sync_presend = True

        started = monotonic()
        await pilot.press("escape")
        await _wait_for_library(app, pilot, timeout=1.5)
        assert monotonic() - started < 1.0

        await asyncio.wait_for(app.workers.wait_for_complete(), 10)
        await pilot.pause(0.05)

        assert any("失败" in text or "本地保留" in text for text in visible_messages(app))
        records = store.time_intervals("reader", "1")
        assert all(item.status == "local" for item in records)
        assert sum(item.seconds for item in records) == pytest.approx(4.2)


async def test_reopening_same_book_waits_for_inflight_exit_sync_and_hits_raw_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """书架快速重开同一本书前须等待在途离书任务完成，防止误判云端状态并命中原始阅读缓存。"""
    server = MultiBookExitServer()
    async with exit_sync_app(tmp_path, monkeypatch, server) as (app, pilot, store):
        await pilot.press("enter")
        page = await wait_for_chapter(app, pilot, "2")
        reader = next(screen for screen in app.screen_stack if isinstance(screen, ReaderScreen))
        now = _attach_clock(reader, page, 100.0)

        await pilot.press("l")
        await pilot.pause(0.05)
        now[0] += 6.2
        gate_entered, gate_release = asyncio.Event(), asyncio.Event()
        server.book_read_gates["1"] = (gate_entered, gate_release)

        await pilot.press("escape")
        await _wait_for_library(app, pilot, timeout=1.5)
        await asyncio.wait_for(gate_entered.wait(), 5)
        assert len(server.book_writes) == 1 and server.book_writes[0][1]["rt"] == 6

        # 在离书回传尚未收口时立即重开同一本书：不得提前拉取 /book/getprogress。
        server.getprogress_books.clear()
        server.chapter_fetches.clear()
        await pilot.press("enter")
        await pilot.pause(0.1)
        assert server.getprogress_books == []

        # 放行离书回传后，重开流程衔接继续并命中本地原始缓存（不重拉章节正文）。
        server.book_read_gates.pop("1", None)
        gate_release.set()
        reopened = await wait_for_chapter(app, pilot, "2", exclude=page)
        assert reopened.document.from_cache is False
        assert server.chapter_fetches == []
        records = store.time_intervals("reader", "1")
        assert [item.seconds for item in records if item.status == "accepted"] == [6.0]


async def test_library_pending_sync_skips_active_exit_book_and_other_book_opens_freely(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """书架补传跳过在途离书书籍但照常补传其他书；打开异书不被前书离书任务阻塞。"""
    from weread_cli.core.models import Book, Chapter, ChapterDocument
    from weread_cli.reading.source_positions import prepare_document
    from weread_cli.sync.position_sync import PositionSync

    server = MultiBookExitServer()
    async with exit_sync_app(tmp_path, monkeypatch, server) as (app, pilot, store):
        library = app.screen
        assert isinstance(library, LibraryScreen)

        # 先为书籍 2 落盘一笔待同步位置并预存原始缓存，使书架补传可对其直接同步。
        book2 = Book("reader", "2", "离书测试书二")
        ch2 = Chapter("2", "第一章")
        doc2 = await library.provider.get_chapter(book2, ch2, prefer_cache=False)
        anchor2 = prepare_document(doc2.source, doc2.format).anchor_from_source(
            doc2.source.index("你好")
        )
        PositionSync(library.provider, store, book2).record(
            ChapterDocument(book2, ch2, doc2.source, doc2.format), anchor2, updated_at=time() - 5
        )
        assert store.pending_position("reader", "2") is not None

        # 打开书籍 1，翻页并读 3 秒，卡住书籍 1 的离书写回后按 Esc 返回书架。
        await pilot.press("enter")
        page1 = await wait_for_chapter(app, pilot, "2")
        reader1 = next(screen for screen in app.screen_stack if isinstance(screen, ReaderScreen))
        now = _attach_clock(reader1, page1, 100.0)
        await pilot.press("l")
        await pilot.pause(0.05)
        now[0] += 3.1
        gate1_entered, gate1_release = asyncio.Event(), asyncio.Event()
        server.book_read_gates["1"] = (gate1_entered, gate1_release)

        await pilot.press("escape")
        await _wait_for_library(app, pilot, timeout=1.5)
        await asyncio.wait_for(gate1_entered.wait(), 5)

        # 书架恢复时自动补传书籍 2，同时跳过正在离书回传的书籍 1（书籍 1 仍仅 1 笔在途写回）。
        async with asyncio.timeout(5):
            while store.pending_position("reader", "2") is not None:
                await pilot.pause(0.02)
        assert [bid for bid, _ in server.book_writes if bid == "1"] == ["1"]
        assert [bid for bid, _ in server.book_writes if bid == "2"] == ["2"]

        # 书籍 1 仍在途离书时，选择打开书籍 2 不被前书离书任务阻塞（不等待前书 5 秒重开上限即可进入书籍 2 阅读页）。
        try:
            started = monotonic()
            await pilot.press("down", "enter")
            async with asyncio.timeout(2.0):
                while not any(
                    isinstance(screen, ReaderScreen) and screen.book.book_id == "2"
                    for screen in app.screen_stack
                ):
                    await pilot.pause(0.02)
            assert monotonic() - started < 2.0
            assert app.exit_sync_queue.is_active("reader", "1")

            page2 = await wait_for_chapter(app, pilot, "2", exclude=page1)
            assert page2.document.book.book_id == "2"
            assert app.exit_sync_queue.is_active("reader", "1")
        finally:
            # 放行书籍 1 离书任务，避免任意断言失败时退出阶段误触离书超时。
            server.book_read_gates.pop("1", None)
            gate1_release.set()
        await asyncio.wait_for(app.exit_sync_queue.wait_for_book("reader", "1", timeout=5.0), 5)
        assert [
            item.seconds
            for item in store.time_intervals("reader", "1")
            if item.status == "accepted"
        ] == [3.0]


async def test_quit_drains_current_reader_and_previous_exit_syncs_within_budget(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """按 q 退出程序时先冻结当前阅读页并在 5 秒总预算内等待当前书与前序在途离书任务全部收口再关闭连接池。"""
    server = MultiBookExitServer()
    async with exit_sync_app(tmp_path, monkeypatch, server) as (app, pilot, store):
        # 1. 书籍 1 翻页阅读 4 秒后离书，卡住其后台离书任务。
        await pilot.press("enter")
        page1 = await wait_for_chapter(app, pilot, "2")
        reader1 = next(screen for screen in app.screen_stack if isinstance(screen, ReaderScreen))
        now1 = _attach_clock(reader1, page1, 100.0)
        await pilot.press("l")
        await pilot.pause(0.05)
        now1[0] += 4.2
        gate1_entered, gate1_release = asyncio.Event(), asyncio.Event()
        server.book_read_gates["1"] = (gate1_entered, gate1_release)
        await pilot.press("escape")
        await _wait_for_library(app, pilot, timeout=1.5)
        await asyncio.wait_for(gate1_entered.wait(), 5)

        # 2. 打开书籍 2 翻页阅读 7 秒，随后触发正常退出并在 0.15 秒后放行书籍 1。
        await pilot.press("down", "enter")
        page2 = await wait_for_chapter(app, pilot, "2", exclude=page1)
        reader2 = next(screen for screen in app.screen_stack if isinstance(screen, ReaderScreen))
        now2 = _attach_clock(reader2, page2, 200.0)
        await pilot.press("l")
        await pilot.pause(0.05)
        now2[0] += 7.4

        async def release_book1_soon() -> None:
            """短暂延迟后放行书籍 1，验证退出前确实等待在途离书任务完成。"""
            await asyncio.sleep(0.15)
            server.book_read_gates.pop("1", None)
            gate1_release.set()

        releaser = asyncio.create_task(release_book1_soon())
        try:
            await app.action_quit()
        finally:
            await releaser

        assert [
            item.seconds
            for item in store.time_intervals("reader", "1")
            if item.status == "accepted"
        ] == [4.0]
        assert [
            item.seconds
            for item in store.time_intervals("reader", "2")
            if item.status == "accepted"
        ] == [7.0]


async def test_quit_enforces_five_second_total_budget_across_all_books(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """多本在途离书任务卡死时，按 q 退出严格共用 5 秒总预算收口；已入意图标 unknown，未入意图标 local。"""
    server = MultiBookExitServer()
    async with exit_sync_app(tmp_path, monkeypatch, server) as (app, pilot, store):
        # 1. 书籍 1 卡在 /web/book/read（已落盘写入意图）。
        await pilot.press("enter")
        page1 = await wait_for_chapter(app, pilot, "2")
        reader1 = next(screen for screen in app.screen_stack if isinstance(screen, ReaderScreen))
        now1 = _attach_clock(reader1, page1, 100.0)
        await pilot.press("l")
        await pilot.pause(0.05)
        now1[0] += 5.0
        gate1_entered, gate1_release = asyncio.Event(), asyncio.Event()
        server.book_read_gates["1"] = (gate1_entered, gate1_release)
        await pilot.press("escape")
        await _wait_for_library(app, pilot, timeout=1.5)
        await asyncio.wait_for(gate1_entered.wait(), 5)

        # 2. 书籍 2 打开并阅读 3 秒，随后把书籍 2 的 /book/getprogress 卡住（尚未入意图）并按 q 退出。
        await pilot.press("down", "enter")
        page2 = await wait_for_chapter(app, pilot, "2", exclude=page1)
        reader2 = next(screen for screen in app.screen_stack if isinstance(screen, ReaderScreen))
        now2 = _attach_clock(reader2, page2, 200.0)
        await pilot.press("l")
        await pilot.pause(0.05)
        now2[0] += 3.0
        gate2_entered, gate2_release = asyncio.Event(), asyncio.Event()
        server.book_progress_gates["2"] = (gate2_entered, gate2_release)

        started = monotonic()
        try:
            await app.action_quit()
        finally:
            gate1_release.set()
            gate2_release.set()
        elapsed = monotonic() - started

        assert 4.7 <= elapsed < 6.0
        assert not app.exit_sync_queue.is_active("reader", "1")
        assert not app.exit_sync_queue.is_active("reader", "2")
        book1_records = store.time_intervals("reader", "1")
        book2_records = store.time_intervals("reader", "2")
        assert any(item.seconds == 5.0 and item.status == "unknown" for item in book1_records)
        assert any(item.seconds == 3.0 and item.status == "local" for item in book2_records)
        assert all(item.status != "current" for item in book1_records + book2_records)


@pytest.mark.parametrize("mode", ["logout", "session_expired"])
async def test_logout_and_session_expired_cancel_exit_queue_without_network_writes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    """主动登出与网页会话失效取消全部在途离书联网任务并将未报时长仅本地保留，绝不发起联网写入。"""
    from weread_cli.ui.session_recovery import SessionExpired

    server = MultiBookExitServer()
    async with exit_sync_app(tmp_path, monkeypatch, server) as (app, pilot, store):
        # 1. 书籍 1 离书后卡在发送前（/book/getprogress），尚未写入云端。
        await pilot.press("enter")
        page1 = await wait_for_chapter(app, pilot, "2")
        reader1 = next(screen for screen in app.screen_stack if isinstance(screen, ReaderScreen))
        now1 = _attach_clock(reader1, page1, 100.0)
        await pilot.press("l")
        await pilot.pause(0.05)
        now1[0] += 4.5
        gate1_entered, gate1_release = asyncio.Event(), asyncio.Event()
        server.book_progress_gates["1"] = (gate1_entered, gate1_release)
        await pilot.press("escape")
        await _wait_for_library(app, pilot, timeout=1.5)
        await asyncio.wait_for(gate1_entered.wait(), 5)

        # 2. 打开书籍 2 并阅读 6.5 秒，然后触发主动登出或会话失效。
        await pilot.press("down", "enter")
        page2 = await wait_for_chapter(app, pilot, "2", exclude=page1)
        reader2 = next(screen for screen in app.screen_stack if isinstance(screen, ReaderScreen))
        now2 = _attach_clock(reader2, page2, 200.0)
        await pilot.press("l")
        await pilot.pause(0.05)
        now2[0] += 6.5

        try:
            if mode == "logout":
                await app.logout()
            else:
                await app.on_session_expired(SessionExpired(reader2))
        finally:
            gate1_release.set()

        assert server.book_writes == []
        assert not app.exit_sync_queue.is_active("reader", "1")
        assert not app.exit_sync_queue.is_active("reader", "2")
        book1_records = store.time_intervals("reader", "1")
        book2_records = store.time_intervals("reader", "2")
        assert all(item.status == "local" for item in book1_records)
        assert all(item.status == "local" for item in book2_records)
        assert sum(item.seconds for item in book1_records) == pytest.approx(4.5)
        assert sum(item.seconds for item in book2_records) == pytest.approx(6.5)


async def test_escape_under_external_sqlite_lock_degrades_gracefully_without_crashing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """外部 SQLite 写锁期间按 Esc 离书不崩溃、不伪造保存成功，并在解锁后保留未保存时长待补写。"""
    import sqlite3

    server = MultiBookExitServer()
    async with exit_sync_app(tmp_path, monkeypatch, server) as (app, pilot, store):
        await pilot.press("enter")
        page = await wait_for_chapter(app, pilot, "2")
        reader = next(screen for screen in app.screen_stack if isinstance(screen, ReaderScreen))
        now = _attach_clock(reader, page, 100.0)
        now[0] += 5.4

        writer = sqlite3.connect(store.path)
        writer.execute("BEGIN IMMEDIATE")
        try:
            await pilot.press("escape")
            await _wait_for_library(app, pilot, timeout=1.5)
            assert store.unsaved_time
            assert server.book_writes == []
        finally:
            writer.rollback()
            writer.close()

        store.flush_time_checkpoints()
        assert not store.unsaved_time
        records = store.time_intervals("reader", "1")
        assert sum(item.seconds for item in records) == pytest.approx(5.4)


@pytest.mark.parametrize("kind", ["web", "key"])
async def test_background_exit_sync_auth_expiry_on_library_triggers_credential_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    """离书返回书架后，后台离书同步遇网页会话或 API Key 失效时更新状态、弹错并自动触发书架凭据修复流程。"""
    from textual.widgets import Static

    from weread_cli.ui.login import ApiKeyScreen

    server = MultiBookExitServer()
    async with exit_sync_app(tmp_path, monkeypatch, server) as (app, pilot, _store):
        await pilot.press("enter")
        page = await wait_for_chapter(app, pilot, "2")
        reader = next(screen for screen in app.screen_stack if isinstance(screen, ReaderScreen))
        now = _attach_clock(reader, page, 100.0)
        await pilot.press("l")
        await pilot.pause(0.05)
        now[0] += 4.2

        gate_entered, gate_release = asyncio.Event(), asyncio.Event()
        if kind == "web":
            server.book_read_gates["1"] = (gate_entered, gate_release)
        else:
            server.book_progress_gates["1"] = (gate_entered, gate_release)

        await pilot.press("escape")
        await _wait_for_library(app, pilot, timeout=1.5)
        await asyncio.wait_for(gate_entered.wait(), 5)
        assert isinstance(app.screen, LibraryScreen)

        if kind == "web":
            server.expire_web_for_books.add("1")
        else:
            server.expire_key_for_books.add("1")
        server.book_read_gates.pop("1", None)
        server.book_progress_gates.pop("1", None)
        gate_release.set()

        async with asyncio.timeout(5):
            if kind == "web":
                while not (len(app.screen_stack) == 1 and app.query_one("#login").display):
                    await pilot.pause(0.02)
            else:
                while not isinstance(app.screen, ApiKeyScreen):
                    await pilot.pause(0.02)
        await pilot.pause(0.05)

        if kind == "web":
            assert app.account.web_status == "已失效"
            assert "需要扫码登录" in str(app.query_one("#account-status", Static).content)
            assert any("登录已失效" in text for text in visible_messages(app))
        else:
            assert app.account.key_status == "已失效"
            assert isinstance(app.screen, ApiKeyScreen)
            assert any("API Key 已失效" in text for text in visible_messages(app))


@pytest.mark.parametrize("kind", ["web", "key"])
async def test_background_exit_sync_auth_expiry_does_not_interrupt_another_open_book(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    """后台离书同步遇认证失效时，若用户已打开另一本书阅读，仅更新账号状态并弹错，绝不打断当前阅读。"""
    from weread_cli.ui.login import ApiKeyScreen

    server = MultiBookExitServer()
    async with exit_sync_app(tmp_path, monkeypatch, server) as (app, pilot, _store):
        await pilot.press("enter")
        page1 = await wait_for_chapter(app, pilot, "2")
        reader1 = next(screen for screen in app.screen_stack if isinstance(screen, ReaderScreen))
        now = _attach_clock(reader1, page1, 100.0)
        await pilot.press("l")
        await pilot.pause(0.05)
        now[0] += 4.2

        gate_entered, gate_release = asyncio.Event(), asyncio.Event()
        if kind == "web":
            server.book_read_gates["1"] = (gate_entered, gate_release)
        else:
            server.book_progress_gates["1"] = (gate_entered, gate_release)

        await pilot.press("escape")
        await _wait_for_library(app, pilot, timeout=1.5)
        await asyncio.wait_for(gate_entered.wait(), 5)

        # 用户已切入书籍 2 阅读。
        await pilot.press("down", "enter")
        page2 = await wait_for_chapter(app, pilot, "2", exclude=page1)
        assert page2.document.book.book_id == "2"

        # 放行书籍 1 的后台离书认证失效结果：绝不打断书籍 2 阅读。
        if kind == "web":
            server.expire_web_for_books.add("1")
        else:
            server.expire_key_for_books.add("1")
        server.book_read_gates.pop("1", None)
        server.book_progress_gates.pop("1", None)
        gate_release.set()
        await asyncio.wait_for(app.exit_sync_queue.wait_for_book("reader", "1", timeout=5.0), 5)
        await pilot.pause(0.05)

        assert app.screen is page2
        assert page2.is_attached and not page2.closing
        if kind == "web":
            assert app.account.web_status == "已失效"
            assert any("登录已失效" in text for text in visible_messages(app))
        else:
            assert app.account.key_status == "已失效"
            assert any("API Key 已失效" in text for text in visible_messages(app))

        # 退出书籍 2 返回书架后，由书架恢复路径正常接管凭据修复。
        await pilot.press("escape")
        async with asyncio.timeout(5):
            if kind == "web":
                while not (len(app.screen_stack) == 1 and app.query_one("#login").display):
                    await pilot.pause(0.02)
            else:
                while not isinstance(app.screen, ApiKeyScreen):
                    await pilot.pause(0.02)
        await pilot.pause(0.05)
