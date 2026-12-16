"""验证书架 Shift+r（R）一键续读上次阅读的书、首帧记录边界及各类交互隔离。"""

import asyncio
import json
from pathlib import Path

import httpx
import pytest
from support.ui_harness import visible_messages, wait_for_library, wait_for_page
from textual.widgets import Input, ListView
from textual_image.renderable.tgp import Image as TGPRenderable

from weread_cli.account.account import AccountService
from weread_cli.account.credentials import Credentials, CredentialStore
from weread_cli.core.models import Book, Chapter, ChapterDocument
from weread_cli.core.positions import ContentAnchor
from weread_cli.storage.progress import ProgressStore
from weread_cli.terminal import terminal
from weread_cli.ui.app import WereadApp
from weread_cli.ui.graphics_screen import GraphicsScreen
from weread_cli.ui.library import LibraryScreen
from weread_cli.weread.chapter_protocol import encode_id


@pytest.fixture(autouse=True)
def graphical_terminal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """隔离终端渲染与主目录边界，全部跨平台执行。"""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(terminal, "Image", TGPRenderable)


class _BookshelfServer:
    """可控多书书架与正文桩，支持模拟目录失败、书架刷新与多账号数据。"""

    def __init__(
        self,
        books: list[dict[str, object]],
        albums: list[dict[str, object]] | None = None,
    ) -> None:
        self.books = books
        self.albums = albums or []
        self.fixture = json.loads((Path(__file__).parents[1] / "fixtures/chapter.json").read_text())
        self.fail_chapters_for: set[str] = set()
        self.shelf_requests = 0
        self.shelf_gate: asyncio.Event | None = None

    async def respond(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/userInfo":
            return httpx.Response(200, json={})
        if path.startswith("/web/reader/"):
            book_id = self._decode_book_from_path(path)
            return httpx.Response(
                200,
                text="window.__INITIAL_STATE__="
                + json.dumps(
                    {
                        "reader": {
                            "psvts": "state",
                            "bookInfo": {"bookId": book_id},
                            "currentChapter": {"chapterUid": "c8"},
                        }
                    }
                ),
            )
        if path.startswith("/web/book/chapter/"):
            endpoint = path.rsplit("/", 1)[1]
            if endpoint == "e_2":
                return httpx.Response(200, json={})
            return httpx.Response(
                200,
                text=self.fixture["parts"][("e_0", "e_1", "e_3").index(endpoint)],
            )
        data = json.loads(request.content)
        api_name = data["api_name"]
        if api_name == "/shelf/sync":
            self.shelf_requests += 1
            if self.shelf_gate is not None:
                await self.shelf_gate.wait()
            return httpx.Response(200, json={"books": self.books, "albums": self.albums})
        if api_name == "/book/chapterinfo":
            book_id = str(data["bookId"])
            if book_id in self.fail_chapters_for:
                return httpx.Response(500, json={"errMsg": "目录加载失败"})
            return httpx.Response(
                200,
                json={"chapters": [{"chapterUid": "c8", "title": f"{book_id}首章", "level": 1}]},
            )
        if api_name == "/book/getProgress":
            return httpx.Response(200, json={"book": {}})
        return httpx.Response(200, json={})

    def _decode_book_from_path(self, path: str) -> str:
        tail = path.rsplit("/", 1)[1]
        for book in self.books:
            book_id = str(book["bookId"])
            if tail.startswith(encode_id(book_id)):
                return book_id
        return str(self.books[0]["bookId"])


def _make_app(
    tmp_path: Path,
    server: _BookshelfServer,
    *,
    account_id: str = "reader",
    progress: ProgressStore | None = None,
) -> tuple[WereadApp, ProgressStore]:
    store = CredentialStore()
    store.save(Credentials(vid=account_id, skey="session", api_key="wrk-test"))
    db = progress if progress is not None else ProgressStore(tmp_path / "progress.sqlite3")
    app = WereadApp(AccountService(store, httpx.MockTransport(server.respond)), progress=db)
    return app, db


async def test_shift_r_ignores_pinned_grouping_opens_latest_and_syncs_highlight(
    tmp_path: Path,
) -> None:
    """按 R 忽略置顶分组打开最新阅读的书，退回书架后高亮停留在刚打开的那本书上，且原 r 仍刷新书架。"""
    server = _BookshelfServer(
        [
            {"bookId": "pinned-old", "title": "置顶旧书", "isTop": 1, "readUpdateTime": 100},
            {"bookId": "unpinned-new", "title": "非置顶新书", "isTop": 0, "readUpdateTime": 500},
            {"bookId": "unpinned-mid", "title": "非置顶中书", "isTop": 0, "readUpdateTime": 300},
        ]
    )
    app, _ = _make_app(tmp_path, server)
    async with app.run_test(size=(100, 30)) as pilot:
        library = await wait_for_library(app, pilot)
        shelf = library.query_one("#books", ListView)
        assert [b.book_id for b in library.books] == ["pinned-old", "unpinned-new", "unpinned-mid"]
        assert shelf.index == 0

        await pilot.press("R")
        screen = await wait_for_page(app, pilot)
        assert isinstance(screen, GraphicsScreen)
        assert screen.document.book.book_id == "unpinned-new"

        await pilot.press("escape")
        await pilot.pause()
        await asyncio.wait_for(app.workers.wait_for_complete(), 10)
        assert isinstance(app.screen, LibraryScreen)
        assert app.screen.query_one("#books", ListView).index == 1

        # 原 r 键继续刷新书架。
        before_refresh = server.shelf_requests
        await pilot.press("r")
        await pilot.pause()
        await asyncio.wait_for(app.workers.wait_for_complete(), 10)
        assert server.shelf_requests == before_refresh + 1


async def test_first_frame_records_last_opened_without_altering_reading_time_or_order(
    tmp_path: Path,
) -> None:
    """打开已有本地阅读记录的旧书且未翻页退出：记录本机最近打开，不改阅读更新时间与书架排序，按 R 回到该书。"""
    server = _BookshelfServer(
        [
            {"bookId": "book-newer", "title": "较新阅读书", "readUpdateTime": 500},
            {"bookId": "book-older", "title": "较旧阅读书", "readUpdateTime": 100},
        ]
    )
    db = ProgressStore(tmp_path / "progress.sqlite3")
    old_doc = ChapterDocument(
        Book("reader", "book-older", "较旧阅读书"), Chapter("c8", "首章"), "旧正文", "txt"
    )
    db.save(old_doc, ContentAnchor("t0", 0, old_doc.revision), updated_at=120.0)

    app, _ = _make_app(tmp_path, server, progress=db)
    async with app.run_test(size=(100, 30)) as pilot:
        library = await wait_for_library(app, pilot)
        assert [b.book_id for b in library.books] == ["book-newer", "book-older"]

        # 选中较旧的书回车打开，等待首帧显示但不翻页即退回。
        await pilot.press("j")
        await pilot.press("enter")
        screen = await wait_for_page(app, pilot)
        assert screen.document.book.book_id == "book-older"

        await pilot.press("escape")
        await pilot.pause()
        await asyncio.wait_for(app.workers.wait_for_complete(), 10)

        # 阅读更新时间、待同步队列与书架排序均未被改写。
        assert db.reading_times("reader")["book-older"] == 120.0
        assert db.pending_books("reader") == []
        last_opened = db.last_opened_book("reader")
        assert last_opened is not None and last_opened.book_id == "book-older"
        assert [b.book_id for b in library.books] == ["book-newer", "book-older"]

        # 将焦点移回第一本后按 R，应回到刚刚打开的 book-older。
        await pilot.press("g", "g")
        assert library.query_one("#books", ListView).index == 0
        await pilot.press("R")
        reopened = await wait_for_page(app, pilot)
        assert reopened.document.book.book_id == "book-older"


async def test_failed_book_open_does_not_record_last_opened(tmp_path: Path) -> None:
    """目录加载失败时绝不把失败书籍写入本机最近打开记录。"""
    server = _BookshelfServer([{"bookId": "broken", "title": "失败之书", "readUpdateTime": 0}])
    server.fail_chapters_for.add("broken")
    app, db = _make_app(tmp_path, server)
    async with app.run_test(size=(100, 30)) as pilot:
        await wait_for_library(app, pilot)
        await pilot.press("enter")
        await pilot.pause()
        await asyncio.wait_for(app.workers.wait_for_complete(), 10)
        assert isinstance(app.screen, LibraryScreen)
        assert db.last_opened_book("reader") is None


async def test_shift_r_with_no_history_shows_notice_and_does_not_open_first_book(
    tmp_path: Path,
) -> None:
    """没有任何阅读或打开记录时按 R 提示暂无上次阅读记录且不打开首行。"""
    server = _BookshelfServer(
        [
            {"bookId": "b1", "title": "未读书一", "readUpdateTime": 0},
            {"bookId": "b2", "title": "未读书二", "readUpdateTime": 0},
        ]
    )
    app, _ = _make_app(tmp_path, server)
    async with app.run_test(size=(100, 30)) as pilot:
        await wait_for_library(app, pilot)
        await pilot.press("R")
        await pilot.pause()
        assert isinstance(app.screen, LibraryScreen)
        assert any("暂无上次阅读记录。" in msg for msg in visible_messages(app))


async def test_shift_r_uses_full_shelf_when_filtered_and_types_R_in_search_input(
    tmp_path: Path,
) -> None:
    """搜索框获焦时按 R 正常输入大写 R；切回过滤列表后按 R 忽略过滤打开完整书架中最近阅读的书。"""
    server = _BookshelfServer(
        [
            {"bookId": "alpha", "title": "Alpha", "readUpdateTime": 100},
            {"bookId": "beta", "title": "Beta", "readUpdateTime": 900},
        ]
    )
    app, _ = _make_app(tmp_path, server)
    async with app.run_test(size=(100, 30)) as pilot:
        library = await wait_for_library(app, pilot)

        # 搜索框获焦时按 R 应录入输入框而非触发打开。
        await pilot.press("slash")
        await pilot.pause()
        await pilot.press("R")
        await pilot.pause()
        search_input = library.query_one("#library-search Input", Input)
        assert search_input.value == "R"
        assert isinstance(app.screen, LibraryScreen)

        # 改搜 Alpha 并回车切回列表（此时 Beta 不在过滤子集中）。
        await pilot.press("backspace")
        for ch in "Alpha":
            await pilot.press(ch)
        await pilot.press("enter")
        await pilot.pause()
        assert [b.book_id for b in library.books] == ["alpha"]

        # 过滤列表获焦时按 R 仍基于完整书架打开 Beta。
        await pilot.press("R")
        screen = await wait_for_page(app, pilot)
        assert screen.document.book.book_id == "beta"


async def test_shift_r_ignored_while_loading_and_falls_back_when_removed_or_other_account(
    tmp_path: Path,
) -> None:
    """加载中按 R 被忽略；跨账号隔离且已移出书架的最近打开记录自动回落至剩余有效电子书。"""
    server = _BookshelfServer(
        [{"bookId": "remaining", "title": "仍在书架", "readUpdateTime": 200}],
        albums=[
            {
                "albumInfo": {"albumId": "audio-1", "name": "非电子书有声书"},
                "albumInfoExtra": {"lectureReadUpdateTime": 9999},
            }
        ],
    )
    server.shelf_gate = asyncio.Event()
    db = ProgressStore(tmp_path / "progress.sqlite3")
    # 写入本账号已移出书架的记录，以及另一账号的更新记录。
    db.record_last_opened("reader", "removed-book", opened_at=8000.0)
    db.record_last_opened("other-user", "remaining", opened_at=9000.0)

    app, _ = _make_app(tmp_path, server, progress=db)
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        assert isinstance(app.screen, LibraryScreen)
        assert app.screen.loading_books is True

        # 加载态按 R 安全忽略，不报错也不打开。
        await pilot.press("R")
        await pilot.pause()
        assert isinstance(app.screen, LibraryScreen)
        assert not any("暂无上次阅读记录" in msg for msg in visible_messages(app))

        # 放行书架加载，按 R 忽略已移出的 removed-book，回落打开 remaining。
        server.shelf_gate.set()
        await wait_for_library(app, pilot)
        await pilot.press("R")
        screen = await wait_for_page(app, pilot)
        assert screen.document.book.book_id == "remaining"
