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


async def test_library_and_reader_lifecycle_logs_info_without_private_titles(tmp_path: Path) -> None:
    """书架加载、选书、章节加载与切章在 info 级别记录结构化日志且不含书名/章节名/凭据。"""
    from weread_tui.core import diagnostics

    assert diagnostics.configure(level="info")
    fixture = json.loads((Path(__file__).parents[1] / "fixtures/chapter.json").read_text())

    def respond(request: httpx.Request) -> httpx.Response:
        """为 request 提供独立样本，检验全链路 info 日志。"""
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
            return httpx.Response(200, json={"books": [{"bookId": "b1", "title": "绝密示例书"}]})
        if data["api_name"] == "/book/chapterinfo":
            return httpx.Response(200, json={"chapters": [
                {"chapterUid": "c8", "title": "绝密第一章", "level": 1},
                {"chapterUid": "c9", "title": "绝密第二章", "level": 2},
            ]})
        return httpx.Response(200, json={})

    store = CredentialStore()
    store.save(Credentials(vid="reader", skey="secret-session", api_key="wrk-secret"))
    app = WereadApp(AccountService(store, httpx.MockTransport(respond)))
    async with app.run_test(size=(100, 40)) as pilot:
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        await asyncio.wait_for(app.workers.wait_for_complete(), 15)
        await pilot.press("]")
        await pilot.pause()
        await asyncio.wait_for(app.workers.wait_for_complete(), 15)
        await pilot.press("escape")
        await pilot.press("q")

    content = (tmp_path / ".local/state/weread-tui/weread.log").read_text()
    for sensitive in ("绝密示例书", "绝密第一章", "绝密第二章", "secret-session", "wrk-secret"):
        assert sensitive not in content
    level_stages = {(line.split(" ", 3)[2], json.loads(line.split(" ", 3)[3])["stage"])
                    for line in content.splitlines() if line.strip()}
    assert {
        ("INFO", "account.restore"),
        ("INFO", "library.loaded"),
        ("INFO", "library.open_book"),
        ("INFO", "chapter.loaded"),
        ("INFO", "reader.chapter_change"),
        ("INFO", "render.completed"),
    } <= level_stages


async def test_library_errors_and_resume_fallbacks_are_logged(tmp_path: Path) -> None:
    """书架/目录失败与云端续读回退本地或章首均按级别记录且不泄露隐私。"""
    from weread_tui.core import diagnostics
    from weread_tui.core.models import Book, Chapter, ChapterDocument
    from weread_tui.reading.reading_resume import select_resume
    from weread_tui.reading.source_positions import prepare_document
    from weread_tui.storage.progress import ProgressStore
    from weread_tui.weread.provider import WereadProvider

    assert diagnostics.configure(level="warning")

    # 1. 书架加载失败 -> ERROR library.shelf
    shelf_account = AccountService(CredentialStore(), httpx.MockTransport(lambda request: httpx.Response(500, text="secret-500")))
    shelf_account.credentials = Credentials(vid="reader", api_key="wrk-secret")
    app = App[None]()
    async with app.run_test(size=(100, 40)) as pilot:
        await app.push_screen(LibraryScreen(shelf_account))
        await pilot.pause()
        await asyncio.wait_for(app.workers.wait_for_complete(), 10)

    # 2. 目录加载失败 -> ERROR library.open；云端进度失败且无本地位置 -> WARNING library.resume (fallback=start)
    def open_respond(request: httpx.Request) -> httpx.Response:
        """书架成功，目录返回 500 或云端进度返回 500。"""
        data = json.loads(request.content)
        if data["api_name"] == "/shelf/sync":
            return httpx.Response(200, json={"books": [
                {"bookId": "bad-cat", "title": "绝密坏目录书"},
                {"bookId": "no-cloud", "title": "绝密无云端书"},
            ]})
        if data["api_name"] == "/book/chapterinfo" and data.get("bookId") == "bad-cat":
            return httpx.Response(500, text="secret-cat-500")
        if data["api_name"] == "/book/chapterinfo":
            return httpx.Response(200, json={"chapters": [{"chapterUid": "c1", "title": "绝密章"}]})
        return httpx.Response(500, text="secret-progress-500")

    progress = ProgressStore(tmp_path / "progress.sqlite3")
    open_account = AccountService(CredentialStore(), httpx.MockTransport(open_respond))
    open_account.credentials = Credentials(vid="reader", api_key="wrk-secret")
    app2 = App[None]()
    async with app2.run_test(size=(100, 40)) as pilot:
        screen = LibraryScreen(open_account, progress=progress)
        await app2.push_screen(screen)
        await pilot.pause()
        await asyncio.wait_for(app2.workers.wait_for_complete(), 10)
        await screen.load_chapters(screen.books[0])
        await screen.load_chapters(screen.books[1])

    # 3. 云端进度失败且存在本地记录 -> WARNING library.resume (fallback=local)
    book = Book("reader", "local-book", "绝密本地书")
    doc = ChapterDocument(book, Chapter("c1", "绝密章"), "甲乙丙", "txt")
    progress.save(doc, prepare_document(doc.source, "txt").anchor_from_source(1), updated_at=100.0)
    offline_provider = WereadProvider(
        Credentials(vid="reader", api_key="wrk-secret"),
        httpx.MockTransport(lambda request: httpx.Response(500, text="secret-local-500")),
    )
    plan = await select_resume(offline_provider, progress, book)
    assert plan is not None

    content = (tmp_path / ".local/state/weread-tui/weread.log").read_text()
    for sensitive in ("secret-500", "secret-cat-500", "secret-progress-500", "secret-local-500", "wrk-secret", "绝密"):
        assert sensitive not in content
    entries = [(line.split(" ", 3)[2], json.loads(line.split(" ", 3)[3])) for line in content.splitlines() if line.strip()]
    level_stages = {(level, record["stage"]) for level, record in entries}
    assert {
        ("ERROR", "library.shelf"),
        ("ERROR", "library.open"),
        ("WARNING", "library.resume"),
    } <= level_stages
    fallbacks = {record.get("fallback") for level, record in entries if level == "WARNING" and record["stage"] == "library.resume"}
    assert fallbacks == {"start", "local"}
