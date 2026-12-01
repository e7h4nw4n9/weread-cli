"""连续翻章使用真实 Pilot、章节加载和首帧进度保存。"""

import asyncio
from pathlib import Path

import pytest
from test_reader_navigation import reading_app, wait_for_page

from weread_tui.core.models import Book, Chapter, ChapterDocument
from weread_tui.ui.reader import ReaderScreen
from weread_tui.weread.chapter_protocol import ContentError
from weread_tui.weread.provider import WereadProvider


@pytest.mark.parametrize("next_key,previous_key", [("l", "h"), ("right", "left"), ("space", "h")])
async def test_single_page_chapters_cross_once_and_stop_at_book_boundaries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    next_key: str,
    previous_key: str,
) -> None:
    """next_key/previous_key 覆盖普通翻页键；单页每次只跨一章且全书不循环。"""
    async with reading_app(tmp_path, monkeypatch) as (app, pilot, store):
        first = await wait_for_page(app, pilot)
        assert first.session.page_count == 1
        await pilot.press(previous_key)
        assert app.screen is first
        await pilot.press(next_key)
        second = await wait_for_page(app, pilot)
        assert second.document.chapter.uid == "3" and second.current_page == 0
        position = store.load("reader", "1")
        assert position is not None and position.chapter_uid == "3"
        await pilot.press(next_key)
        last = await wait_for_page(app, pilot)
        assert last.document.chapter.uid == "4"
        await pilot.press(next_key)
        assert app.screen is last
        await pilot.press(previous_key)
        assert (await wait_for_page(app, pilot)).document.chapter.uid == "3"


async def test_previous_chapter_first_frame_and_saved_progress_are_at_last_page(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """长章从末页直接显示并落盘，显式方括号切章仍从章首显示。"""
    original = WereadProvider.get_chapter

    async def long_chapter(
        provider: WereadProvider,
        book: Book,
        chapter: Chapter,
        *,
        prefer_cache: bool = False,
    ) -> ChapterDocument:
        """复用正式读取，再为首章提供足以分页的测试正文。"""
        document = await original(provider, book, chapter, prefer_cache=prefer_cache)
        if chapter.uid == "2":
            return ChapterDocument(book, chapter, "连续翻章测试正文。" * 1000, "txt")
        return document

    monkeypatch.setattr(WereadProvider, "get_chapter", long_chapter)
    async with reading_app(tmp_path, monkeypatch) as (app, pilot, store):
        first = await wait_for_page(app, pilot)
        assert first.session.page_count > 2
        await pilot.press("]")
        await wait_for_page(app, pilot)
        await pilot.press("h")
        previous = await wait_for_page(app, pilot)
        assert previous.current_page == previous.session.page_count - 1
        assert previous.session.page_map is not None
        position = store.load("reader", "1")
        assert position is not None
        assert position.anchor == previous.session.page_map.first_anchor(previous.current_page)
        await pilot.press("]")
        await wait_for_page(app, pilot)
        await pilot.press("[")
        assert (await wait_for_page(app, pilot)).current_page == 0


async def test_page_request_cannot_cross_before_boundary_frame_is_displayed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同一事件内连续输入只到达目标末页，下一次实际输入才跨章。"""
    original = WereadProvider.get_chapter

    async def long_chapter(
        provider: WereadProvider,
        book: Book,
        chapter: Chapter,
        *,
        prefer_cache: bool = False,
    ) -> ChapterDocument:
        """book/chapter 沿用真实目录，为每章提供多页正文。"""
        await original(provider, book, chapter, prefer_cache=prefer_cache)
        return ChapterDocument(book, chapter, "等待真实边界画面。" * 500, "txt")

    monkeypatch.setattr(WereadProvider, "get_chapter", long_chapter)
    async with reading_app(tmp_path, monkeypatch) as (app, pilot, _):
        screen = await wait_for_page(app, pilot)
        for _ in range(screen.session.page_count + 3):
            screen.action_next_page()
        assert app.screen is screen and not screen.chapter_requested

        async def boundary_is_visible() -> None:
            """等待实际目标帧，不等待已被连续输入取消的旧视口任务。"""
            while (
                screen.current_page != screen.session.page_count - 1
                or screen.pages.displayed_row != screen.pages.target_row
            ):
                await pilot.pause(0.02)

        await asyncio.wait_for(boundary_is_visible(), 15)
        await pilot.pause()
        assert screen.current_page == screen.session.page_count - 1
        await pilot.press("l")
        assert (await wait_for_page(app, pilot)).document.chapter.uid == "3"


async def test_loading_discards_page_keys_and_failure_retry_keeps_target(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """加载时的翻页不积压，失败重试同一目标章而非自动跳过。"""
    original = WereadProvider.get_chapter
    entered, release = asyncio.Event(), asyncio.Event()
    attempts = 0

    async def failing_chapter(
        provider: WereadProvider,
        book: Book,
        chapter: Chapter,
        *,
        prefer_cache: bool = False,
    ) -> ChapterDocument:
        """目标章首次等待后失败，下一次明确重试才成功。"""
        nonlocal attempts
        if chapter.uid == "3":
            attempts += 1
            if attempts == 1:
                entered.set()
                await release.wait()
                raise ContentError("测试章节加载失败")
        return await original(provider, book, chapter, prefer_cache=prefer_cache)

    monkeypatch.setattr(WereadProvider, "get_chapter", failing_chapter)
    async with reading_app(tmp_path, monkeypatch) as (app, pilot, store):
        await wait_for_page(app, pilot)
        saved = store.load("reader", "1")
        await pilot.press("l")
        await asyncio.wait_for(entered.wait(), 3)
        await pilot.press("l", "space", "right", "h")
        release.set()
        await asyncio.wait_for(app.workers.wait_for_complete(), 15)
        assert isinstance(app.screen, ReaderScreen)
        assert app.screen.chapter.uid == "3" and attempts == 1
        assert store.load("reader", "1") == saved
        await pilot.press("r")
        screen = await wait_for_page(app, pilot)
        assert screen.document.chapter.uid == "3" and screen.current_page == 0
        assert attempts == 2
