"""验证书架 Vim 导航、可复用滚动容器与顶部防抖忽略大小写搜索。"""

import asyncio
import json

import httpx
import pytest
from support.fake_timer import patch_search_debounce
from textual.widgets import Label, ListView, Static

from weread_cli.account.account import AccountService
from weread_cli.account.credentials import Credentials, CredentialStore
from weread_cli.ui.app import WereadApp
from weread_cli.ui.library import LibraryScreen
from weread_cli.ui.reader import ReaderScreen
from weread_cli.ui.search import SearchBar


def _make_bookshelf_app(
    books: list[dict[str, object]],
    *,
    shelf_calls: list[int] | None = None,
) -> WereadApp:
    """构造带合成书架数据的应用，不访问真实网络或凭据。"""

    def respond(request: httpx.Request) -> httpx.Response:
        """按 request 返回认证成功与合成书架响应。"""
        if request.url.path == "/api/userInfo":
            return httpx.Response(200, json={})
        payload = json.loads(request.content)
        if payload.get("api_name") == "/shelf/sync":
            if shelf_calls is not None:
                shelf_calls.append(1)
            return httpx.Response(200, json={"books": books})
        return httpx.Response(200, json={})

    store = CredentialStore()
    store.warning = ""
    store.save(Credentials(vid="reader", skey="session", api_key="wrk-test"))
    return WereadApp(AccountService(store, httpx.MockTransport(respond)))


async def test_bookshelf_vim_paging_half_paging_and_top_bottom_navigation() -> None:
    """书架列表支持 Ctrl+f/b、PageDown/Up、Ctrl+d/u、G/End、gg/Home 且单按 g 不吞后续键。"""
    books: list[dict[str, object]] = [
        {
            "bookId": f"b{index:02d}",
            "title": f"测试书籍 {index:02d}",
            "readUpdateTime": 1000 - index,
        }
        for index in range(35)
    ]
    app = _make_bookshelf_app(books)
    async with app.run_test(size=(80, 12)) as pilot:
        await pilot.pause()
        await asyncio.wait_for(app.workers.wait_for_complete(), timeout=5)
        assert isinstance(app.screen, LibraryScreen)
        shelf = app.screen.query_one("#books", ListView)
        assert shelf.index == 0
        page_step = max(1, shelf.size.height - 1)
        half_step = max(1, shelf.size.height // 2)

        # Ctrl+f / Ctrl+b 整页翻页
        await pilot.press("ctrl+f")
        await pilot.pause()
        assert shelf.index == page_step

        await pilot.press("ctrl+b")
        await pilot.pause()
        assert shelf.index == 0

        # PageDown / PageUp 兼容整页翻页
        await pilot.press("pagedown")
        await pilot.pause()
        assert shelf.index == page_step

        await pilot.press("pageup")
        await pilot.pause()
        assert shelf.index == 0

        # Ctrl+d / Ctrl+u 半页翻页
        await pilot.press("ctrl+d")
        await pilot.pause()
        assert shelf.index == half_step

        await pilot.press("ctrl+u")
        await pilot.pause()
        assert shelf.index == 0

        # G 跳到底部，gg 跳回顶部
        await pilot.press("G")
        await pilot.pause()
        assert shelf.index == 34

        await pilot.press("g", "g")
        await pilot.pause()
        assert shelf.index == 0

        # End / Home 兼容底顶跳转
        await pilot.press("end")
        await pilot.pause()
        assert shelf.index == 34

        await pilot.press("home")
        await pilot.pause()
        assert shelf.index == 0

        # 单按 g 后按 j：不误跳顶部且不吞掉 j
        await pilot.press("ctrl+d")
        await pilot.pause()
        mid_index = shelf.index
        assert mid_index == half_step
        await pilot.press("g", "j")
        await pilot.pause()
        assert shelf.index == mid_index + 1

        # 单按 g 后按 G：不误跳顶部且正常跳到底部
        await pilot.press("g", "G")
        await pilot.pause()
        assert shelf.index == 34


async def test_vim_scroll_supports_vim_paging_half_paging_and_top_bottom() -> None:
    """可复用滚动容器 VimScroll 支持 j/k、整页/半页与 G/gg 滚动。"""
    from textual.app import App, ComposeResult

    from weread_cli.ui.navigation import VimScroll

    class _ScrollHarness(App[None]):
        """最小滚动测试宿主，用于验证可复用 VimScroll 的公开行为。"""

        def compose(self) -> ComposeResult:
            """挂载 60 行可滚动内容。"""
            with VimScroll(id="scroll-body"):
                for line in range(60):
                    yield Static(f"第 {line:02d} 行帮助说明", markup=False)

        def on_mount(self) -> None:
            """挂载后聚焦滚动容器。"""
            self.query_one("#scroll-body", VimScroll).focus()

    app = _ScrollHarness()
    async with app.run_test(size=(60, 12)) as pilot:
        await pilot.pause()
        scroller = app.query_one("#scroll-body", VimScroll)
        assert scroller.scroll_y == 0

        await pilot.press("j")
        await pilot.pause()
        assert scroller.scroll_y == 1

        await pilot.press("k")
        await pilot.pause()
        assert scroller.scroll_y == 0

        await pilot.press("ctrl+f")
        await pilot.pause()
        after_page = scroller.scroll_y
        assert after_page == max(1, scroller.size.height - 1)

        await pilot.press("ctrl+b")
        await pilot.pause()
        assert scroller.scroll_y == 0

        await pilot.press("ctrl+d")
        await pilot.pause()
        after_half = scroller.scroll_y
        assert after_half == max(1, scroller.size.height // 2)

        await pilot.press("ctrl+u")
        await pilot.pause()
        assert scroller.scroll_y == 0

        await pilot.press("G")
        await pilot.pause()
        assert scroller.scroll_y == scroller.max_scroll_y and scroller.max_scroll_y > 0

        await pilot.press("g", "g")
        await pilot.pause()
        assert scroller.scroll_y == 0

        # 单按 g 后按 j：不误跳且向下滚动一行
        await pilot.press("ctrl+d")
        await pilot.pause()
        mid_y = scroller.scroll_y
        await pilot.press("g", "j")
        await pilot.pause()
        assert scroller.scroll_y == mid_y + 1


async def test_bookshelf_debounced_case_insensitive_search_and_key_isolation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """书架顶部防抖搜索忽略大小写、保持排序、屏蔽外层快捷键、支持空态提示与 Esc 恢复。"""
    timers = patch_search_debounce(monkeypatch)
    shelf_calls: list[int] = []
    books: list[dict[str, object]] = [
        {"bookId": "1", "title": "Rust 实战", "readUpdateTime": 500},
        {"bookId": "2", "title": "python 入门", "readUpdateTime": 100},
        {"bookId": "3", "title": "置顶 Python", "isTop": 1, "readUpdateTime": 50},
        {"bookId": "4", "title": "Python 进阶", "readUpdateTime": 400},
    ]
    app = _make_bookshelf_app(books, shelf_calls=shelf_calls)
    async with app.run_test(size=(80, 20), notifications=True) as pilot:
        await pilot.pause()
        await asyncio.wait_for(app.workers.wait_for_complete(), timeout=5)
        assert isinstance(app.screen, LibraryScreen)
        shelf = app.screen.query_one("#books", ListView)
        search = app.screen.query_one("#library-search", SearchBar)
        state = app.screen.query_one("#library-state", Static)

        # 未开启搜索时保持零顶部空白且搜索框隐藏
        assert not search.active
        assert shelf.display and shelf.region.y == 0
        assert len(shelf_calls) == 1

        # 按 / 在顶部展开并聚焦搜索框
        await pilot.press("/")
        await pilot.pause()
        assert search.active
        assert search.region.y == 0
        assert search.has_focus_within

        # 输入混合大小写关键字：防抖触发前列表不变，防抖生效后按原排序过滤且不重拉书架
        await pilot.press(*"pYtHoN")
        assert len(timers.pending) == 1
        assert timers.pending[0].delay == SearchBar.DEBOUNCE_SECONDS
        assert [str(label.content) for label in shelf.query(".book-title").results(Label)] == [
            "置顶 Python",
            "Rust 实战",
            "Python 进阶",
            "python 入门",
        ]
        await timers.flush(pilot)
        assert [str(label.content) for label in shelf.query(".book-title").results(Label)] == [
            "置顶 Python",
            "Python 进阶",
            "python 入门",
        ]
        assert len(shelf_calls) == 1

        # 搜索框获焦时录入 q、r、g、/、? 不误触退出、刷新或帮助
        search.value = ""
        await timers.flush(pilot)
        await pilot.press("q", "r", "g", "/", "?")
        await timers.flush(pilot)
        assert app.is_running
        assert search.value == "qrg/?"
        assert len(shelf_calls) == 1
        assert not app.screen.query("MessageHost Static")

        # 无匹配结果时隐藏列表并在内容区提示
        assert not shelf.display
        assert state.display
        assert str(state.content) == "未找到匹配的书籍。"

        # 按 Esc 清空过滤、关闭搜索框、恢复完整书架与列表焦点，且不退出应用
        await pilot.press("escape")
        await pilot.pause()
        assert app.is_running
        assert not search.active
        assert search.value == ""
        assert shelf.display and shelf.region.y == 0
        assert not state.display
        assert app.focused is shelf
        assert [str(label.content) for label in shelf.query(".book-title").results(Label)] == [
            "置顶 Python",
            "Rust 实战",
            "Python 进阶",
            "python 入门",
        ]

        # 关闭搜索框后按 Esc 保持原有退出行为
        await pilot.press("escape")
        assert not app.is_running


async def test_bookshelf_search_enter_and_down_focus_filtered_list_to_open_book() -> None:
    """搜索框按 ↓ 或 Enter 立即冲刷过滤并切回列表焦点，回车打开对应过滤书籍。"""
    opened_book_ids: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """提供多本合成书籍及目标书目录，无正文权限则停在 ReaderScreen 便于断言目标书。"""
        if request.url.path == "/api/userInfo":
            return httpx.Response(200, json={})
        if request.method == "GET":
            return httpx.Response(403)
        payload = json.loads(request.content)
        if payload.get("api_name") == "/shelf/sync":
            return httpx.Response(
                200,
                json={
                    "books": [
                        {"bookId": "first", "title": "第一本无关书", "readUpdateTime": 500},
                        {"bookId": "target", "title": "Deep Work 深度工作", "readUpdateTime": 100},
                    ]
                },
            )
        if payload.get("api_name") == "/book/chapterinfo":
            opened_book_ids.append(str(payload.get("bookId")))
            return httpx.Response(200, json={"chapters": [{"chapterUid": "c1", "title": "序章"}]})
        return httpx.Response(200, json={})

    store = CredentialStore()
    store.warning = ""
    store.save(Credentials(vid="reader", skey="session", api_key="wrk-test"))
    app = WereadApp(AccountService(store, httpx.MockTransport(respond)))
    async with app.run_test(size=(80, 20)) as pilot:
        await pilot.pause()
        await asyncio.wait_for(app.workers.wait_for_complete(), timeout=5)
        shelf = app.screen.query_one("#books", ListView)
        search = app.screen.query_one("#library-search", SearchBar)

        # 用 ↓ 立即冲刷未到期防抖并把焦点切回列表
        await pilot.press("/")
        await pilot.press(*"deep")
        await pilot.press("down")
        await pilot.pause()
        assert app.focused is shelf
        assert [str(label.content) for label in shelf.query(".book-title").results(Label)] == [
            "Deep Work 深度工作",
        ]

        # 再次聚焦搜索框并按 Enter 同样将焦点切回过滤列表，随后按 Enter 打开目标书籍
        await pilot.press("/")
        assert search.has_focus_within
        await pilot.press("enter")
        await pilot.pause()
        assert app.focused is shelf

        await pilot.press("enter")
        await pilot.pause()
        await asyncio.wait_for(app.workers.wait_for_complete(), timeout=5)
        assert isinstance(app.screen, ReaderScreen)
        assert app.screen.book.book_id == "target"
        assert opened_book_ids == ["target"]
