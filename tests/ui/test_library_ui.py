"""通过界面与 HTTP 边界验证书架单栏、直接阅读及选书取消。"""

import asyncio
import json
from pathlib import Path

import httpx
import pytest
from textual import events
from textual.app import App
from textual.widgets import ListItem, ListView, Static
from textual_image.renderable.tgp import Image as TGPRenderable

from weread_cli.account.account import AccountService
from weread_cli.account.credentials import Credentials, CredentialStore
from weread_cli.terminal import terminal
from weread_cli.ui.app import WereadApp
from weread_cli.ui.graphics_screen import GraphicsScreen
from weread_cli.ui.library import LibraryScreen
from weread_cli.ui.reader import ReaderScreen
from weread_cli.weread.chapter_protocol import encode_id


@pytest.fixture(autouse=True)
def graphical_terminal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """仅隔离终端系统能力和真实用户缓存目录。"""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(terminal, "Image", TGPRenderable)


async def test_selecting_book_opens_reading_without_a_catalogue_pane() -> None:
    """回车直读首章，章节列表仅供阅读页切章，不在书架显示。"""
    fixture = json.loads((Path(__file__).parents[1] / "fixtures/chapter.json").read_text())

    def respond(request: httpx.Request) -> httpx.Response:
        """根据 request 提供独立样本，不调用真实账号或书籍。"""
        path = request.url.path
        if path.startswith("/web/reader/"):
            uid = "c9" if path.endswith("k" + encode_id("c9")) else "c8"
            return httpx.Response(
                200,
                text="window.__INITIAL_STATE__="
                + json.dumps(
                    {
                        "reader": {
                            "psvts": "state",
                            "bookInfo": {"bookId": "b1"},
                            "currentChapter": {"chapterUid": uid},
                        }
                    }
                ),
            )
        if path.startswith("/web/book/chapter/"):
            endpoint = path.rsplit("/", 1)[1]
            return (
                httpx.Response(200, json={})
                if endpoint == "e_2"
                else httpx.Response(
                    200, text=fixture["parts"][("e_0", "e_1", "e_3").index(endpoint)]
                )
            )
        if path == "/api/userInfo":
            return httpx.Response(200, json={})
        data = json.loads(request.content)
        if data["api_name"] == "/shelf/sync":
            return httpx.Response(200, json={"books": [{"bookId": "b1", "title": "示例书"}]})
        if data["api_name"] == "/book/chapterinfo":
            assert data["bookId"] == "b1"
            return httpx.Response(
                200,
                json={
                    "chapters": [
                        {"chapterUid": "c8", "title": "第一部分", "level": 1},
                        {"chapterUid": "c9", "title": "中文章节", "level": 2},
                    ]
                },
            )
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
            return httpx.Response(
                200,
                json={
                    "books": [
                        {"bookId": "slow", "title": "第一本"},
                        {"bookId": "fast", "title": "第二本"},
                    ]
                },
            )
        if data.get("bookId") == "slow":
            first_pending.set()
            try:
                await asyncio.Future[None]()
            finally:
                first_cancelled.set()
        return httpx.Response(
            200,
            json={
                "chapters": [
                    {"chapterUid": "fast-uid", "title": "第二本的章节"},
                ]
            },
        )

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


async def test_library_and_reader_lifecycle_logs_info_without_private_titles(
    tmp_path: Path,
) -> None:
    """书架加载、选书、章节加载与切章在 info 级别记录结构化日志且不含书名/章节名/凭据。"""
    from weread_cli.core import diagnostics

    assert diagnostics.configure(level="info")
    fixture = json.loads((Path(__file__).parents[1] / "fixtures/chapter.json").read_text())

    def respond(request: httpx.Request) -> httpx.Response:
        """为 request 提供独立样本，检验全链路 info 日志。"""
        path = request.url.path
        if path.startswith("/web/reader/"):
            uid = "c9" if path.endswith("k" + encode_id("c9")) else "c8"
            return httpx.Response(
                200,
                text="window.__INITIAL_STATE__="
                + json.dumps(
                    {
                        "reader": {
                            "psvts": "state",
                            "bookInfo": {"bookId": "b1"},
                            "currentChapter": {"chapterUid": uid},
                        }
                    }
                ),
            )
        if path.startswith("/web/book/chapter/"):
            endpoint = path.rsplit("/", 1)[1]
            return (
                httpx.Response(200, json={})
                if endpoint == "e_2"
                else httpx.Response(
                    200, text=fixture["parts"][("e_0", "e_1", "e_3").index(endpoint)]
                )
            )
        if path == "/api/userInfo":
            return httpx.Response(200, json={})
        data = json.loads(request.content)
        if data["api_name"] == "/shelf/sync":
            return httpx.Response(200, json={"books": [{"bookId": "b1", "title": "绝密示例书"}]})
        if data["api_name"] == "/book/chapterinfo":
            return httpx.Response(
                200,
                json={
                    "chapters": [
                        {"chapterUid": "c8", "title": "绝密第一章", "level": 1},
                        {"chapterUid": "c9", "title": "绝密第二章", "level": 2},
                    ]
                },
            )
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

    content = (tmp_path / ".local/state/weread-cli/weread.log").read_text()
    for sensitive in ("绝密示例书", "绝密第一章", "绝密第二章", "secret-session", "wrk-secret"):
        assert sensitive not in content
    level_stages = {
        (line.split(" ", 3)[2], json.loads(line.split(" ", 3)[3])["stage"])
        for line in content.splitlines()
        if line.strip()
    }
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
    from weread_cli.core import diagnostics
    from weread_cli.core.models import Book, Chapter, ChapterDocument
    from weread_cli.reading.reading_resume import select_resume
    from weread_cli.reading.source_positions import prepare_document
    from weread_cli.storage.progress import ProgressStore
    from weread_cli.weread.provider import WereadProvider

    assert diagnostics.configure(level="warning")

    # 1. 书架加载失败 -> ERROR library.shelf
    shelf_account = AccountService(
        CredentialStore(),
        httpx.MockTransport(lambda request: httpx.Response(500, text="secret-500")),
    )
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
            return httpx.Response(
                200,
                json={
                    "books": [
                        {"bookId": "bad-cat", "title": "绝密坏目录书"},
                        {"bookId": "no-cloud", "title": "绝密无云端书"},
                    ]
                },
            )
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

    content = (tmp_path / ".local/state/weread-cli/weread.log").read_text()
    for sensitive in (
        "secret-500",
        "secret-cat-500",
        "secret-progress-500",
        "secret-local-500",
        "wrk-secret",
        "绝密",
    ):
        assert sensitive not in content
    entries = [
        (line.split(" ", 3)[2], json.loads(line.split(" ", 3)[3]))
        for line in content.splitlines()
        if line.strip()
    ]
    level_stages = {(level, record["stage"]) for level, record in entries}
    assert {
        ("ERROR", "library.shelf"),
        ("ERROR", "library.open"),
        ("WARNING", "library.resume"),
    } <= level_stages
    fallbacks = {
        record.get("fallback")
        for level, record in entries
        if level == "WARNING" and record["stage"] == "library.resume"
    }
    assert fallbacks == {"start", "local"}


async def test_selecting_book_runs_catalogue_and_resume_concurrently_and_refresh_clears_session_catalogue(
    tmp_path: Path,
) -> None:
    """选书时并发执行目录与续读决策；同会话重进复用目录缓存，按 r 刷新后清空缓存获取新目录。"""
    from weread_cli.storage.progress import ProgressStore

    fixture = json.loads((Path(__file__).parents[1] / "fixtures/chapter.json").read_text())
    in_flight: set[str] = set()
    both_in_flight = asyncio.Event()
    require_concurrent = True
    chapterinfo_calls = 0
    catalogue_version = 1

    async def respond(request: httpx.Request) -> httpx.Response:
        """首次选书要求目录与云端进度同时在途，并支持切换目录版本验证按 r 刷新失效。"""
        nonlocal chapterinfo_calls
        path = request.url.path
        if path == "/api/userInfo":
            return httpx.Response(200, json={})
        if path.startswith("/web/reader/"):
            return httpx.Response(
                200,
                text="window.__INITIAL_STATE__="
                + json.dumps(
                    {
                        "reader": {
                            "psvts": "state",
                            "bookInfo": {"bookId": "b1"},
                            "currentChapter": {"chapterUid": "c8"},
                        }
                    }
                ),
            )
        if path.startswith("/web/book/chapter/"):
            endpoint = path.rsplit("/", 1)[1]
            return (
                httpx.Response(200, json={})
                if endpoint == "e_2"
                else httpx.Response(
                    200, text=fixture["parts"][("e_0", "e_1", "e_3").index(endpoint)]
                )
            )
        data = json.loads(request.content)
        api = data["api_name"]
        if api == "/shelf/sync":
            return httpx.Response(
                200, json={"books": [{"bookId": "b1", "title": "并发目录测试书"}]}
            )
        if api in ("/book/chapterinfo", "/book/getprogress") and require_concurrent:
            in_flight.add(api)
            if in_flight == {"/book/chapterinfo", "/book/getprogress"}:
                both_in_flight.set()
            await asyncio.wait_for(both_in_flight.wait(), timeout=1.5)
        if api == "/book/chapterinfo":
            chapterinfo_calls += 1
            chapters = [{"chapterUid": "c8", "title": "第一章", "level": 1}]
            if catalogue_version >= 2:
                chapters.append({"chapterUid": "c9", "title": "新增第二章", "level": 1})
            return httpx.Response(200, json={"chapters": chapters})
        if api == "/book/getprogress":
            return httpx.Response(200, json={"bookId": "b1", "book": {}})
        return httpx.Response(200, json={})

    from support.ui_harness import wait_for_page

    store = CredentialStore()
    store.save(Credentials(vid="reader", skey="session", api_key="wrk-test"))
    progress = ProgressStore(tmp_path / "progress.sqlite3")
    app = WereadApp(AccountService(store, httpx.MockTransport(respond)), progress=progress)

    async with app.run_test(size=(100, 40)) as pilot:
        await pilot.pause()
        await asyncio.wait_for(app.workers.wait_for_complete(), 5)
        await pilot.press("enter")
        first = await wait_for_page(app, pilot)
        assert both_in_flight.is_set()
        assert chapterinfo_calls == 1
        assert len(first.chapters) == 1

        # 返回书架后重进同书：复用会话目录缓存，不再请求 /book/chapterinfo。
        require_concurrent = False
        await pilot.press("escape")
        while not isinstance(app.screen, LibraryScreen):
            await pilot.pause(0.02)
        await asyncio.wait_for(app.workers.wait_for_complete(), 5)
        await pilot.press("enter")
        reopened = await wait_for_page(app, pilot)
        assert chapterinfo_calls == 1
        assert len(reopened.chapters) == 1

        # 返回书架按 r 刷新：清空会话目录缓存，再次打开获取最新两章目录。
        await pilot.press("escape")
        while not isinstance(app.screen, LibraryScreen):
            await pilot.pause(0.02)
        await asyncio.wait_for(app.workers.wait_for_complete(), 5)
        catalogue_version = 2
        await pilot.press("r")
        await pilot.pause()
        await asyncio.wait_for(app.workers.wait_for_complete(), 5)
        await pilot.press("enter")
        refreshed = await wait_for_page(app, pilot)
        assert chapterinfo_calls == 2
        assert [chapter.uid for chapter in refreshed.chapters] == ["c8", "c9"]


async def test_clicking_books_after_app_blur_only_focuses_and_does_not_open() -> None:
    """停留在书籍列表时程序失焦，鼠标点击列表仅获取焦点不打开书籍，再次点击才打开。"""
    opened: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """返回两本测试书籍，记录是否触发章节目录请求。"""
        if request.method == "GET":
            return httpx.Response(200, json={})
        data = json.loads(request.content)
        if data["api_name"] == "/shelf/sync":
            return httpx.Response(
                200,
                json={
                    "books": [
                        {"bookId": "b1", "title": "第一本书"},
                        {"bookId": "b2", "title": "第二本书"},
                    ]
                },
            )
        if data["api_name"] == "/book/chapterinfo":
            opened.append(data["bookId"])
            return httpx.Response(200, json={"chapters": []})
        return httpx.Response(200, json={})

    store = CredentialStore()
    store.save(Credentials(vid="reader", skey="session", api_key="wrk-test"))
    app = WereadApp(AccountService(store, httpx.MockTransport(respond)))

    async with app.run_test(size=(100, 40)) as pilot:
        await pilot.pause()
        await asyncio.wait_for(app.workers.wait_for_complete(), 5)
        assert isinstance(app.screen, LibraryScreen)
        shelf = app.screen.query_one("#books", ListView)
        first_item = shelf.query(ListItem).first()

        # 模拟程序失焦后，用户直接点击书籍列表重新激活窗口。
        app.post_message(events.AppBlur())
        await pilot.pause()
        app.post_message(events.AppFocus())
        await pilot.click(first_item)
        await pilot.pause()
        await asyncio.wait_for(app.workers.wait_for_complete(), 5)

        assert opened == []
        assert app.focused is shelf

        # 获取焦点后再次点击，应正常打开书籍。
        await pilot.click(first_item)
        await pilot.pause()
        await asyncio.wait_for(app.workers.wait_for_complete(), 5)
        assert opened == ["b1"]


async def test_enter_after_app_focus_still_opens_book() -> None:
    """失焦后通过键盘切回窗口并立即按回车，应正常打开书籍。"""
    opened: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """返回单本测试书籍并记录目录请求。"""
        if request.method == "GET":
            return httpx.Response(200, json={})
        data = json.loads(request.content)
        if data["api_name"] == "/shelf/sync":
            return httpx.Response(200, json={"books": [{"bookId": "b1", "title": "第一本书"}]})
        if data["api_name"] == "/book/chapterinfo":
            opened.append(data["bookId"])
            return httpx.Response(200, json={"chapters": []})
        return httpx.Response(200, json={})

    store = CredentialStore()
    store.save(Credentials(vid="reader", skey="session", api_key="wrk-test"))
    app = WereadApp(AccountService(store, httpx.MockTransport(respond)))

    async with app.run_test(size=(100, 40)) as pilot:
        await pilot.pause()
        await asyncio.wait_for(app.workers.wait_for_complete(), 5)

        app.post_message(events.AppBlur())
        await pilot.pause()
        app.post_message(events.AppFocus())
        await pilot.press("enter")
        await pilot.pause()
        await asyncio.wait_for(app.workers.wait_for_complete(), 5)
        assert opened == ["b1"]


async def test_clicking_books_while_app_unfocused_does_not_open() -> None:
    """当终端在 AppFocus 到达前先上报鼠标点击时，也不应打开书籍。"""
    opened: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """返回单本测试书籍并记录目录请求。"""
        if request.method == "GET":
            return httpx.Response(200, json={})
        data = json.loads(request.content)
        if data["api_name"] == "/shelf/sync":
            return httpx.Response(200, json={"books": [{"bookId": "b1", "title": "第一本书"}]})
        if data["api_name"] == "/book/chapterinfo":
            opened.append(data["bookId"])
            return httpx.Response(200, json={"chapters": []})
        return httpx.Response(200, json={})

    store = CredentialStore()
    store.save(Credentials(vid="reader", skey="session", api_key="wrk-test"))
    app = WereadApp(AccountService(store, httpx.MockTransport(respond)))

    async with app.run_test(size=(100, 40)) as pilot:
        await pilot.pause()
        await asyncio.wait_for(app.workers.wait_for_complete(), 5)
        shelf = app.screen.query_one("#books", ListView)
        first_item = shelf.query(ListItem).first()

        app.post_message(events.AppBlur())
        await pilot.pause()
        assert app.app_focus is False

        await pilot.click(first_item)
        await pilot.pause()
        await asyncio.wait_for(app.workers.wait_for_complete(), 5)

        assert opened == []
        assert app.focused is shelf


async def test_clicking_blank_area_after_blur_does_not_block_next_enter() -> None:
    """失焦后点击列表空白处激活窗口，紧接着按回车仍应正常打开书籍。"""
    opened: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """返回单本测试书籍并记录目录请求。"""
        if request.method == "GET":
            return httpx.Response(200, json={})
        data = json.loads(request.content)
        if data["api_name"] == "/shelf/sync":
            return httpx.Response(200, json={"books": [{"bookId": "b1", "title": "第一本书"}]})
        if data["api_name"] == "/book/chapterinfo":
            opened.append(data["bookId"])
            return httpx.Response(200, json={"chapters": []})
        return httpx.Response(200, json={})

    store = CredentialStore()
    store.save(Credentials(vid="reader", skey="session", api_key="wrk-test"))
    app = WereadApp(AccountService(store, httpx.MockTransport(respond)))

    async with app.run_test(size=(100, 40)) as pilot:
        await pilot.pause()
        await asyncio.wait_for(app.workers.wait_for_complete(), 5)

        app.post_message(events.AppBlur())
        await pilot.pause()
        app.post_message(events.AppFocus())
        # 点击书架底部空白处（非 ListItem）激活窗口。
        await pilot.click(offset=(50, 35))
        await pilot.pause()

        await pilot.press("enter")
        await pilot.pause()
        await asyncio.wait_for(app.workers.wait_for_complete(), 5)
        assert opened == ["b1"]
