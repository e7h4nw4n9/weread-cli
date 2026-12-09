"""真实 Pilot、SQLite 和原生书页下的停稳同步与有界离书。"""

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
from textual_image.renderable.tgp import Image as TGPRenderable

from weread_cli.account.account import AccountService
from weread_cli.account.credentials import Credentials, CredentialStore
from weread_cli.storage.progress import ProgressStore
from weread_cli.terminal import terminal
from weread_cli.ui.app import WereadApp
from weread_cli.ui.graphics_screen import GraphicsScreen
from weread_cli.ui.library import LibraryScreen


class CloudServer:
    """HTTP 服务场景：只替换外部请求，所有账号/阅读/存储流程真实执行。"""

    def __init__(self, image_source: str = "") -> None:
        """image_source 为可选插图；初始化真实多页样本、云端位置及故障开关。"""
        self.fixture = json.loads((Path(__file__).parents[1] / "fixtures/chapter.json").read_text())
        # 多页真实协议样本：翻页后才产生需要同步的新阅读位置。
        source = self.fixture["source"].replace(
            "</body>", "<p>" + "阅读同步样本。" * 800 + "</p>" + image_source + "</body>"
        )
        characters = list(base64.b64encode(source.encode()).decode().rstrip("="))
        length = len(characters)
        tail_size = min(4, (length + 9) // 10)
        digits = "".join(
            str(int(f"{ord(character):b}", 4)) for character in reversed(characters[-tail_size:])
        )
        modulus = length - tail_size - 2
        width = len(str(modulus))
        positions = []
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
        self.fixture["source"] = source
        self.fixture["parts"] = [md5(part.encode()).hexdigest() + part for part in fragments]
        self.cloud = {
            "chapterUid": 2,
            "chapterOffset": self.fixture["source"].index("你好"),
            "updateTime": time() - 100,
            "progress": 17,
        }
        self.writes: list[dict[str, str | int]] = []
        self.offline = False
        self.empty_shelf = False
        self.hang = False
        self.refuse = False
        self.started = asyncio.Event()

    async def respond(self, request: httpx.Request) -> httpx.Response:
        """按 request 返回真实端点形态，仅 /read 模拟写入、拒绝或无回执。"""
        if self.offline:
            raise httpx.ConnectError("offline", request=request)
        path = request.url.path
        if path == "/api/userInfo":
            return httpx.Response(200, json={})
        if path == "/api/skills/apikeyGet":
            return httpx.Response(200, json={"apikey": "key"})
        if path == "/web/login/renewal":
            return httpx.Response(200, json={"succ": 1})
        if path.startswith("/web/reader/"):
            return httpx.Response(
                200,
                text="window.__INITIAL_STATE__="
                + json.dumps(
                    {
                        "reader": {
                            "psvts": "state",
                            "bookInfo": {"bookId": "1", "version": 1},
                            "currentChapter": {"chapterUid": 2, "chapterIdx": 1},
                        }
                    }
                ),
            )
        if path.startswith("/web/book/chapter/"):
            name = path.rsplit("/", 1)[1]
            return (
                httpx.Response(200, json={})
                if name == "e_2"
                else httpx.Response(
                    200, text=self.fixture["parts"][("e_0", "e_1", "e_3").index(name)]
                )
            )
        if path == "/web/book/read":
            body = json.loads(request.content)
            self.writes.append(body)
            self.started.set()
            if self.hang:
                await asyncio.Future[None]()
            if self.refuse:
                return httpx.Response(200, json={"errCode": -1000})
            assert "rt" not in body
            self.cloud.update(chapterUid=2, chapterOffset=body["co"], updateTime=time())
            return httpx.Response(200, json={"succ": 1})
        assert path == "/api/agent/gateway"
        api = json.loads(request.content)["api_name"]
        if api == "/shelf/sync":
            return httpx.Response(
                200, json={"books": [] if self.empty_shelf else [{"bookId": "1", "title": "书"}]}
            )
        if api == "/book/chapterinfo":
            return httpx.Response(200, json={"chapters": [{"chapterUid": 2, "title": "章"}]})
        if api == "/book/getprogress":
            return httpx.Response(200, json={"bookId": "1", "book": self.cloud})
        assert api == "/_list"
        return httpx.Response(200, json={})


@asynccontextmanager
async def sync_app(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    server: CloudServer,
    *,
    quit_sync_timeout: float = WereadApp.QUIT_SYNC_TIMEOUT_SECONDS,
) -> AsyncIterator[tuple[WereadApp, Pilot[None], ProgressStore]]:
    """tmp_path 隔离真实文件，monkeypatch 仅设置测试终端，server 为外部 HTTP。"""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(terminal, "Image", TGPRenderable)
    credentials = CredentialStore()
    credentials.save(Credentials(vid="reader", skey="session", api_key="key"))
    store = ProgressStore(tmp_path / "progress.sqlite3")
    app = WereadApp(
        AccountService(credentials, httpx.MockTransport(server.respond)),
        store,
        quit_sync_timeout=quit_sync_timeout,
    )
    async with app.run_test(size=(100, 40)) as pilot:
        await pilot.pause()
        yield app, pilot, store


async def open_page(app: WereadApp, pilot: Pilot[None]) -> GraphicsScreen:
    """通过 pilot 选书，并等待 app 中真实图形页显示。"""
    await pilot.press("enter")
    async with asyncio.timeout(15):
        while not (
            isinstance(app.screen, GraphicsScreen)
            and not app.screen.rendering
            and app.screen.picture.image is not None
        ):
            await pilot.pause(0.02)
    assert isinstance(app.screen, GraphicsScreen)
    return app.screen


async def test_idle_sync_and_reflow_do_not_create_additional_reading_events(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """翻页仅本地落盘不自动回传，恢复及重排不增加写入，按 s 才手动同步并核实无待同步状态。"""
    server = CloudServer()
    async with sync_app(tmp_path, monkeypatch, server) as (app, pilot, store):
        screen = await open_page(app, pilot)
        from textual.widgets import Footer, Header, Static

        text = str(screen.query_one("#graphics-status", Static).content)
        assert "第 " in text and not any(word in text for word in ("字号", "行距", "同步"))
        assert not screen.query(Header) and not screen.query(Footer)
        assert not server.writes and store.pending_position("reader", "1") is None
        await pilot.press("l")
        saved = store.load("reader", "1")
        assert saved is not None and store.pending_position("reader", "1") is not None
        await pilot.press("plus", "shift+up")
        await asyncio.wait_for(app.workers.wait_for_complete(), 15)
        assert store.load("reader", "1") == saved
        assert not server.writes
        await pilot.press("s")
        await asyncio.wait_for(server.started.wait(), 5)
        await asyncio.wait_for(app.workers.wait_for_complete(), 15)
        assert len(server.writes) == 1 and screen.sync is not None
        assert store.pending_position("reader", "1") is None
        assert store.sync_receipt("reader", "1") is not None
        await pilot.press("s")
        await asyncio.wait_for(app.workers.wait_for_complete(), 5)
        assert len(server.writes) == 1


async def test_leave_flush_is_bounded_and_restart_retains_unknown_intent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """离书零阻塞返回书架，后台离书任务取消仍保留待确认意图；重启不重复发未知报文。"""
    server = CloudServer()
    async with sync_app(tmp_path, monkeypatch, server, quit_sync_timeout=0.08) as (
        app,
        pilot,
        store,
    ):
        await open_page(app, pilot)
        await pilot.press("l")
        server.hang = True
        await pilot.press("escape")
        async with asyncio.timeout(5):
            while not isinstance(app.screen, LibraryScreen):
                await pilot.pause(0.02)
        await asyncio.wait_for(server.started.wait(), 5)
        assert store.pending_position("reader", "1", attempt=True) is not None
    server.hang = False
    async with sync_app(tmp_path, monkeypatch, server) as (app, pilot, store):
        await asyncio.wait_for(app.workers.wait_for_complete(), 15)
        assert len(server.writes) == 1
        assert store.pending_position("reader", "1", attempt=True) is not None


@pytest.mark.parametrize("removed_from_shelf", [False, True])
async def test_offline_position_is_automatically_uploaded_after_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, removed_from_shelf: bool
) -> None:
    """离线先本地保存，重启在书架核实云端后自动补传，不使用重启时间作为阅读时间。"""
    server = CloudServer()
    async with sync_app(tmp_path, monkeypatch, server) as (app, pilot, store):
        await open_page(app, pilot)
        await pilot.press("l")
        saved = store.load("reader", "1")
        server.offline = True
        await pilot.press("escape")
        await asyncio.wait_for(app.workers.wait_for_complete(), 10)
        assert isinstance(app.screen, LibraryScreen)
        assert store.pending_position("reader", "1") is not None and not server.writes
    server.offline = False
    server.empty_shelf = removed_from_shelf
    async with sync_app(tmp_path, monkeypatch, server) as (app, _, store):
        await asyncio.wait_for(app.workers.wait_for_complete(), 15)
        assert len(server.writes) == 1
        assert store.pending_position("reader", "1") is None
        assert store.load("reader", "1") == saved


async def test_explicit_refusal_waits_for_s_instead_of_automatic_resend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """服务拒绝后离书不重发，重新选书时 s 才执行显式重试。"""
    server = CloudServer()
    server.refuse = True
    async with sync_app(tmp_path, monkeypatch, server) as (app, pilot, store):
        await open_page(app, pilot)
        await pilot.press("l", "s")
        await asyncio.wait_for(app.workers.wait_for_complete(), 10)
        assert len(server.writes) == 1
        await pilot.press("escape")
        await asyncio.wait_for(app.workers.wait_for_complete(), 10)
        assert len(server.writes) == 1 and store.pending_position("reader", "1") is not None
        server.refuse = False
        await open_page(app, pilot)
        await pilot.press("s")
        await asyncio.wait_for(app.workers.wait_for_complete(), 10)
        assert len(server.writes) == 2 and store.pending_position("reader", "1") is None


async def test_first_reading_creates_pending_but_reopening_does_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """首次显示正文属于阅读事件；已有本地位置的自动恢复不产生新事件。"""
    server = CloudServer()
    server.cloud = {}
    async with sync_app(tmp_path, monkeypatch, server) as (app, pilot, store):
        await open_page(app, pilot)
        pending = store.pending_position("reader", "1")
        assert pending is not None
        await pilot.press("escape")
        await asyncio.wait_for(app.workers.wait_for_complete(), 10)
        await open_page(app, pilot)
        assert store.pending_position("reader", "1") == pending


async def test_online_time_rotates_current_interval_and_reports_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """真实 Pilot 进入书页，60 秒轮换后新秒独立保存，未知回执显示右上角消息。"""
    from textual.widgets import Static

    from weread_cli.ui.reader import ReaderScreen
    from weread_cli.ui.task_messages import MessageHost

    class TimeServer(CloudServer):
        """沿用真实正文边界，仅增加时长报文分支。"""

        async def respond(self, request: httpx.Request) -> httpx.Response:
            """request 的时长报告返回空回执，禁止将位置匹配视为时长接收。"""
            if request.url.path == "/web/getConfig":
                return httpx.Response(200, json={"token": "actual-token"})
            if request.url.path == "/web/book/read" and "rt" in json.loads(request.content):
                body = json.loads(request.content)
                self.writes.append(body)
                self.cloud.update(chapterOffset=body["co"], updateTime=time())
                return httpx.Response(200, json={})
            return await super().respond(request)

    server = TimeServer()
    async with sync_app(tmp_path, monkeypatch, server) as (app, pilot, store):
        await open_page(app, pilot)
        await pilot.press("l")
        reader = next(screen for screen in app.screen_stack if isinstance(screen, ReaderScreen))
        reader.reading_clock.advance()
        reader.reading_clock.total = 60.9
        old = reader.time_interval
        reader.tick_reading_time()
        await asyncio.wait_for(app.workers.wait_for_complete(), 15)
        await pilot.pause()
        records = store.time_intervals("reader", "1")
        assert reader.time_interval != old
        assert next(item for item in records if item.interval_id == old).status == "unknown"
        assert len([body for body in server.writes if "rt" in body]) == 1
        assert any(
            "时长待确认" in str(widget.content)
            for host in app.screen.query(MessageHost)
            for widget in host.query(Static)
        )
        reader.reading_clock.total += 1.25
        reader.flush_reading_time()
        assert (
            next(
                item for item in store.time_intervals("reader", "1") if item.interval_id == old
            ).seconds
            == 60
        )
        assert any(
            item.interval_id == reader.time_interval and item.seconds >= 1.25
            for item in store.time_intervals("reader", "1")
        )
