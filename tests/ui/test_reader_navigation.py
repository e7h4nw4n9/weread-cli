"""真实界面、只读 HTTP、SQLite 与原生排版下的图形阅读导航。"""

import asyncio
from pathlib import Path

import pytest
from support.ui_harness import reading_app, wait_for_page

from weread_cli.ui.graphics_screen import GraphicsScreen
from weread_cli.ui.help_screen import HelpScreen
from weread_cli.ui.library import LibraryScreen


async def test_book_opens_graphic_page_and_escape_returns_directly_to_shelf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """无需 g 进入书页，Esc 一步回书架并清理图像、临时文件与后台进程。"""
    async with reading_app(tmp_path, monkeypatch) as (app, pilot, store):
        await asyncio.wait_for(app.workers.wait_for_complete(), 15)
        assert isinstance(app.screen, GraphicsScreen)
        screen = await wait_for_page(app, pilot)
        assert not app.query("#reading-content")
        assert store.load("reader", "1") is not None
        directory = screen.session.directory
        previous = store.load("reader", "1")
        await pilot.press("g", "a", "/", "comma", "s")
        assert app.screen is screen and store.load("reader", "1") == previous
        await pilot.press("?")
        await pilot.pause()
        assert isinstance(app.screen, HelpScreen)
        await pilot.press("escape")
        await pilot.pause()
        assert app.screen is screen and store.load("reader", "1") == previous
        await pilot.press("escape")
        await pilot.pause()
        assert isinstance(app.screen, LibraryScreen)
        assert screen.picture.image is None and not directory.exists()
        await pilot.press("q")
        assert not app.is_running


async def test_catalogue_cancel_keeps_position_and_selection_jumps_to_chapter_start(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """目录定位当前章，取消不变更位置；弹窗隔离阅读按键，选择后从目标章首阅读。"""
    from textual.widgets import Label, ListView

    async with reading_app(tmp_path, monkeypatch) as (app, pilot, store):
        screen = await wait_for_page(app, pilot)
        previous = store.load("reader", "1")
        picture = screen.picture.image
        await pilot.press("t")
        catalogue = app.screen.query_one("#toc-chapters", ListView)
        assert catalogue.index == 0
        assert [str(label.content) for label in catalogue.query(Label)] == [
            "第一部分",
            "  第一章",
            "尾声",
        ]
        await pilot.press("]", "+", "shift+up", "shift+right", "g", "a", "comma", "s")
        assert screen.document.chapter.uid == "2"
        assert (
            screen.font_scale == 1.0
            and screen.line_height == 1.6
            and screen.letter_spacing_scale == 1.0
        )
        await pilot.press("escape")
        assert app.screen is screen and screen.picture.image == picture
        assert store.load("reader", "1") == previous
        await pilot.press("t", "j", "enter")
        changed = await wait_for_page(app, pilot)
        assert changed.document.chapter.uid == "3" and changed.current_page == 0
        saved = store.load("reader", "1")
        assert saved is not None and saved.chapter_uid == "3"


@pytest.mark.parametrize("ignore_cancellation", [False, True])
async def test_quick_chapter_changes_discard_old_http_result_and_respect_boundaries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    ignore_cancellation: bool,
) -> None:
    """ignore_cancellation 使外部旧请求取消后仍返回；最终书页与进度只能属于最新目标。"""
    pending, cancelled = asyncio.Event(), asyncio.Event()
    async with reading_app(
        tmp_path,
        monkeypatch,
        blocked=(3, pending, cancelled),
        ignore_cancellation=ignore_cancellation,
    ) as (app, pilot, store):
        first = await wait_for_page(app, pilot)
        await pilot.press("]")
        await asyncio.wait_for(pending.wait(), 3)
        await pilot.press("]")
        await asyncio.wait_for(cancelled.wait(), 3)
        last = await wait_for_page(app, pilot)
        assert last.document.chapter.uid == "4"
        position = store.load("reader", "1")
        assert position is not None and position.chapter_uid == "4"
        assert first.picture.image is None and not first.session.directory.exists()
        await pilot.press("]")
        assert app.screen is last and store.load("reader", "1") == position
        await pilot.press("t", "k", "k", "enter")
        chapter = await wait_for_page(app, pilot)
        assert chapter.document.chapter.uid == "2"
        await pilot.press("[")
        assert app.screen is chapter


async def test_loading_does_not_stack_catalogue_over_a_pending_chapter(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """正文等待期间 t 给出等待反馈，避免异步完成后把图形页压在未结束的目录之上。"""
    pending, cancelled = asyncio.Event(), asyncio.Event()
    async with reading_app(tmp_path, monkeypatch, blocked=(3, pending, cancelled)) as (
        app,
        pilot,
        _,
    ):
        await wait_for_page(app, pilot)
        await pilot.press("]")
        await asyncio.wait_for(pending.wait(), 3)
        await pilot.press("t")
        assert not app.screen.query("#toc-chapters")
        await pilot.press("]")
        await asyncio.wait_for(cancelled.wait(), 3)
        assert (await wait_for_page(app, pilot)).document.chapter.uid == "4"


async def test_selecting_current_chapter_in_catalogue_starts_at_its_beginning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同章续读锚点可恢复，但目录 Enter 明确重回章首，不复用旧锚点。"""
    from weread_cli.reading.source_positions import prepare_document

    async with reading_app(tmp_path, monkeypatch) as (app, pilot, store):
        original = await wait_for_page(app, pilot)
        prepared = prepare_document(original.document.source)
        anchor = prepared.anchor_from_source(original.document.source.index("微信"))
        saved = store.save(original.document, anchor, updated_at=100)
        await pilot.press("escape", "enter")
        resumed = await wait_for_page(app, pilot)
        assert resumed.reading_anchor == anchor and store.load("reader", "1") == saved
        await pilot.press("t", "enter")
        restarted = await wait_for_page(app, pilot)
        assert restarted.document.chapter.uid == "2" and restarted.current_page == 0
        assert restarted.session.page_map is not None
        assert restarted.reading_anchor == restarted.session.page_map.first_anchor(0)
        assert restarted.reading_anchor != anchor
        changed = store.load("reader", "1")
        assert changed is not None and changed.updated_at > saved.updated_at
