"""阅读页翻页/切章/强刷解耦与满 60 秒 / 按 s 合并同步 UI 回归测试。"""

import asyncio
import base64
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from hashlib import md5
from pathlib import Path
from time import time

import httpx
import pytest
from textual.pilot import Pilot
from textual.widgets import Static
from textual_image._terminal import CellSize, get_cell_size
from textual_image.renderable.tgp import Image as TGPRenderable

from weread_tui.account.account import AccountService
from weread_tui.account.credentials import Credentials, CredentialStore
from weread_tui.reading.reading_clock import ReadingClock
from weread_tui.storage.progress import ProgressStore
from weread_tui.terminal import terminal
from weread_tui.ui.app import WereadApp
from weread_tui.ui.graphics_screen import GraphicsScreen
from weread_tui.ui.reader import ReaderScreen
from weread_tui.ui.task_messages import MessageHost
from weread_tui.weread.chapter_protocol import encode_id


def _encode_chapter_parts(source: str) -> list[str]:
    """将明文 HTML 正文 source 编码为微信读书 3 分片测试载荷。"""
    characters = list(base64.b64encode(source.encode()).decode().rstrip("="))
    length = len(characters)
    tail_size = min(4, (length + 9) // 10)
    digits = "".join(
        str(int(f"{ord(character):b}", 4)) for character in reversed(characters[-tail_size:])
    )
    modulus = length - tail_size - 2
    width = len(str(modulus))
    positions: list[int] = []
    for start in range(0, len(digits) - width, width):
        positions.extend(
            [
                int(digits[start : start + width]) % modulus,
                int(digits[start + 1 : start + width + 1]) % modulus,
            ]
        )
        if len(positions) == 10:
            break
    for index in range(0, len(positions), 2):
        left, right = positions[index : index + 2]
        for offset in (0, 1):
            characters[left + offset], characters[right + offset] = (
                characters[right + offset],
                characters[left + offset],
            )
    payload = "!" + "".join(characters)
    fragments = [
        payload[: len(payload) // 3],
        payload[len(payload) // 3 : 2 * len(payload) // 3],
        payload[2 * len(payload) // 3 :],
    ]
    return [md5(part.encode()).hexdigest() + part for part in fragments]


class MultiChapterSyncServer:
    """多章节真实 HTTP 传输桩：支持进度+时长写回、故障注入与同步门控。"""

    def __init__(self) -> None:
        """初始化 3 章多页测试正文、云端进度及请求记录。"""
        base = json.loads((Path(__file__).parents[1] / "fixtures/chapter.json").read_text())
        self.chapter_uids = ("2", "3", "4")
        self.encoded_uids = {encode_id(uid): uid for uid in self.chapter_uids}
        self.sources: dict[str, str] = {}
        self.parts: dict[str, list[str]] = {}
        for uid in self.chapter_uids:
            source = base["source"].replace(
                "</body>",
                f"<p>第{uid}章测试正文。" + f"章节{uid}连续阅读样本。" * 700 + "</p></body>",
            )
            self.sources[uid] = source
            self.parts[uid] = _encode_chapter_parts(source)
        self.cloud: dict[str, int | float] = {
            "chapterUid": 2,
            "chapterOffset": self.sources["2"].index("你好"),
            "updateTime": time() - 100,
            "progress": 17,
        }
        self.requests: list[tuple[str, str]] = []
        self.writes: list[dict[str, object]] = []
        self.offline = False
        self.fail_sync_presend = False
        self.read_gate: tuple[asyncio.Event, asyncio.Event] | None = None
        self.progress_gate: tuple[asyncio.Event, asyncio.Event] | None = None

    async def respond(self, request: httpx.Request) -> httpx.Response:
        """按 request 路由到书架、目录、正文、阅读页上下文、进度读回与写回端点。"""
        path = request.url.path
        if self.offline:
            raise httpx.ConnectError("offline", request=request)
        if path == "/api/userInfo":
            self.requests.append((request.method, path))
            return httpx.Response(200, json={})
        if path == "/api/skills/apikeyGet":
            self.requests.append((request.method, path))
            return httpx.Response(200, json={"apikey": "key"})
        if path == "/web/login/renewal":
            self.requests.append((request.method, path))
            return httpx.Response(200, json={"succ": 1})
        if path == "/web/getConfig":
            self.requests.append((request.method, path))
            return httpx.Response(200, json={"token": "timing-token"})
        if path.startswith("/web/reader/"):
            uid = self.encoded_uids[path.rsplit("k", 1)[1]]
            self.requests.append((request.method, f"reader:{uid}"))
            state = {
                "reader": {
                    "psvts": f"state-{uid}",
                    "bookInfo": {"bookId": "1", "version": 3},
                    "currentChapter": {"chapterUid": int(uid), "chapterIdx": int(uid) - 1},
                    "token": f"token-{uid}",
                }
            }
            return httpx.Response(
                200, text=f"<script>window.__INITIAL_STATE__={json.dumps(state)};</script>"
            )
        if path.startswith("/web/book/chapter/"):
            name = path.rsplit("/", 1)[1]
            uid = self.encoded_uids[json.loads(request.content)["c"]]
            self.requests.append((request.method, f"chapter:{uid}:{name}"))
            if name == "e_2":
                return httpx.Response(200, json={})
            return httpx.Response(200, text=self.parts[uid][("e_0", "e_1", "e_3").index(name)])
        if path == "/web/book/read":
            body = json.loads(request.content)
            self.requests.append((request.method, path))
            self.writes.append(body)
            if self.read_gate is not None:
                self.read_gate[0].set()
                await self.read_gate[1].wait()
            uid = self.encoded_uids.get(str(body["c"]), str(body["c"]))
            self.cloud.update(chapterUid=int(uid), chapterOffset=int(body["co"]), updateTime=time())
            return httpx.Response(200, json={"succ": 1})
        assert path == "/api/agent/gateway"
        api = json.loads(request.content)["api_name"]
        self.requests.append((request.method, api))
        if api == "/shelf/sync":
            return httpx.Response(200, json={"books": [{"bookId": "1", "title": "多章同步书"}]})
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
            if self.fail_sync_presend:
                raise httpx.ConnectError("sync-offline", request=request)
            if self.progress_gate is not None:
                self.progress_gate[0].set()
                await self.progress_gate[1].wait()
            return httpx.Response(200, json={"bookId": "1", "book": self.cloud})
        assert api == "/_list"
        return httpx.Response(200, json={})


@asynccontextmanager
async def open_reader_app(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    server: MultiChapterSyncServer,
    *,
    prefetch_delay: float = 5.0,
) -> AsyncIterator[tuple[WereadApp, Pilot[None], ProgressStore, ReaderScreen, GraphicsScreen]]:
    """通过 tmp_path 与 monkeypatch 隔离本机状态，用 server 启动真实应用并按 prefetch_delay 设定预取延迟。"""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(terminal, "Image", TGPRenderable)
    monkeypatch.setattr(get_cell_size, "_result", CellSize(8, 16), raising=False)
    monkeypatch.setattr(ReaderScreen, "PREFETCH_DELAY_SECONDS", prefetch_delay)
    credentials = CredentialStore()
    credentials.save(Credentials(vid="reader", skey="session", api_key="key"))
    store = ProgressStore(tmp_path / "progress.sqlite3")
    app = WereadApp(AccountService(credentials, httpx.MockTransport(server.respond)), store)
    async with app.run_test(size=(100, 40)) as pilot:
        await pilot.pause()
        await pilot.press("enter")
        page = await wait_for_chapter(app, pilot, "2")
        reader = next(screen for screen in app.screen_stack if isinstance(screen, ReaderScreen))
        yield app, pilot, store, reader, page


async def wait_for_chapter(
    app: WereadApp,
    pilot: Pilot[None],
    chapter_uid: str,
    *,
    exclude: GraphicsScreen | None = None,
) -> GraphicsScreen:
    """在 app/pilot 中等待目标章节 chapter_uid 的图形页完成排版并显示，exclude 排除旧图形页实例。"""
    async with asyncio.timeout(15):
        while not (
            isinstance(app.screen, GraphicsScreen)
            and app.screen is not exclude
            and app.screen.document.chapter.uid == chapter_uid
            and not app.screen.rendering
            and app.screen.picture.image is not None
        ):
            await pilot.pause(0.02)
    assert isinstance(app.screen, GraphicsScreen)
    return app.screen


def _attach_clock(reader: ReaderScreen, page: GraphicsScreen, start: float) -> list[float]:
    """为 reader 与 page 挂载以 start 起步的可控单调时钟并进入可读状态，返回单元素时间游标。"""
    now = [start]
    reader.reading_clock = ReadingClock(lambda: now[0])
    reader.reading_clock.frame(300, False)
    page.reading_clock = reader.reading_clock
    return now


def visible_messages(app: WereadApp) -> list[str]:
    """收集当前屏幕 MessageHost 中可见的全部任务与提示文案。"""
    return [
        str(widget.content)
        for host in app.screen.query(MessageHost)
        for widget in host.query(Static)
    ]


async def test_page_turn_chapter_switch_toc_jump_and_force_refresh_decoupled_from_sync(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """翻页/切章/目录跳转/强刷零回传请求、切章不阻塞且不中断在途同步、跨章与强刷均保留在线时长。"""
    server = MultiChapterSyncServer()
    async with open_reader_app(tmp_path, monkeypatch, server) as (app, pilot, store, reader, ch2):
        # 注入可控单调时钟，精确验证跨章连续累计与同章强刷保留时长。
        now = _attach_clock(reader, ch2, 100.0)
        initial_interval = reader.time_interval
        assert reader.sync is not None

        # 1. 翻页仅本地落盘，不触发任何云端同步或 5 秒定时器。
        server.requests.clear()
        await pilot.press("l")
        await pilot.pause(0.05)
        saved_ch2 = store.load("reader", "1")
        assert saved_ch2 is not None and saved_ch2.chapter_uid == "2"
        assert store.pending_position("reader", "1") is not None
        assert server.writes == []
        assert not any(ep in ("/web/book/read", "/book/getprogress") for _, ep in server.requests)

        # 在第 2 章累计 25.4 秒在线阅读时长。
        now[0] += 25.4
        reader.flush_reading_time()
        assert reader.time_ledger.online_seconds == pytest.approx(25.4)

        # 2. 启动一笔在途后台同步并阻塞在写回前，此时按 ] 切到第 3 章：
        #    切章必须零阻塞立即展示第 3 章、不取消在途同步、且不重置或关闭在线时长区间。
        entered, release = asyncio.Event(), asyncio.Event()
        server.progress_gate = (entered, release)
        inflight = asyncio.create_task(reader.synchronize())
        await asyncio.wait_for(entered.wait(), 3)
        try:
            await pilot.press("]")
            ch3 = await wait_for_chapter(app, pilot, "3", exclude=ch2)
            assert ch3.document.chapter.uid == "3"
            assert not inflight.done()
            assert reader.time_interval == initial_interval
            assert reader.time_ledger.online_seconds == pytest.approx(25.4)
            # 第 3 章本地阅读记录与待同步位置已立即落盘。
            saved_ch3 = store.load("reader", "1")
            assert saved_ch3 is not None and saved_ch3.chapter_uid == "3"
        finally:
            server.progress_gate = None
            release.set()
            await asyncio.wait_for(inflight, 5)

        # 3. 第 3 章继续累计 10.2 秒后，按 R 同章强刷：已累计 35.6 秒在线时长不得丢失或降级为 local。
        now[0] += 10.2
        reader.flush_reading_time()
        assert reader.time_ledger.online_seconds == pytest.approx(35.6)
        server.writes.clear()
        ch3.action_refresh_chapter()
        ch3_refreshed = await wait_for_chapter(app, pilot, "3", exclude=ch3)
        assert ch3_refreshed.document.chapter.uid == "3"
        assert reader.time_interval == initial_interval
        assert reader.time_ledger.online_seconds == pytest.approx(35.6)
        assert all(item.status != "local" for item in store.time_intervals("reader", "1"))
        assert server.writes == []

        # 4. 通过目录跳转到第 4 章：不发同步写回、不重置在线时长区间，在线累计继续跨越到第 4 章。
        await pilot.press("t")
        await pilot.pause(0.05)
        await pilot.press("j", "enter")
        ch4 = await wait_for_chapter(app, pilot, "4", exclude=ch3_refreshed)
        assert ch4.document.chapter.uid == "4"
        assert reader.time_interval == initial_interval
        assert reader.time_ledger.online_seconds == pytest.approx(35.6)
        assert server.writes == []
        now[0] += 5.0
        reader.flush_reading_time()
        assert reader.time_ledger.online_seconds == pytest.approx(40.6)

        # 5. 采用他端较新云端位置跳转（sync-cloud）时，旧在线区间必须隔离落为 local 并轮换新区间。
        assert ch4.reading_anchor is not None
        reader.sync.record(ch4.document, ch4.reading_anchor, updated_at=100.0)
        server.cloud.update(
            chapterUid=2,
            chapterOffset=server.sources["2"].index("你好"),
            updateTime=time() - 5,
            progress=17,
        )
        await reader.synchronize()
        adopted_page = await wait_for_chapter(app, pilot, "2", exclude=ch4)
        assert adopted_page.document.chapter.uid == "2"
        assert reader.time_interval != initial_interval
        records = store.time_intervals("reader", "1")
        old_record = next(item for item in records if item.interval_id == initial_interval)
        assert old_record.status == "local"
        assert old_record.seconds == pytest.approx(40.6)


async def test_sixty_second_auto_sync_rolls_back_with_backoff_and_isolates_offline_vs_online_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """满 60 秒合并上传最新位置与整数秒、发送前失败无损滚回并退避 60 秒；在线缓存直通、离线独立记本地。"""
    server = MultiChapterSyncServer()
    async with open_reader_app(tmp_path, monkeypatch, server) as (app, pilot, store, reader, ch2):
        # 1. 先切到第 3 章再切回第 2 章：第 2 章命中在线原始缓存（from_cache=False），零正文请求。
        await pilot.press("]")
        ch3 = await wait_for_chapter(app, pilot, "3", exclude=ch2)
        server.requests.clear()
        await pilot.press("[")
        ch2_cached = await wait_for_chapter(app, pilot, "2", exclude=ch3)
        assert not ch2_cached.document.from_cache
        assert not any(ep.startswith("chapter:2:") for _, ep in server.requests)

        now = _attach_clock(reader, ch2_cached, 200.0)

        # 2. 在线缓存章翻页并累计 60.75 秒，遇发送前瞬时失败 -> 60s 无损滚回，进入 60s 自动重试退避。
        await pilot.press("l")
        server.fail_sync_presend = True
        server.requests.clear()
        now[0] += 60.75
        reader.tick_reading_time()
        await asyncio.wait_for(app.workers.wait_for_complete(), 10)
        assert server.writes == []
        assert any(ep == "/book/getprogress" for _, ep in server.requests)
        assert reader.time_ledger.online_seconds == pytest.approx(60.75)
        assert all(item.status != "local" for item in store.time_intervals("reader", "1"))

        # 3. 退避窗口内（+59 秒）多次 tick 不得空转请求网络，同时累计的新秒数继续留在在线桶。
        server.requests.clear()
        for _ in range(59):
            now[0] += 1.0
            reader.reading_clock.activity()
            reader.tick_reading_time()
        await asyncio.wait_for(app.workers.wait_for_complete(), 5)
        assert server.requests == []
        assert reader.time_ledger.online_seconds == pytest.approx(119.75)

        # 4. 退避满 60 秒后恢复网络，自动触发合并上传：携带最新位置与全部 120 整数秒，0.75s 留在基线。
        server.fail_sync_presend = False
        now[0] += 1.0
        reader.reading_clock.activity()
        reader.tick_reading_time()
        await asyncio.wait_for(app.workers.wait_for_complete(), 10)
        assert len(server.writes) == 1
        assert server.writes[0]["rt"] == 120
        assert store.pending_position("reader", "1") is None
        assert reader.time_ledger.online_seconds == pytest.approx(0.75)

        # 5. 通过真实断网 + 强刷触发离线缓存降级（from_cache=True），累计 65.25s 仅记本地且零上报；
        #    离线期间按 s 不发写回且给出离线保留提示。
        server.offline = True
        ch2_cached.action_refresh_chapter()
        offline_page = await wait_for_chapter(app, pilot, "2", exclude=ch2_cached)
        assert offline_page.document.from_cache is True
        assert reader.provider.using_cache is True
        server.writes.clear()
        server.requests.clear()
        now[0] += 65.25
        reader.reading_clock.activity()
        reader.tick_reading_time()
        await asyncio.wait_for(app.workers.wait_for_complete(), 5)
        assert server.writes == []
        assert server.requests == []
        assert reader.time_ledger.online_seconds == pytest.approx(0.75)
        assert reader.time_ledger.offline_seconds == pytest.approx(65.25)
        assert reader.flush_reading_time()
        await pilot.press("s")
        await asyncio.wait_for(app.workers.wait_for_complete(), 5)
        await pilot.pause()
        assert server.writes == []
        assert server.requests == []
        assert any("暂无待同步进度" in text and "离线" in text for text in visible_messages(app))
        local_rows = [
            item for item in store.time_intervals("reader", "1") if item.status == "local"
        ]
        assert len(local_rows) == 1 and local_rows[0].seconds == pytest.approx(65.25)

        # 6. 恢复网络并强刷回到在线正文（from_cache=False），再累计 59.5s（0.75 + 59.5 = 60.25s）：
        #    仅上报 60s 在线秒，离线 65.25s 绝不混入。
        server.offline = False
        offline_page.action_refresh_chapter()
        recovered_page = await wait_for_chapter(app, pilot, "2", exclude=offline_page)
        assert recovered_page.document.from_cache is False
        now[0] += 59.5
        reader.reading_clock.activity()
        reader.tick_reading_time()
        await asyncio.wait_for(app.workers.wait_for_complete(), 10)
        assert len(server.writes) == 1
        online_write = server.writes[0]
        assert online_write["rt"] == 60
        assert reader.time_ledger.online_seconds == pytest.approx(0.25)
        local_rows_after = [
            item for item in store.time_intervals("reader", "1") if item.status == "local"
        ]
        assert sum(item.seconds for item in local_rows_after) == pytest.approx(65.25)


async def test_manual_s_uploads_progress_and_time_and_prompts_when_idle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """按 s 合并上传最新进度与在线整数秒（未翻页满 1 秒同样上传，可越过退避），无进度且不足 1 秒明确提示。"""
    server = MultiChapterSyncServer()
    async with open_reader_app(tmp_path, monkeypatch, server) as (app, pilot, store, reader, ch2):
        now = _attach_clock(reader, ch2, 300.0)

        # 1. 翻页 + 累计 12.6s 在线时长，按 s 合并单次上传位置与 rt=12，保留 0.6s 余量。
        await pilot.press("l")
        now[0] += 12.6
        await pilot.press("s")
        await asyncio.wait_for(app.workers.wait_for_complete(), 10)
        await pilot.pause()
        assert len(server.writes) == 1
        assert server.writes[0]["rt"] == 12
        assert store.pending_position("reader", "1") is None
        assert reader.time_ledger.online_seconds == pytest.approx(0.6)
        assert any("同步成功" in text for text in visible_messages(app))

        # 2. 紧接着再按 s（无待同步进度且仅 0.6s < 1s）：零网络请求并给出明确提示。
        server.requests.clear()
        await pilot.press("s")
        await asyncio.wait_for(app.workers.wait_for_complete(), 5)
        await pilot.pause()
        assert server.requests == []
        assert len(server.writes) == 1
        assert any(
            "暂无待同步进度" in text and "不足 1 秒" in text for text in visible_messages(app)
        )

        # 3. 未翻页但再累计 2.8s（0.6 + 2.8 = 3.4s >= 1s），按 s 立即上报 rt=3 并保留 0.4s 余量。
        now[0] += 2.8
        await pilot.press("s")
        await asyncio.wait_for(app.workers.wait_for_complete(), 10)
        await pilot.pause()
        assert len(server.writes) == 2
        assert server.writes[1]["rt"] == 3
        assert reader.time_ledger.online_seconds == pytest.approx(0.4)

        # 4. 满 60s 自动同步遇发送前失败进入退避后，按 s 手动触发不受退避限制，恢复后立即上传。
        server.fail_sync_presend = True
        now[0] += 60.0
        reader.reading_clock.activity()
        reader.tick_reading_time()
        await asyncio.wait_for(app.workers.wait_for_complete(), 10)
        assert len(server.writes) == 2
        assert reader.time_ledger.online_seconds == pytest.approx(60.4)
        server.fail_sync_presend = False
        now[0] += 5.0
        await pilot.press("s")
        await asyncio.wait_for(app.workers.wait_for_complete(), 10)
        assert len(server.writes) == 3
        assert server.writes[2]["rt"] == 65
        assert reader.time_ledger.online_seconds == pytest.approx(0.4)


@pytest.mark.parametrize("followup_kind", ["new_progress", "new_time", "nothing_new"])
async def test_manual_s_during_inflight_sync_follows_up_once_when_needed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    followup_kind: str,
) -> None:
    """按下 s 时已有同步在途：立即提示正在同步，前序完成后仅当仍有新进度或 ≥1s 未报时长才自动跟进一次。"""
    server = MultiChapterSyncServer()
    async with open_reader_app(tmp_path, monkeypatch, server) as (app, pilot, store, reader, ch2):
        now = _attach_clock(reader, ch2, 400.0)

        # 触发一笔在途的 60 秒后台同步，并卡在写回阶段。
        await pilot.press("l")
        entered, release = asyncio.Event(), asyncio.Event()
        server.read_gate = (entered, release)
        now[0] += 60.3
        reader.tick_reading_time()
        await asyncio.wait_for(entered.wait(), 5)
        assert reader.syncing
        assert len(server.writes) == 1 and server.writes[0]["rt"] == 60

        try:
            if followup_kind == "new_progress":
                await pilot.press("l")
                assert store.pending_position("reader", "1") is not None
            elif followup_kind == "new_time":
                now[0] += 3.5
            else:
                now[0] += 0.4

            await pilot.press("s")
            await pilot.pause()
            assert any("正在同步" in text for text in visible_messages(app))
        finally:
            server.read_gate = None
            release.set()

        await asyncio.wait_for(app.workers.wait_for_complete(), 10)
        await pilot.pause()
        assert any("同步成功" in text for text in visible_messages(app))
        assert store.pending_position("reader", "1") is None

        if followup_kind == "new_progress":
            assert len(server.writes) == 2
            assert server.writes[1]["co"] != server.writes[0]["co"]
        elif followup_kind == "new_time":
            assert len(server.writes) == 2
            assert server.writes[1]["rt"] == 3
            assert reader.time_ledger.online_seconds == pytest.approx(0.8)
        else:
            assert len(server.writes) == 1
            assert reader.time_ledger.online_seconds == pytest.approx(0.7)


async def test_same_page_lagged_readback_does_not_reload_graphics_screen_or_drop_online_time(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """单端停留同页遇到 /book/getprogress 读回滞后时，后续同步不得触发 sync-cloud 整章重载或降级在线时长。"""
    from weread_tui.sync import position_sync as sync_module

    class LaggingSamePageServer(MultiChapterSyncServer):
        """在第 2 次同页写回后模拟写后 3 次读回滞后返回旧 updateTime 的传输桩。"""

        def __init__(self) -> None:
            super().__init__()
            self.committed_cloud = dict(self.cloud)
            self.cloud_lagging = False
            self.write_count = 0

        async def respond(self, request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path == "/api/agent/gateway":
                payload = json.loads(request.content)
                if payload.get("api_name") == "/book/getprogress":
                    self.requests.append((request.method, "/book/getprogress"))
                    if not self.cloud_lagging:
                        self.cloud.update(self.committed_cloud)
                    return httpx.Response(200, json={"bookId": "1", "book": dict(self.cloud)})
            if path == "/web/book/read":
                body = json.loads(request.content)
                self.requests.append((request.method, path))
                self.writes.append(body)
                self.write_count += 1
                uid = self.encoded_uids.get(str(body["c"]), str(body["c"]))
                self.committed_cloud.update(
                    chapterUid=int(uid),
                    chapterOffset=int(body["co"]),
                    updateTime=int(body["ct"]),
                    progress=int(body["pr"]),
                )
                if not self.cloud_lagging:
                    self.cloud.update(self.committed_cloud)
                return httpx.Response(200, json={"succ": 1, "synckey": int(body["ct"])})
            return await super().respond(request)

    async def fast_sleep(_delay: float) -> None:
        """跳过退避复核真实等待。"""

    wall = [1_796_268_000.0]
    monkeypatch.setattr(sync_module, "time", lambda: wall[0])
    monkeypatch.setattr(asyncio, "sleep", fast_sleep)

    server = LaggingSamePageServer()
    server.cloud["updateTime"] = int(wall[0] - 120)
    server.committed_cloud["updateTime"] = int(wall[0] - 120)

    async with open_reader_app(tmp_path, monkeypatch, server, prefetch_delay=60.0) as (
        app,
        pilot,
        store,
        reader,
        page,
    ):
        now = _attach_clock(reader, page, 1000.0)
        assert page.reading_anchor is not None
        assert reader.sync is not None
        reader.sync.record(page.document, page.reading_anchor, updated_at=wall[0])

        # 第 1 轮满 60s 同步成功
        wall[0] += 30.0
        now[0] += 60.0
        reader.flush_reading_time()
        await reader.settle_current_time()
        assert app.screen is page

        # 第 2 轮同页滞后读回（本轮写后读回持续滞后返回旧 updateTime）
        server.cloud_lagging = True
        wall[0] += 60.0
        now[0] += 60.0
        reader.flush_reading_time()
        await reader.settle_current_time()
        assert app.screen is page

        # 第 3 轮同页前读回追平：不得销毁 GraphicsScreen、不得重拉章节、不得将 60s 时长降级为 local
        server.cloud_lagging = False
        server.requests.clear()
        wall[0] += 60.0
        now[0] += 60.0
        reader.flush_reading_time()
        await reader.settle_current_time()
        await pilot.pause(0.05)

        assert app.screen is page
        assert not any(p.startswith("chapter:2:") for _, p in server.requests)
        assert all(iv.status != "local" for iv in store.time_intervals("reader", "1"))
        assert len(server.writes) == 3
