"""通过界面与 HTTP 边界验证书架单栏、直接阅读及选书取消。"""

import json
import asyncio
from pathlib import Path

import pytest
import httpx
from textual_image._terminal import CellSize, get_cell_size
from textual_image.renderable.tgp import Image as TGPRenderable
from weread_tui.terminal import terminal
from weread_tui.ui.graphics_screen import GraphicsScreen
from textual.app import App
from textual.widgets import Label, ListItem, Static

from weread_tui.account.account import AccountService
from weread_tui.ui.app import WereadApp
from weread_tui.account.credentials import Credentials
from weread_tui.account.credentials import CredentialStore
from weread_tui.weread.chapter_protocol import encode_id
from weread_tui.ui.library import LibraryScreen
from weread_tui.ui.reader import ReaderScreen


@pytest.fixture(autouse=True)
def graphical_terminal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """仅隔离终端系统能力和真实用户缓存目录。"""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(terminal, "Image", TGPRenderable)
    monkeypatch.setattr(get_cell_size, "_result", CellSize(8, 16), raising=False)


async def test_selecting_book_opens_reading_without_a_catalogue_pane() -> None:
    """回车直读首章，章节列表仅供阅读页切章，不在书架显示。"""
    fixture = json.loads((Path(__file__).parents[1] / "fixtures/chapter.json").read_text())
    def respond(request: httpx.Request) -> httpx.Response:
        """根据 request 提供独立样本，不调用真实账号或书籍。"""
        path = request.url.path
        if path.startswith("/web/reader/"):
            uid = "c9" if path.endswith("k" + encode_id("c9")) else "c8"
            return httpx.Response(200, text="window.__INITIAL_STATE__=" + json.dumps({"reader": {
                "psvts": "state", "bookInfo": {"bookId": "b1"}, "currentChapter": {"chapterUid": uid}}}))
        if path.startswith("/web/book/chapter/"):
            endpoint = path.rsplit("/", 1)[1]
            return httpx.Response(200, json={}) if endpoint == "e_2" else httpx.Response(
                200, text=fixture["parts"][("e_0", "e_1", "e_3").index(endpoint)])
        if path == "/api/userInfo":
            return httpx.Response(200, json={})
        data = json.loads(request.content)
        if data["api_name"] == "/shelf/sync":
            return httpx.Response(200, json={"books": [{"bookId": "b1", "title": "示例书"}]})
        if data["api_name"] == "/book/chapterinfo":
            assert data["bookId"] == "b1"
            return httpx.Response(200, json={"chapters": [
                {"chapterUid": "c8", "title": "第一部分", "level": 1},
                {"chapterUid": "c9", "title": "中文章节", "level": 2},
            ]})
        return httpx.Response(200, json={})

    store = CredentialStore()
    store.save(Credentials(vid="reader", skey="session", api_key="wrk-test"))
    app = WereadApp(AccountService(store, httpx.MockTransport(respond)))
    async with app.run_test(size=(100, 40)) as pilot:
        await pilot.pause()
        assert not app.screen.query("#chapters")
        await pilot.press("enter")
        await pilot.pause()
        await asyncio.wait_for(app.workers.wait_for_complete(), 15)
        assert isinstance(app.screen, GraphicsScreen)
        assert "第一部分" in str(app.screen.query_one("#graphics-status", Static).content)
        assert app.screen.document is not None
        await pilot.press("]")
        await pilot.pause()
        await asyncio.wait_for(app.workers.wait_for_complete(), 15)
        assert "中文章节" in str(app.screen.query_one("#graphics-status", Static).content)
        await pilot.press("escape")
        assert isinstance(app.screen, LibraryScreen)
        await pilot.press("q")
        assert not app.is_running


async def test_selecting_another_book_cancels_previous_catalogue() -> None:
    """前一本书目录未返回时仍可切书，旧请求取消且不会打开错误书籍。"""
    first_pending = asyncio.Event()
    first_cancelled = asyncio.Event()

    async def respond(request: httpx.Request) -> httpx.Response:
        """按 request 模拟第一本慢、第二本快；无正文权限只显示可解释错误。"""
        if request.method == "GET":
            return httpx.Response(403)
        data = json.loads(request.content)
        if data["api_name"] == "/shelf/sync":
            return httpx.Response(200, json={"books": [
                {"bookId": "slow", "title": "第一本"}, {"bookId": "fast", "title": "第二本"},
            ]})
        if data.get("bookId") == "slow":
            first_pending.set()
            try:
                await asyncio.Future[None]()
            finally:
                first_cancelled.set()
        return httpx.Response(200, json={"chapters": [
            {"chapterUid": "fast-uid", "title": "第二本的章节"},
        ]})

    account = AccountService(CredentialStore(), httpx.MockTransport(respond))
    account.credentials = Credentials(vid="reader", api_key="wrk-test")
    app = App[None]()
    async with app.run_test(size=(100, 40)) as pilot:
        await app.push_screen(LibraryScreen(account))
        await pilot.pause()
        rows = list(app.screen.query("#books ListItem").results(ListItem))
        await pilot.click(rows[0])
        await asyncio.wait_for(first_pending.wait(), timeout=2)
        await pilot.click(rows[1])
        await asyncio.wait_for(first_cancelled.wait(), timeout=2)
        await pilot.pause()
        assert isinstance(app.screen, ReaderScreen)
        assert app.screen.chapter.title == "第二本的章节"
        assert not str(app.screen.query_one("#reading-status", Static).content)
