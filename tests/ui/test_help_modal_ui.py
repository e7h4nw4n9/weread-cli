"""验证居中模块化快捷键帮助弹窗的布局、分组置顶、Vim 滚动与顶部防抖搜索。"""

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
from textual.app import App
from textual.pilot import Pilot
from textual.widgets import Footer, Header, ListView, Static
from textual_image._terminal import CellSize, get_cell_size
from textual_image.renderable.tgp import Image as TGPRenderable

from weread_cli.account.account import AccountService
from weread_cli.account.credentials import Credentials, CredentialStore
from weread_cli.storage.progress import ProgressStore
from weread_cli.terminal import terminal
from weread_cli.ui.app import WereadApp
from weread_cli.ui.catalogue import CatalogueScreen
from weread_cli.ui.graphics_screen import GraphicsScreen
from weread_cli.ui.help_screen import HelpScreen
from weread_cli.ui.library import LibraryScreen
from weread_cli.ui.navigation import (
    CATALOGUE_BINDINGS,
    GRAPHICS_BINDINGS,
    LIBRARY_BINDINGS,
    VimScroll,
    build_help_sections,
)
from weread_cli.ui.reader import ReaderScreen
from weread_cli.ui.search import SearchBar
from weread_cli.weread.chapter_protocol import encode_id


async def _wait_for_page(app: WereadApp, pilot: Pilot[None]) -> GraphicsScreen:
    """等待 app/pilot 完成首帧排版并显示图形阅读页。"""

    async def ready() -> GraphicsScreen:
        """持续轮询直到图形页渲染完成。"""
        while True:
            screen = app.screen
            if (
                isinstance(screen, GraphicsScreen)
                and screen.picture.image is not None
                and not screen.rendering
            ):
                return screen
            await pilot.pause(0.02)

    return await asyncio.wait_for(ready(), 15)


@asynccontextmanager
async def _reading_app(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[tuple[WereadApp, Pilot[None], ProgressStore]]:
    """构造隔离文件与终端能力的真实阅读测试应用，不访问真实网络。"""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(terminal, "Image", TGPRenderable)
    monkeypatch.setattr(get_cell_size, "_result", CellSize(8, 16), raising=False)
    fixture = json.loads((Path(__file__).parents[1] / "fixtures/chapter.json").read_text())
    uids = {encode_id(str(uid)): uid for uid in (2, 3, 4)}

    async def respond(request: httpx.Request) -> httpx.Response:
        """响应阅读测试所需的只读书架、目录与正文端点。"""
        path = request.url.path
        if path == "/api/userInfo":
            return httpx.Response(200, json={})
        if path.startswith("/web/reader/"):
            uid = uids[path.rsplit("k", 1)[1]]
            return httpx.Response(
                200,
                text="window.__INITIAL_STATE__="
                + json.dumps(
                    {
                        "reader": {
                            "psvts": "state",
                            "bookInfo": {"bookId": "1"},
                            "currentChapter": {"chapterUid": uid},
                        }
                    }
                ),
            )
        if path.startswith("/web/book/chapter/"):
            name = path.rsplit("/", 1)[1]
            if name == "e_2":
                return httpx.Response(200, json={})
            return httpx.Response(200, text=fixture["parts"][("e_0", "e_1", "e_3").index(name)])
        api = json.loads(request.content)["api_name"]
        if api == "/shelf/sync":
            return httpx.Response(200, json={"books": [{"bookId": "1", "title": "图形阅读测试书"}]})
        if api == "/book/chapterinfo":
            return httpx.Response(
                200,
                json={
                    "chapters": [
                        {"chapterUid": 2, "title": "第一部分", "level": 1},
                        {"chapterUid": 3, "title": "第一章", "level": 2},
                        {"chapterUid": 4, "title": "尾声", "level": 1},
                    ]
                },
            )
        if api == "/book/getprogress":
            return httpx.Response(200, json={"bookId": "1", "book": {}})
        return httpx.Response(200, json={})

    credentials = CredentialStore()
    credentials.save(Credentials(vid="reader", skey="session", api_key="wrk-test"))
    store = ProgressStore(tmp_path / "progress.sqlite3")
    app = WereadApp(AccountService(credentials, httpx.MockTransport(respond)), store)
    async with app.run_test(size=(100, 40)) as pilot:
        await pilot.pause()
        await pilot.press("enter")
        yield app, pilot, store


def test_build_help_sections_groups_four_modules_and_pins_current_module() -> None:
    """帮助数据按书架/目录/图形阅读/通用分组，共用键位集中于通用且不含章节加载页模块。"""
    default_sections = build_help_sections()
    assert [section.title for section in default_sections] == [
        "书架",
        "目录",
        "图形阅读",
        "通用",
    ]

    for module_id, expected_title in (
        ("library", "书架"),
        ("catalogue", "目录"),
        ("graphics", "图形阅读"),
    ):
        pinned = build_help_sections(current_module=module_id)
        assert pinned[0].module_id == module_id
        assert pinned[0].title == expected_title
        assert len(pinned) == 4

    sections_by_id = {section.module_id: section for section in default_sections}
    common_actions = {"back", "cancel", "search", "help"}
    for module_id, bindings in (
        ("library", LIBRARY_BINDINGS),
        ("catalogue", CATALOGUE_BINDINGS),
        ("graphics", GRAPHICS_BINDINGS),
    ):
        descriptions = {entry.description for entry in sections_by_id[module_id].entries}
        for binding in bindings:
            if binding.show and binding.action not in common_actions:
                assert binding.description in descriptions

    global_keys = " ".join(entry.key for entry in sections_by_id["global"].entries)
    for token in ("j/k", "Ctrl+f", "Ctrl+b", "Ctrl+d", "Ctrl+u", "gg", "G", "/", "?", "Esc", "q"):
        assert token in global_keys

    graphics_entries = {
        (entry.key, entry.description) for entry in sections_by_id["graphics"].entries
    }
    assert ("Shift+→", "增大字间距") in graphics_entries
    assert ("Shift+←", "减小字间距") in graphics_entries


@pytest.mark.parametrize("size", [(120, 40), (50, 22)])
async def test_help_modal_centers_fits_parent_and_pins_current_module_badge(
    size: tuple[int, int],
) -> None:
    """常规与窄矮窗口下 HelpScreen 居中且不越界，无 Header/Footer，并置顶标注当前模块。"""
    width, height = size
    app = App[None]()
    async with app.run_test(size=size) as pilot:
        modal = HelpScreen(current_module="graphics")
        await app.push_screen(modal)
        await pilot.pause()

        assert not modal.query(Header) and not modal.query(Footer)
        region = modal.query_one("#help-dialog").region
        assert region.x >= 0 and region.y >= 0
        assert region.right <= width and region.bottom <= height
        assert abs((region.x + region.right) - width) <= 2
        assert abs((region.y + region.bottom) - height) <= 2

        titles = [
            str(widget.content) for widget in modal.query(".help-section-title").results(Static)
        ]
        assert titles == [
            "图形阅读 (当前页面)",
            "书架",
            "目录",
            "通用",
        ]


async def test_help_modal_adapts_and_stays_centered_on_resize() -> None:
    """父窗口缩放时，帮助弹窗自动按比例收缩并保持居中不越界。"""
    app = App[None]()
    async with app.run_test(size=(120, 40)) as pilot:
        modal = HelpScreen(current_module="library")
        await app.push_screen(modal)
        await pilot.pause()
        large = modal.query_one("#help-dialog").region

        await pilot.resize_terminal(60, 20)
        await pilot.pause()
        small = modal.query_one("#help-dialog").region
        assert small.width < large.width and small.height < large.height
        assert small.x >= 0 and small.y >= 0
        assert small.right <= 60 and small.bottom <= 20
        assert abs((small.x + small.right) - 60) <= 2
        assert abs((small.y + small.bottom) - 20) <= 2


async def test_help_modal_supports_vim_scrolling() -> None:
    """帮助弹窗内容区支持 j/k、Ctrl+f/b、Ctrl+d/u、G 与 gg 滚动。"""
    app = App[None]()
    async with app.run_test(size=(80, 20)) as pilot:
        modal = HelpScreen(current_module="library")
        await app.push_screen(modal)
        await pilot.pause()

        body = modal.query_one("#help-body", VimScroll)
        assert app.focused is body
        assert body.max_scroll_y > 0
        assert body.scroll_y == 0

        await pilot.press("j")
        await pilot.pause()
        assert body.scroll_y == 1

        await pilot.press("k")
        await pilot.pause()
        assert body.scroll_y == 0

        await pilot.press("ctrl+f")
        await pilot.pause()
        assert body.scroll_y > 0
        page_y = body.scroll_y

        await pilot.press("ctrl+b")
        await pilot.pause()
        assert body.scroll_y == 0

        await pilot.press("ctrl+d")
        await pilot.pause()
        assert 0 < body.scroll_y <= page_y

        await pilot.press("ctrl+u")
        await pilot.pause()
        assert body.scroll_y == 0

        await pilot.press("G")
        await pilot.pause()
        assert body.scroll_y == body.max_scroll_y

        await pilot.press("g", "g")
        await pilot.pause()
        assert body.scroll_y == 0


async def test_help_modal_debounced_search_focus_return_and_close_shortcuts() -> None:
    """验证 / 顶部防抖忽略大小写搜索（模块名/按键/说明）、输入 q/?、空态、Enter/↓ 回内容区与 Esc/q/? 关闭。"""
    app = App[None]()
    async with app.run_test(size=(90, 26)) as pilot:
        modal = HelpScreen(current_module="library")
        await app.push_screen(modal)
        await pilot.pause()

        search = modal.query_one("#help-search", SearchBar)
        body = modal.query_one("#help-body", VimScroll)
        empty = modal.query_one("#help-empty", Static)
        assert not search.active
        assert body.display and not empty.display

        # 按 / 在顶部展开搜索框并聚焦
        await pilot.press("/")
        await pilot.pause()
        assert search.active
        assert search.has_focus_within
        assert search.region.y < body.region.y

        # 按模块名匹配：保留该模块全部条目（防抖前不变，防抖后生效）
        await pilot.press(*"图形阅读")
        assert len(modal.query(".help-section-title")) == 4
        await pilot.pause(SearchBar.DEBOUNCE_SECONDS + 0.12)
        section_titles = [
            str(w.content) for w in modal.query(".help-section-title").results(Static)
        ]
        assert section_titles == ["图形阅读"]
        expected_graphics_count = len(build_help_sections()[2].entries)
        assert len(modal.query(".help-entry")) == expected_graphics_count

        # 按按键名忽略大小写匹配（如 cTrL+P）
        search.value = "cTrL+P"
        await pilot.pause(SearchBar.DEBOUNCE_SECONDS + 0.12)
        assert [str(w.content) for w in modal.query(".help-section-title").results(Static)] == [
            "通用"
        ]
        assert any("命令面板" in str(w.content) for w in modal.query(".help-desc").results(Static))

        # 搜索「字间距」应命中图形阅读中的 Shift+→ 与 Shift+← 条目
        search.value = "字间距"
        await pilot.pause(SearchBar.DEBOUNCE_SECONDS + 0.12)
        assert [str(w.content) for w in modal.query(".help-section-title").results(Static)] == [
            "图形阅读"
        ]
        assert [str(w.content) for w in modal.query(".help-desc").results(Static)] == [
            "增大字间距",
            "减小字间距",
        ]

        # 按功能说明匹配，并通过 ↓ / Enter 切回内容区滚动
        search.value = ""
        await pilot.pause(SearchBar.DEBOUNCE_SECONDS + 0.12)
        await pilot.press(*"增大行距")
        await pilot.press("down")
        await pilot.pause()
        assert app.focused is body
        assert [str(w.content) for w in modal.query(".help-section-title").results(Static)] == [
            "图形阅读"
        ]
        assert [str(w.content) for w in modal.query(".help-desc").results(Static)] == ["增大行距"]

        await pilot.press("/")
        await pilot.pause()
        assert search.has_focus_within
        await pilot.press("enter")
        await pilot.pause()
        assert app.focused is body

        # 输入 q 或 ? 正常录入搜索框不误关闭弹窗
        await pilot.press("/")
        await pilot.pause()
        search.value = ""
        await pilot.pause(SearchBar.DEBOUNCE_SECONDS + 0.12)
        await pilot.press("q")
        await pilot.pause(SearchBar.DEBOUNCE_SECONDS + 0.12)
        assert app.screen is modal
        assert search.value == "q"
        assert len(modal.query(".help-entry")) > 0

        search.value = ""
        await pilot.pause(SearchBar.DEBOUNCE_SECONDS + 0.12)
        await pilot.press("?")
        await pilot.pause(SearchBar.DEBOUNCE_SECONDS + 0.12)
        assert app.screen is modal
        assert search.value == "?"
        assert len(modal.query(".help-entry")) > 0

        # 无匹配时显示空态提示
        search.value = "不存在的快捷键XYZ"
        await pilot.pause(SearchBar.DEBOUNCE_SECONDS + 0.12)
        assert not body.display
        assert empty.display
        assert str(empty.content) == "未找到匹配的快捷键。"

        # 搜索展开时按 Esc 先清空并关闭搜索，恢复全部 4 个模块并聚焦内容区，不关闭弹窗
        await pilot.press("escape")
        await pilot.pause()
        assert app.screen is modal
        assert not search.active
        assert search.value == ""
        assert body.display and not empty.display
        assert app.focused is body
        assert len(modal.query(".help-section-title")) == 4

        # 搜索关闭时按 Esc、q、? 均可关闭弹窗
        for close_key in ("escape", "q", "?"):
            if app.screen is not modal:
                modal = HelpScreen(current_module="library")
                await app.push_screen(modal)
                await pilot.pause()
            await pilot.press(close_key)
            await pilot.pause()
            assert app.screen is not modal


async def test_help_modal_opens_from_library_and_loading_screens_with_pinned_module() -> None:
    """书架页与章节加载页按 ? 均打开居中帮助弹窗、置顶当前模块，关闭后返回原页面。"""

    def respond(request: httpx.Request) -> httpx.Response:
        """提供书架与目录，正文返回 403 以停留在章节加载页。"""
        if request.url.path == "/api/userInfo":
            return httpx.Response(200, json={})
        if request.method == "GET":
            return httpx.Response(403)
        payload = json.loads(request.content)
        api = payload.get("api_name")
        if api == "/shelf/sync":
            return httpx.Response(200, json={"books": [{"bookId": "1", "title": "帮助测试书"}]})
        if api == "/book/chapterinfo":
            return httpx.Response(200, json={"chapters": [{"chapterUid": "2", "title": "第一章"}]})
        return httpx.Response(200, json={})

    store = CredentialStore()
    store.warning = ""
    store.save(Credentials(vid="reader", skey="session", api_key="wrk-test"))
    app = WereadApp(AccountService(store, httpx.MockTransport(respond)))
    async with app.run_test(size=(100, 32)) as pilot:
        await pilot.pause()
        await asyncio.wait_for(app.workers.wait_for_complete(), timeout=5)
        assert isinstance(app.screen, LibraryScreen)

        # 书架页按 ? 打开帮助，书架模块置顶标注；关闭帮助后书架列表不重建闪烁
        items_before = list(app.screen.query("#books ListItem"))
        await pilot.press("?")
        await pilot.pause()
        assert isinstance(app.screen, HelpScreen)
        titles = [str(w.content) for w in app.screen.query(".help-section-title").results(Static)]
        assert titles[0] == "书架 (当前页面)"
        await pilot.press("q")
        await pilot.pause()
        await asyncio.wait_for(app.workers.wait_for_complete(), timeout=5)
        assert isinstance(app.screen, LibraryScreen)
        assert list(app.screen.query("#books ListItem")) == items_before

        # 打开书籍停留在加载页，按 ? 打开帮助，图形阅读模块置顶标注
        await pilot.press("enter")
        await pilot.pause()
        await asyncio.wait_for(app.workers.wait_for_complete(), timeout=5)
        assert isinstance(app.screen, ReaderScreen)

        await pilot.press("?")
        await pilot.pause()
        assert isinstance(app.screen, HelpScreen)
        titles = [str(w.content) for w in app.screen.query(".help-section-title").results(Static)]
        assert titles[0] == "图形阅读 (当前页面)"
        await pilot.press("?")
        await pilot.pause()
        assert isinstance(app.screen, ReaderScreen)


async def test_help_modal_opens_from_graphics_and_catalogue_preserving_reading_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """图形阅读页与目录弹窗按 ? 均打开帮助弹窗并置顶对应模块，关闭后保留阅读位置并刷新活动时间。"""
    async with _reading_app(tmp_path, monkeypatch) as (app, pilot, store):
        screen = await _wait_for_page(app, pilot)
        assert isinstance(screen, GraphicsScreen)
        previous = store.load("reader", "1")
        picture = screen.picture.image
        reader = next(item for item in app.screen_stack if isinstance(item, ReaderScreen))
        reader.reading_clock.active_at -= 10
        before_activity = reader.reading_clock.active_at

        # 图形阅读页按 ? 打开帮助，图形阅读模块置顶，且按键刷新阅读活动时间
        await pilot.press("?")
        await pilot.pause()
        help_screen = app.screen
        assert isinstance(help_screen, HelpScreen)
        titles = [str(w.content) for w in help_screen.query(".help-section-title").results(Static)]
        assert titles[0] == "图形阅读 (当前页面)"
        await pilot.press("j")
        await pilot.pause()
        assert reader.reading_clock.active_at > before_activity

        await pilot.press("escape")
        await pilot.pause()
        assert app.screen is screen
        assert screen.picture.image == picture
        assert store.load("reader", "1") == previous

        # 目录弹窗内按 ? 打开帮助，目录模块置顶，关闭后回到目录且保留原高亮与底层阅读页
        await pilot.press("t", "j")
        await pilot.pause()
        catalogue_screen = app.screen
        assert isinstance(catalogue_screen, CatalogueScreen)
        toc = catalogue_screen.query_one("#toc-chapters", ListView)
        assert toc.index == 1

        await pilot.press("?")
        await pilot.pause()
        catalogue_help = app.screen
        assert isinstance(catalogue_help, HelpScreen)
        titles = [
            str(w.content) for w in catalogue_help.query(".help-section-title").results(Static)
        ]
        assert titles[0] == "目录 (当前页面)"

        await pilot.press("escape")
        await pilot.pause()
        assert app.screen is catalogue_screen
        assert catalogue_screen.query_one("#toc-chapters", ListView).index == 1

        await pilot.press("escape")
        await pilot.pause()
        assert app.screen is screen
        assert screen.picture.image == picture
        assert store.load("reader", "1") == previous
