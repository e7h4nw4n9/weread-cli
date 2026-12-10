"""验证书架目录同款选中样式、可配置行号列（相对/绝对/隐藏/百本扩宽/过滤重排）与启动配置告警。"""

import json

import httpx
from support.ui_harness import visible_messages
from textual.app import App
from textual.geometry import Size
from textual.widgets import Label, ListItem, ListView, Static

from weread_cli.account.account import AccountService
from weread_cli.account.credentials import Credentials, CredentialStore
from weread_cli.core.config import AppConfig, LibraryConfig, LineNumberMode
from weread_cli.core.models import Chapter
from weread_cli.ui.app import WereadApp
from weread_cli.ui.catalogue import CatalogueScreen
from weread_cli.ui.library import LibraryScreen


def _make_shelf_app(
    books: list[dict[str, object]],
    *,
    line_numbers: LineNumberMode = "relative",
    config_warnings: tuple[str, ...] = (),
) -> WereadApp:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/userInfo":
            return httpx.Response(200, json={})
        data = json.loads(request.content)
        if data["api_name"] == "/shelf/sync":
            return httpx.Response(200, json={"books": books})
        return httpx.Response(200, json={})

    store = CredentialStore()
    store.warning = ""
    store.save(Credentials(vid="reader", skey="session", api_key="wrk-test"))
    return WereadApp(
        AccountService(store, httpx.MockTransport(respond)),
        config=AppConfig(library=LibraryConfig(line_numbers=line_numbers)),
        config_warnings=config_warnings,
    )


async def test_relative_line_numbers_default_and_update_in_place_without_rebuild() -> None:
    """默认混合相对行号：选中行显示 1-based 绝对序号、其余显示相对步数，移动时就地更新不重建列表项。"""
    books = [
        {"bookId": f"b{i}", "title": f"书籍 {i}", "readUpdateTime": 100 - i} for i in range(1, 6)
    ]
    app = _make_shelf_app(books)
    async with app.run_test(size=(80, 20)) as pilot:
        await pilot.pause()
        library = app.screen
        assert isinstance(library, LibraryScreen)
        shelf = library.query_one("#books", ListView)
        initial_items = list(shelf.query(ListItem))
        linenos = list(shelf.query(".book-lineno").results(Static))

        assert [str(w.content) for w in linenos] == [" 1", " 1", " 2", " 3", " 4"]

        # 下移 2 行至第 3 项（索引 2），应就地更新行号且 ListItem 实例未重建。
        await pilot.press("2", "j")
        await pilot.pause()
        assert shelf.index == 2
        assert list(shelf.query(ListItem)) == initial_items
        assert [str(w.content) for w in linenos] == [" 2", " 1", " 3", " 1", " 2"]


async def test_absolute_and_none_line_number_modes_and_count_jump_still_works() -> None:
    """绝对行号固定 1-based；隐藏模式不挂载行号控件且数字前缀跳转仍完全可用。"""
    books = [
        {"bookId": f"b{i}", "title": f"书籍 {i}", "readUpdateTime": 100 - i} for i in range(1, 6)
    ]

    app_abs = _make_shelf_app(books, line_numbers="absolute")
    async with app_abs.run_test(size=(80, 20)) as pilot:
        await pilot.pause()
        shelf = app_abs.screen.query_one("#books", ListView)
        linenos = list(shelf.query(".book-lineno").results(Static))
        assert [str(w.content) for w in linenos] == [" 1", " 2", " 3", " 4", " 5"]
        await pilot.press("3", "j")
        await pilot.pause()
        assert [str(w.content) for w in linenos] == [" 1", " 2", " 3", " 4", " 5"]

    app_none = _make_shelf_app(books, line_numbers="none")
    async with app_none.run_test(size=(80, 20)) as pilot:
        await pilot.pause()
        shelf = app_none.screen.query_one("#books", ListView)
        assert not shelf.query(".book-lineno")
        await pilot.press("4", "G")
        assert shelf.index == 3


async def test_hundred_plus_books_expand_width_align_titles_and_filter_renumbers() -> None:
    """百本以上书架自动扩至 3 列宽，置顶与非置顶书名严格对齐；过滤后按可见项从 1 重新编号。"""
    books = [
        {"bookId": "b1", "title": "置顶 Alpha", "isTop": 1, "readUpdateTime": 500},
        {"bookId": "b2", "title": "普通 Beta", "isTop": 0, "readUpdateTime": 400},
        *[
            {"bookId": f"b{i}", "title": f"普通书 {i:03d}", "readUpdateTime": 300 - i}
            for i in range(3, 106)
        ],
    ]
    app = _make_shelf_app(books, line_numbers="relative")
    async with app.run_test(size=(80, 20)) as pilot:
        await pilot.pause()
        library = app.screen
        assert isinstance(library, LibraryScreen)
        shelf = library.query_one("#books", ListView)
        assert shelf.region.y == 0

        linenos = list(shelf.query(".book-lineno").results(Static))
        titles = list(shelf.query(".book-title").results(Label))
        assert len(linenos) == 105
        assert str(linenos[0].content) == "  1"
        assert str(linenos[1].content) == "  1"
        assert linenos[0].region.width == 3
        assert titles[0].region.x == titles[1].region.x

        # 过滤仅保留包含 "Beta" 与 "003" 不匹配，改搜 "普通" -> 过滤后为 104 本，仍从 1 连续编号；
        # 改搜 "Alpha" 或 "Beta" 精确验证缩窄回 2 列宽度且与跳转一致。
        await pilot.press("slash")
        for ch in "普通":
            await pilot.press(ch)
        await pilot.press("enter")
        await pilot.pause()
        filtered_linenos = list(shelf.query(".book-lineno").results(Static))
        assert len(filtered_linenos) == 104
        assert str(filtered_linenos[0].content) == "  1"
        await pilot.press("5", "G")
        assert shelf.index == 4


async def test_bookshelf_highlight_styles_match_catalogue_in_focused_and_blurred_states() -> None:
    """书架未选中行透明，聚焦与失焦选中态均与目录弹窗一致，且选中行行号融入高亮条。"""
    chapters = [Chapter("c1", "第一章"), Chapter("c2", "第二章")]

    class _CatalogueHost(App[None]):
        def __init__(self) -> None:
            super().__init__()
            self.theme = "textual-ansi"

        def on_mount(self) -> None:
            self.push_screen(CatalogueScreen(chapters, "c1"))

    cat_app = _CatalogueHost()
    async with cat_app.run_test(size=(80, 20)) as pilot:
        await pilot.pause()
        toc_items = list(cat_app.screen.query("#toc-chapters > ListItem").results(ListItem))
        cat_focused_bg = toc_items[0].styles.background
        cat_focused_fg = toc_items[0].styles.color
        cat_focused_ts = toc_items[0].styles.text_style

        await pilot.press("slash")
        await pilot.pause()
        cat_blurred_bg = toc_items[0].styles.background
        cat_blurred_fg = toc_items[0].styles.color
        cat_blurred_ts = toc_items[0].styles.text_style

    books = [
        {"bookId": "b1", "title": "第一本书", "readUpdateTime": 200},
        {"bookId": "b2", "title": "第二本书", "readUpdateTime": 100},
    ]
    lib_app = _make_shelf_app(books)
    async with lib_app.run_test(size=(80, 20)) as pilot:
        await pilot.pause()
        shelf_items = list(lib_app.screen.query("#books > ListItem").results(ListItem))
        linenos = list(lib_app.screen.query(".book-lineno").results(Static))

        # 未选中行保持透明背景。
        assert shelf_items[1].styles.background.a == 0

        # 聚焦选中行与目录弹窗完全一致，且行号列透明背景融入高亮条并继承聚焦前景/字形。
        assert shelf_items[0].styles.background == cat_focused_bg
        assert shelf_items[0].styles.color == cat_focused_fg
        assert shelf_items[0].styles.text_style == cat_focused_ts
        assert linenos[0].styles.background.a == 0
        assert linenos[0].styles.color == cat_focused_fg
        assert linenos[0].styles.text_style == cat_focused_ts
        assert linenos[1].styles.text_style.dim is True
        assert linenos[0].styles.text_style.dim is not True

        # 按 / 将焦点移至搜索框后，失焦选中行与目录失焦态完全一致。
        await pilot.press("slash")
        await pilot.pause()
        assert shelf_items[0].styles.background == cat_blurred_bg
        assert shelf_items[0].styles.color == cat_blurred_fg
        assert shelf_items[0].styles.text_style == cat_blurred_ts
        assert linenos[0].styles.background.a == 0
        assert linenos[0].styles.color == cat_blurred_fg
        assert linenos[0].styles.text_style == cat_blurred_ts


async def test_startup_config_warnings_display_in_message_host_with_default_fallback() -> None:
    """配置解析告警在应用挂载后通过右上角消息浮层展示，并回退默认相对行号。"""
    books = [
        {"bookId": "b1", "title": "第一本书", "readUpdateTime": 200},
        {"bookId": "b2", "title": "第二本书", "readUpdateTime": 100},
    ]
    app = _make_shelf_app(
        books,
        config_warnings=("配置文件读取或解析失败，已使用默认设置。",),
    )
    async with app.run_test(size=(80, 20)) as pilot:
        await pilot.pause()
        assert any("配置文件读取或解析失败" in msg for msg in visible_messages(app))
        linenos = list(app.screen.query(".book-lineno").results(Static))
        assert [str(w.content) for w in linenos] == [" 1", " 1"]


async def test_bookshelf_hovered_visible_first_row_keeps_transparent_background_and_highlight() -> (
    None
):
    """鼠标停留在可视首行并滚动书架时，未选中可视首行保持透明背景，且悬停选中行保留高亮背景。"""
    books = [
        {"bookId": f"b{i}", "title": f"书籍 {i:02d}", "readUpdateTime": 1000 - i}
        for i in range(1, 21)
    ]
    app = _make_shelf_app(books)
    async with app.run_test(size=(80, 10)) as pilot:
        await pilot.pause()
        shelf = app.screen.query_one("#books", ListView)
        items = list(shelf.query(ListItem))

        def row_bgs(y: int) -> list[str | None]:
            strip = app.screen._compositor.render_strips(Size(80, 10))[y]
            return list(
                dict.fromkeys(
                    (seg.style.bgcolor.name if seg.style and seg.style.bgcolor else None)
                    for seg in strip._segments
                )
            )

        # 悬停在当前选中的首行时，聚焦高亮背景应保持（不被 hover 规则覆盖为透明）。
        await pilot.hover("#books", offset=(5, 0))
        await pilot.pause()
        assert items[0].has_class("-hovered")
        assert items[0].has_class("-highlight")
        assert "color(4)" in row_bgs(0)

        # 下移并滚动列表后，新的可视首行（非第 1 条数据）虽带 -hovered，仍须保持默认透明背景。
        await pilot.press("1", "5", "j")
        await pilot.pause()
        assert row_bgs(0) == ["default"]
        assert "#000000" not in row_bgs(0)
