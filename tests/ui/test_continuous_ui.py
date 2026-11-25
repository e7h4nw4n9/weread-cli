"""真实图形页滚动、布局跳页与阅读锚点恢复。"""

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
from textual.app import App
from textual.pilot import Pilot
from textual_image._terminal import CellSize, get_cell_size
from textual_image.widget import Image

from weread_tui.ui.graphics_screen import GraphicsScreen
from weread_tui.account.credentials import Credentials
from weread_tui.core.models import Book
from weread_tui.core.models import Chapter
from weread_tui.core.models import ChapterDocument
from weread_tui.storage.progress import ProgressStore
from weread_tui.weread.provider import WereadProvider
from weread_tui.terminal.terminal import TerminalCapabilities


@pytest.fixture
async def continuous_view(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[tuple[App[None], Pilot[None], GraphicsScreen, ProgressStore]]:
    """tmp_path 隔离真缓存/进度；monkeypatch 仅指定终端单元格像素，正文与分页真实。"""
    monkeypatch.setattr(get_cell_size, "_result", CellSize(8, 16), raising=False)
    provider = WereadProvider(Credentials(vid="reader", skey="session"),
                              httpx.MockTransport(lambda request: httpx.Response(200, json={})), tmp_path / "resources")
    document = ChapterDocument(Book("reader", "1", "书"), Chapter("2", "长章"), "中文连续阅读 English。" * 500, "txt")
    store = ProgressStore(tmp_path / "progress.sqlite3")
    app = App[None]()
    async with app.run_test(size=(80, 30)) as pilot:
        screen = GraphicsScreen(provider, document, TerminalCapabilities(8, 16, True), progress=store)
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
    await pilot.press(*(["j"] * 8))
    await asyncio.wait_for(app.workers.wait_for_complete(), 15)
    assert viewport.scroll_offset.y == 8
    changed = store.load("reader", "1")
    assert changed is not None and before is not None and changed.anchor != before.anchor
    assert screen.visible_lines and screen.visible_characters > 0
    assert changed.anchor in [line.anchor for line in screen.visible_lines]
    await pilot.press("L", "L", "L")
    await asyncio.wait_for(app.workers.wait_for_complete(), 15)
    assert screen.current_page == 3
    assert len(list(screen.query(".book-page"))) <= 4
    assert len(list(screen.session.directory.glob("page-*.png"))) <= 4
    await pilot.press("H")
    await asyncio.wait_for(app.workers.wait_for_complete(), 15)
    assert screen.current_page == 2


async def test_scrolled_anchor_survives_reflow_without_changing_read_time(
    continuous_view: tuple[App[None], Pilot[None], GraphicsScreen, ProgressStore],
) -> None:
    """实际滚动后重排，原字符仍在视口中，SQLite 保存时间不被重排刷新。"""
    app, pilot, screen, store = continuous_view
    await pilot.press(*(["j"] * 8))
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


async def test_font_and_spacing_bounds_accept_fast_input_and_stop_at_limits(
    continuous_view: tuple[App[None], Pilot[None], GraphicsScreen, ProgressStore],
) -> None:
    """快速输入达到 8–40 / 0.2–4.0 边界；额外按键不再排版，也不修改阅读时间。"""
    app, pilot, screen, store = continuous_view
    saved = store.load("reader", "1")
    for key, count, expected in [("plus", 14, (40, 1.6)), ("minus", 20, (8, 1.6)),
                                 ("shift+up", 15, (8, 4.0)), ("shift+down", 25, (8, 0.2))]:
        for _ in range(count):
            app.simulate_key(key)
        await pilot.pause()
        await asyncio.wait_for(app.workers.wait_for_complete(), 20)
        assert screen.rendered_settings == expected
        previous = screen.session
        await pilot.press(key)
        await asyncio.wait_for(app.workers.wait_for_complete(), 5)
        assert screen.session is previous
        assert store.load("reader", "1") == saved


async def test_page_jump_followed_immediately_by_reflow_keeps_the_requested_content(
    continuous_view: tuple[App[None], Pilot[None], GraphicsScreen, ProgressStore],
) -> None:
    """跳页图像还在准备就调整字号时，排版应保留刚请求的内容，而不是跳回旧页。"""
    app, pilot, screen, store = continuous_view
    assert screen.session.page_map is not None
    expected = screen.session.page_map.first_anchor(1)
    assert expected is not None
    app.simulate_key("L")
    app.simulate_key("plus")
    await pilot.pause()
    await asyncio.wait_for(app.workers.wait_for_complete(), 20)
    assert screen.reading_anchor == expected
    assert screen.session.page_map.line_for(expected) in screen.visible_lines
    saved = store.load("reader", "1")
    assert saved is not None and saved.anchor == expected


async def test_failed_far_page_returns_to_last_displayed_content(
    continuous_view: tuple[App[None], Pilot[None], GraphicsScreen, ProgressStore], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """外部栅格进程失败时恢复最后成功画面，不把空白目标记成阅读进度。"""
    import sys
    from typing import Any
    app, pilot, screen, store = continuous_view
    before = screen.pages.scroll_offset.y
    saved = store.load("reader", "1")
    spawn = asyncio.create_subprocess_exec
    async def fail(*command: str, **options: Any) -> asyncio.subprocess.Process:
        """仅替换真实进程边界，保留管道与进程回收。"""
        return await spawn(sys.executable, "-c", "import sys; sys.stdin.read(); raise SystemExit(1)", **options)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fail)
    for _ in range(5):
        app.simulate_key("L")
    await pilot.pause()
    await asyncio.wait_for(app.workers.wait_for_complete(), 10)
    assert screen.pages.scroll_offset.y == before
    assert screen.picture.image is not None
    assert store.load("reader", "1") == saved


async def test_lowercase_moves_visible_character_cursor_and_uppercase_turns_pages(
    continuous_view: tuple[App[None], Pilot[None], GraphicsScreen, ProgressStore],
) -> None:
    """h/l 逐字移动且不重排 PDF；H/L 跳布局页，光标覆盖层实际可见。"""
    app, pilot, screen, store = continuous_view
    before = screen.session
    pdf_time = (before.directory / "chapter.pdf").stat().st_mtime_ns
    assert screen.cursor_anchor is not None and screen.cursor_anchor.text_offset == 0
    await pilot.press("l")
    await asyncio.wait_for(app.workers.wait_for_complete(), 10)
    assert screen.cursor_anchor is not None and screen.cursor_anchor.text_offset == 1
    assert screen.reading_anchor == screen.cursor_anchor
    marker = screen.query_one("#reading-cursor", Image)
    assert marker.display and marker.image is not None
    saved = store.load("reader", "1")
    assert saved is not None and saved.anchor == screen.cursor_anchor
    await pilot.press("h")
    await asyncio.wait_for(app.workers.wait_for_complete(), 10)
    assert screen.cursor_anchor is not None and screen.cursor_anchor.text_offset == 0
    assert screen.session is before and (before.directory / "chapter.pdf").stat().st_mtime_ns == pdf_time
    await pilot.press("L")
    await asyncio.wait_for(app.workers.wait_for_complete(), 10)
    assert screen.current_page == 1
    await pilot.press("H")
    await asyncio.wait_for(app.workers.wait_for_complete(), 10)
    assert screen.current_page == 0


async def test_character_cursor_crosses_page_boundary_without_repagination(
    continuous_view: tuple[App[None], Pilot[None], GraphicsScreen, ProgressStore],
) -> None:
    """从下一页首字向左移动应显示上一页尾字，并保存实际字符。"""
    app, pilot, screen, store = continuous_view
    session = screen.session
    await pilot.press("L")
    await asyncio.wait_for(app.workers.wait_for_complete(), 10)
    mapping = session.page_map
    assert mapping is not None and screen.cursor_anchor is not None
    expected = mapping.adjacent_character(screen.cursor_anchor, -1)
    assert expected is not None and expected.page == 0
    await pilot.press("h")
    await asyncio.wait_for(app.workers.wait_for_complete(), 10)
    assert screen.cursor_anchor == expected.anchor
    assert screen.pages.character_visible(expected)
    assert screen.pages.cursor.widget.display
    assert screen.session is session
    saved = store.load("reader", "1")
    assert saved is not None and saved.anchor == expected.anchor
