"""验证全应用统一 1 列竖直滚动条、图形阅读页 0 列豁免与内容右侧避让留白。"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest
from rich.cells import cell_len
from support.ui_harness import wait_for_library, wait_for_workers, wait_until
from textual.app import App, ComposeResult
from textual.pilot import Pilot
from textual.screen import Screen
from textual.widget import Widget
from textual.widgets import Input, ListItem, ListView, Static

from weread_cli.account.account import AccountService
from weread_cli.account.credentials import Credentials, CredentialStore
from weread_cli.core.models import Chapter
from weread_cli.ui import login as login_module
from weread_cli.ui.annotation_modal import AnnotationModal
from weread_cli.ui.app import WereadApp
from weread_cli.ui.catalogue import CatalogueScreen
from weread_cli.ui.continuous_pages import ContinuousPages
from weread_cli.ui.help_screen import HelpScreen
from weread_cli.ui.login import ApiKeyScreen, LoginScreen
from weread_cli.ui.navigation import VimScroll
from weread_cli.ui.task_messages import MessageHost


def _make_app(books: list[dict[str, object]]) -> WereadApp:
    """构造带本地模拟接口的 WereadApp，进入书架用于全页面滚动条布局验证。"""

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/userInfo":
            return httpx.Response(200, json={})
        if request.url.path == "/r/weread-skills":
            return httpx.Response(200)
        if request.url.path.endswith("getLoginUid"):
            return httpx.Response(200, json={"uid": "qr-uid"})
        if request.content:
            data = json.loads(request.content)
            if data.get("api_name") == "/shelf/sync":
                return httpx.Response(200, json={"books": books})
        return httpx.Response(200, json={})

    store = CredentialStore()
    store.warning = ""
    store.save(Credentials(vid="reader", skey="session", api_key="wrk-test"))
    return WereadApp(AccountService(store, httpx.MockTransport(respond)))


class _ReaderViewportProbeScreen(Screen[None]):
    """在 WereadApp 中挂载 ContinuousPages，验证全局 CSS 不会覆盖阅读视口 0 列滚动条。"""

    def compose(self) -> ComposeResult:
        yield ContinuousPages()


def _assert_one_col_scrollbar(widget: Widget) -> None:
    """断言目标滚动容器样式为 1 列竖直滚动条且保持 auto 槽位策略。"""
    assert widget.styles.scrollbar_size_vertical == 1
    assert widget.styles.scrollbar_gutter == "auto"


async def _wait_for_vertical_scrollbar(
    pilot: Pilot[Any],
    widget: Widget,
    label: str,
) -> None:
    """等待 widget 完成排版并激活竖直滚动条。"""
    await wait_until(
        pilot,
        lambda: widget.max_scroll_y > 0,
        description=f"等待 {label} 完成排版并显示竖直滚动条",
    )


def _scrollbar_columns_and_left_cell(
    screen: Screen[Any],
    y: int,
) -> tuple[list[int], str | None]:
    """返回屏幕第 y 行中所有竖直滚动条单元格列号及紧邻其左侧一列的字符。"""
    strip = screen._compositor.render_strips(screen.size)[y]
    cells: list[tuple[str, bool]] = []
    for segment in strip:
        is_scrollbar = bool(
            segment.style and segment.style.meta and "@mouse.down" in segment.style.meta
        )
        for char in segment.text:
            width = max(1, cell_len(char))
            cells.append((char, is_scrollbar))
            for _ in range(width - 1):
                cells.append(("", is_scrollbar))
    sb_cols = [col for col, (_char, is_sb) in enumerate(cells) if is_sb]
    if not sb_cols:
        return [], None
    left_col = sb_cols[0] - 1
    if left_col < 0:
        return sb_cols, None
    return sb_cols, cells[left_col][0]


def _assert_rows_have_one_col_scrollbar_and_left_gap(
    screen: Screen[Any],
    row_range: range,
) -> None:
    """断言 row_range 内每行均存在严格 1 列宽滚动条且紧邻左侧 1 列为空白避让格。"""
    checked = 0
    for y in row_range:
        sb_cols, left_char = _scrollbar_columns_and_left_cell(screen, y)
        if not sb_cols:
            continue
        checked += 1
        assert len(sb_cols) == 1, f"第 {y} 行滚动条宽度应为 1 列，实际为 {sb_cols}"
        assert left_char == " ", f"第 {y} 行滚动条左侧应留空 1 列，实际紧贴字符 {left_char!r}"
    assert checked > 0, "未在目标行范围内检测到竖直滚动条"


async def test_app_unifies_vertical_scrollbar_to_one_column_and_keeps_reader_hidden() -> None:
    """WereadApp 下所有非阅读页面竖直滚动条统一为 1 列，图形阅读页保持 0 列完整视口宽度。"""
    books = [
        {"bookId": f"b{i}", "title": f"测试书籍 {i:02d}", "readUpdateTime": 1000 - i}
        for i in range(1, 25)
    ]
    chapters = [Chapter(f"c{i}", f"第 {i} 章 章节标题") for i in range(1, 25)]
    app = _make_app(books)

    async with app.run_test(size=(80, 16)) as pilot:
        library = await wait_for_library(app, pilot)
        shelf = library.query_one("#books", ListView)
        await _wait_for_vertical_scrollbar(pilot, shelf, "书架列表")
        _assert_one_col_scrollbar(shelf)
        assert shelf.scrollbar_size_vertical == 1
        _assert_one_col_scrollbar(library.query_one(MessageHost))

        modal_cases: list[tuple[Screen[Any], str, bool]] = [
            (CatalogueScreen(chapters, "c1"), "#toc-chapters", True),
            (HelpScreen("library"), "#help-body", True),
            (
                AnnotationModal("\n".join(f"第 {i} 行注释内容" for i in range(1, 25))),
                "#annotation-body",
                True,
            ),
            (LoginScreen(app.account), "#login-dialog", False),
            (ApiKeyScreen(), "#api-key-dialog", False),
        ]
        for modal, selector, expect_active_scrollbar in modal_cases:
            await app.push_screen(modal)
            await pilot.pause()
            target = modal.query_one(selector)
            _assert_one_col_scrollbar(target)
            if expect_active_scrollbar:
                await _wait_for_vertical_scrollbar(pilot, target, selector)
                assert target.scrollbar_size_vertical == 1
            await app.pop_screen()
            await wait_for_workers(app)

        # 图形阅读页 ContinuousPages 保持 0 列滚动条与完整视口列宽
        probe_screen = _ReaderViewportProbeScreen()
        await app.push_screen(probe_screen)
        await pilot.pause()
        pages = probe_screen.query_one(ContinuousPages)
        assert pages.styles.scrollbar_size_vertical == 0
        assert pages.scrollbar_size_vertical == 0
        assert pages.content_size.width == 80
        await app.pop_screen()
        await wait_for_workers(app)


async def test_standalone_modals_keep_one_column_vertical_scrollbar() -> None:
    """独立挂载于裸 App 的弹窗与滚动基类同样默认采用 1 列竖直滚动条。"""
    chapters = [Chapter(f"c{i}", f"第 {i} 章") for i in range(1, 20)]
    account = AccountService(
        CredentialStore(),
        httpx.MockTransport(lambda _request: httpx.Response(200, json={"uid": "qr-uid"})),
    )

    cases: list[tuple[Screen[Any], str]] = [
        (CatalogueScreen(chapters, "c1"), "#toc-chapters"),
        (HelpScreen("graphics"), "#help-body"),
        (AnnotationModal("长注释\n" * 20), "#annotation-body"),
        (LoginScreen(account), "#login-dialog"),
        (ApiKeyScreen(), "#api-key-dialog"),
    ]
    for screen, target_selector in cases:
        app = App[None]()
        async with app.run_test(size=(70, 16)) as pilot:
            await app.push_screen(screen)
            await pilot.pause()
            _assert_one_col_scrollbar(screen.query_one(target_selector))
            _assert_one_col_scrollbar(screen.query_one(MessageHost))
            await app.pop_screen()
            await asyncio.wait_for(app.workers.wait_for_complete(), timeout=5.0)


async def test_list_screens_leave_one_column_gap_before_scrollbar() -> None:
    """书架与目录在超长标题触发竖直滚动时，滚动条宽为 1 列且紧邻左侧保留 1 列空白避让。"""
    long_title = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    books = [
        {"bookId": f"b{i}", "title": f"书{i:02d}_{long_title}", "readUpdateTime": 1000 - i}
        for i in range(1, 20)
    ]
    app = _make_app(books)
    async with app.run_test(size=(56, 12)) as pilot:
        library = await wait_for_library(app, pilot)
        shelf = library.query_one("#books", ListView)
        await _wait_for_vertical_scrollbar(pilot, shelf, "书架超长书单")
        first_item = shelf.query(ListItem).first()
        assert first_item.styles.padding.right == 1
        _assert_rows_have_one_col_scrollbar_and_left_gap(
            library,
            range(shelf.region.y, shelf.region.bottom),
        )

        chapters = [Chapter(f"c{i}", f"第{i:02d}章_{long_title}") for i in range(1, 20)]
        cat_screen = CatalogueScreen(chapters, "c1")
        await app.push_screen(cat_screen)
        await pilot.pause()
        toc = cat_screen.query_one("#toc-chapters", ListView)
        await _wait_for_vertical_scrollbar(pilot, toc, "目录弹窗")
        toc_item = toc.query(ListItem).first()
        assert toc_item.styles.padding.right == 1
        _assert_rows_have_one_col_scrollbar_and_left_gap(
            cat_screen,
            range(toc.region.y, toc.region.bottom),
        )
        await app.pop_screen()
        await wait_for_workers(app)


async def test_scrollable_modals_leave_one_column_gap_before_scrollbar(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """帮助、注释、API Key 与登录弹窗触发竖直滚动时，内容/输入框与 1 列滚动条间均保留 1 列空白。"""
    monkeypatch.setattr(login_module, "has_graphics_protocol", lambda: False)
    app = _make_app([])

    # 帮助弹窗（窄宽触发多行说明折行）与注释弹窗
    async with app.run_test(size=(46, 14)) as pilot:
        await wait_for_library(app, pilot)

        help_screen = HelpScreen("graphics")
        await app.push_screen(help_screen)
        await pilot.pause()
        help_body = help_screen.query_one("#help-body", VimScroll)
        assert help_body.max_scroll_y > 0
        first_section = help_body.query(".help-section").first()
        assert (
            first_section.content_region.right
            == help_body.content_region.right - help_body.scrollbar_size_vertical - 1
        )
        _assert_rows_have_one_col_scrollbar_and_left_gap(
            help_screen,
            range(help_body.region.y, help_body.region.bottom),
        )
        await app.pop_screen()

        dense_note = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789" * 10
        ann_screen = AnnotationModal(dense_note)
        await app.push_screen(ann_screen)
        await pilot.pause()
        ann_body = ann_screen.query_one("#annotation-body", VimScroll)
        ann_content = ann_screen.query_one("#annotation-content", Static)
        assert ann_body.max_scroll_y > 0
        assert (
            ann_content.content_region.right
            == ann_body.content_region.right - ann_body.scrollbar_size_vertical - 1
        )
        _assert_rows_have_one_col_scrollbar_and_left_gap(
            ann_screen,
            range(ann_body.region.y, ann_body.region.bottom),
        )
        await app.pop_screen()
        await wait_for_workers(app)

    # 极矮窗口触发 API Key 弹窗（滚至底部露出输入框）与扫码登录弹窗（显示字符二维码）竖直滚动
    compact_app = _make_app([])
    async with compact_app.run_test(size=(48, 10)) as pilot:
        await wait_for_library(compact_app, pilot)

        api_key_screen = ApiKeyScreen()
        await compact_app.push_screen(api_key_screen)
        await pilot.pause()
        api_dialog = api_key_screen.query_one("#api-key-dialog")
        api_input = api_key_screen.query_one("#api-key", Input)
        assert api_dialog.max_scroll_y > 0
        api_dialog.scroll_end(animate=False)
        await pilot.pause()
        assert api_input.region.y < api_dialog.content_region.bottom
        assert (
            api_input.region.right
            == api_dialog.content_region.right - api_dialog.scrollbar_size_vertical - 1
        )
        _assert_rows_have_one_col_scrollbar_and_left_gap(
            api_key_screen,
            range(api_dialog.content_region.y, api_dialog.content_region.bottom),
        )
        await compact_app.pop_screen()

        login_screen = LoginScreen(compact_app.account)
        await compact_app.push_screen(login_screen)
        qr_widget = login_screen.query_one("#qr", Static)
        await wait_until(
            pilot,
            lambda: qr_widget.display and bool(str(qr_widget.content)),
            description="扫码登录字符二维码完成渲染",
        )
        login_dialog = login_screen.query_one("#login-dialog")
        assert login_dialog.max_scroll_y > 0
        assert qr_widget.styles.margin.right == 1
        assert (
            qr_widget.region.right
            <= login_dialog.content_region.right - login_dialog.scrollbar_size_vertical - 1
        )
        _assert_rows_have_one_col_scrollbar_and_left_gap(
            login_screen,
            range(login_dialog.content_region.y, login_dialog.content_region.bottom),
        )
        await compact_app.pop_screen()
        await wait_for_workers(compact_app)


async def test_non_scrolling_modals_keep_symmetric_horizontal_inset() -> None:
    """无滚动条态下，注释、API Key 与帮助弹窗搜索栏距左右边框均保持 2 列对称内边距。"""
    app = _make_app([])
    async with app.run_test(size=(70, 20)) as pilot:
        await wait_for_library(app, pilot)

        ann_screen = AnnotationModal("短注释对称性验证。")
        await app.push_screen(ann_screen)
        await pilot.pause()
        ann_dialog = ann_screen.query_one("#annotation-dialog")
        ann_body = ann_screen.query_one("#annotation-body", VimScroll)
        ann_content = ann_screen.query_one("#annotation-content", Static)
        assert ann_body.max_scroll_y == 0
        assert ann_content.content_region.x - (ann_dialog.region.x + 1) == 2
        assert (ann_dialog.region.right - 1) - ann_content.content_region.right == 2
        await app.pop_screen()

        api_key_screen = ApiKeyScreen()
        await app.push_screen(api_key_screen)
        await pilot.pause()
        api_dialog = api_key_screen.query_one("#api-key-dialog")
        api_input = api_key_screen.query_one("#api-key", Input)
        assert api_dialog.max_scroll_y == 0
        assert api_input.region.x - (api_dialog.region.x + 1) == 2
        assert (api_dialog.region.right - 1) - api_input.region.right == 2
        await app.pop_screen()

        help_screen = HelpScreen("library")
        await app.push_screen(help_screen)
        await pilot.pause()
        await pilot.press("slash")
        await pilot.pause()
        help_dialog = help_screen.query_one("#help-dialog")
        help_search_input = help_screen.query_one("#help-search Input", Input)
        assert help_search_input.region.x - (help_dialog.region.x + 1) == 2
        assert (help_dialog.region.right - 1) - help_search_input.region.right == 2
        await app.pop_screen()
        await wait_for_workers(app)
