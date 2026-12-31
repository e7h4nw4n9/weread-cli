"""真实图形页滚动、布局跳页与阅读锚点恢复。"""

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
from textual import events
from textual.app import App
from textual.pilot import Pilot

from weread_cli.account.credentials import Credentials
from weread_cli.core.models import Book, Chapter, ChapterDocument
from weread_cli.rendering.render_spec import DynamicLayout
from weread_cli.storage.progress import ProgressStore
from weread_cli.terminal.terminal import TerminalCapabilities
from weread_cli.ui.graphics_screen import GraphicsScreen, GraphicsSessionOptions
from weread_cli.weread.provider import WereadProvider


@pytest.fixture
async def continuous_view(
    tmp_path: Path,
) -> AsyncIterator[tuple[App[None], Pilot[None], GraphicsScreen, ProgressStore]]:
    """tmp_path 隔离真缓存/进度。"""
    provider = WereadProvider(
        Credentials(vid="reader", skey="session"),
        httpx.MockTransport(lambda request: httpx.Response(200, json={})),
        tmp_path / "resources",
    )
    document = ChapterDocument(
        Book("reader", "1", "书"), Chapter("2", "长章"), "中文连续阅读 English。" * 500, "txt"
    )
    store = ProgressStore(tmp_path / "progress.sqlite3")
    app = App[None]()
    async with app.run_test(size=(80, 30)) as pilot:
        screen = GraphicsScreen(
            provider,
            document,
            TerminalCapabilities(8, 16, True),
            session=GraphicsSessionOptions(progress=store),
        )
        await app.push_screen(screen)
        await pilot.pause()
        await asyncio.wait_for(app.workers.wait_for_complete(), 15)
        yield app, pilot, screen, store


async def test_scrolling_uses_visible_lines_and_keeps_only_nearby_page_images(
    continuous_view: tuple[App[None], Pilot[None], GraphicsScreen, ProgressStore],
) -> None:
    """continuous_view 使用真书页；滚动改变可见锚点而不保留整章图片。"""
    app, pilot, screen, store = continuous_view
    viewport = screen.query_one("#graphics-page")
    assert viewport.virtual_size.height > viewport.content_size.height
    before = store.load("reader", "1")
    screen.pages.move(8)
    await asyncio.wait_for(app.workers.wait_for_complete(), 15)
    assert viewport.scroll_offset.y == 8
    changed = store.load("reader", "1")
    assert changed is not None and before is not None and changed.anchor != before.anchor
    assert screen.visible_lines and screen.visible_characters > 0
    assert changed.anchor in [line.anchor for line in screen.visible_lines]
    await pilot.press("l", "l", "l")
    await asyncio.wait_for(app.workers.wait_for_complete(), 15)
    assert screen.current_page == 3
    assert len(list(screen.query(".book-page"))) <= 4
    assert len(list(screen.session.directory.glob("page-*.png"))) <= 4
    await pilot.press("h")
    await asyncio.wait_for(app.workers.wait_for_complete(), 15)
    assert screen.current_page == 2


async def test_scrolled_anchor_survives_reflow_without_changing_read_time(
    continuous_view: tuple[App[None], Pilot[None], GraphicsScreen, ProgressStore],
) -> None:
    """实际滚动后重排，原字符仍在视口中，SQLite 保存时间不被重排刷新。"""
    app, pilot, screen, store = continuous_view
    screen.pages.move(8)
    await asyncio.wait_for(app.workers.wait_for_complete(), 15)
    saved = store.load("reader", "1")
    assert saved is not None
    await pilot.press("plus", "shift+up")
    await asyncio.wait_for(app.workers.wait_for_complete(), 15)
    assert screen.reading_anchor == saved.anchor and store.load("reader", "1") == saved
    assert screen.session.page_map is not None
    line = screen.session.page_map.line_for(saved.anchor)
    assert line in screen.visible_lines
    await pilot.resize_terminal(100, 40)
    await asyncio.wait_for(app.workers.wait_for_complete(), 15)
    assert store.load("reader", "1") == saved
    assert screen.session.page_map.line_for(saved.anchor) in screen.visible_lines


async def test_font_and_spacing_are_not_limited_to_old_ranges(
    continuous_view: tuple[App[None], Pilot[None], GraphicsScreen, ProgressStore],
) -> None:
    """字号、行距与字间距可以越过旧上限，重排不改变阅读时间。"""
    app, pilot, screen, store = continuous_view
    saved = store.load("reader", "1")
    screen.action_font(2.0)
    screen.action_spacing(3.0)
    screen.action_letter_spacing(2.0)
    await pilot.pause()
    await asyncio.wait_for(app.workers.wait_for_complete(), 20)
    assert screen.rendered_layout == DynamicLayout(3.0, 4.6, 3.0)
    assert store.load("reader", "1") == saved


async def test_page_jump_followed_immediately_by_reflow_keeps_the_requested_content(
    continuous_view: tuple[App[None], Pilot[None], GraphicsScreen, ProgressStore],
) -> None:
    """跳页图像还在准备就调整字号时，排版应保留刚请求的内容，而不是跳回旧页。"""
    app, pilot, screen, store = continuous_view
    assert screen.session.page_map is not None
    expected = screen.session.page_map.first_anchor(1)
    assert expected is not None
    app.simulate_key("l")
    app.simulate_key("plus")
    await pilot.pause()
    await asyncio.wait_for(app.workers.wait_for_complete(), 20)
    assert screen.reading_anchor == expected
    assert screen.session.page_map.line_for(expected) in screen.visible_lines
    saved = store.load("reader", "1")
    assert saved is not None and saved.anchor == expected


async def test_failed_far_page_returns_to_last_displayed_content(
    continuous_view: tuple[App[None], Pilot[None], GraphicsScreen, ProgressStore],
) -> None:
    """渲染执行器失败时恢复最后成功画面，不把空白目标记成阅读进度。"""
    from support.fake_render_worker import FakeRenderWorker

    from weread_cli.rendering.graphics_render import RenderError

    app, pilot, screen, store = continuous_view
    before = screen.pages.scroll_offset.y
    saved = store.load("reader", "1")
    assert isinstance(screen.render_worker, FakeRenderWorker)

    def fail_request(job: dict[str, object]) -> None:
        """在渲染接缝处模拟远页栅格化失败。"""
        raise RenderError("模拟远页栅格失败")

    screen.render_worker.on_request = fail_request
    for _ in range(5):
        app.simulate_key("l")
    await pilot.pause()
    await asyncio.wait_for(app.workers.wait_for_complete(), 10)
    assert screen.pages.scroll_offset.y == before
    assert screen.picture.image is not None
    assert store.load("reader", "1") == saved


async def test_reading_keys_turn_pages_without_cursor(
    continuous_view: tuple[App[None], Pilot[None], GraphicsScreen, ProgressStore],
) -> None:
    """普通阅读只翻页，移除的按键不移动或刷新阅读位置。"""
    app, pilot, screen, store = continuous_view
    assert screen.session.page_map is not None
    assert screen.session.page_map.characters[0].width == pytest.approx(
        1.8 * screen.capabilities.cell_width, abs=0.01
    )
    saved = store.load("reader", "1")
    await pilot.press("j", "k", "up", "down", "H", "L")
    assert screen.current_page == 0 and store.load("reader", "1") == saved
    assert not screen.pages.selection_overlay.active
    for forward, backward in [
        ("l", "h"),
        ("right", "left"),
        ("space", "h"),
        ("pagedown", "pageup"),
    ]:
        await pilot.press(forward)
        await asyncio.wait_for(app.workers.wait_for_complete(), 15)
        assert screen.current_page == 1
        await pilot.press("b")
        await pilot.pause()
        assert screen.current_page == 1
        await pilot.press(backward)
        await asyncio.wait_for(app.workers.wait_for_complete(), 15)
        assert screen.current_page == 0
    assert not screen.pages.selection_overlay.active


async def test_mouse_scroll_is_ignored_on_reading_pages(
    continuous_view: tuple[App[None], Pilot[None], GraphicsScreen, ProgressStore],
) -> None:
    """阅读页拦截向上/向下鼠标与触控板滚动事件，目标行与滚动偏移量均不变，键盘翻页仍正常。"""
    app, pilot, screen, store = continuous_view
    # 先用键盘翻到第 1 页，确保向上与向下方向均存在可滚动空间。
    await pilot.press("l")
    await asyncio.wait_for(app.workers.wait_for_complete(), 15)
    assert screen.current_page == 1

    viewport = screen.pages
    before_row = viewport.scroll_offset.y
    before_target = viewport.target_row
    saved = store.load("reader", "1")
    assert before_row > 0

    down_event = events.MouseScrollDown(viewport, 5, 5, 0, 1, 0, False, False, False)
    viewport.post_message(down_event)
    await pilot.pause()
    await asyncio.wait_for(app.workers.wait_for_complete(), 15)
    assert viewport.scroll_offset.y == before_row
    assert viewport.target_row == before_target
    assert store.load("reader", "1") == saved

    up_event = events.MouseScrollUp(viewport, 5, 5, 0, -1, 0, False, False, False)
    viewport.post_message(up_event)
    await pilot.pause()
    await asyncio.wait_for(app.workers.wait_for_complete(), 15)
    assert viewport.scroll_offset.y == before_row
    assert viewport.target_row == before_target
    assert store.load("reader", "1") == saved

    # 禁用滚轮后，键盘整页翻页依然正常工作。
    await pilot.press("h")
    await asyncio.wait_for(app.workers.wait_for_complete(), 15)
    assert screen.current_page == 0
