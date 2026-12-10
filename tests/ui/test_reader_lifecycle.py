"""通过真实书页、临时 SQLite 及受控 HTTP 验证云端恢复生命周期。"""

import asyncio
from pathlib import Path

import pytest
from support.ui_harness import reader_for, reading_app, wait_for_page

from weread_cli.ui.library import LibraryScreen


async def test_cloud_adoption_survives_another_sync_until_catalogue_cancel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """目录期间采用云端后再同步，取消仍显示已落盘云端位置并清理旧页资源。"""
    cloud: dict[str, int] = {}
    async with reading_app(tmp_path, monkeypatch, cloud=cloud) as (app, pilot, store):
        original = await wait_for_page(app, pilot)
        reader = reader_for(app)
        assert reader.sync is not None and original.reading_anchor is not None
        reader.sync.record(original.document, original.reading_anchor, updated_at=100)
        cloud.update(chapterUid=3, chapterOffset=0, updateTime=200, progress=30)
        directory = original.session.directory
        await pilot.press("t")
        await reader.synchronize()
        adopted = store.load("reader", "1")
        assert adopted is not None and adopted.chapter_uid == "3"
        assert reader.pending_cloud_resume is not None
        await reader.synchronize()
        assert not hasattr(reader.sync, "remote") and reader.pending_cloud_resume is not None
        await pilot.press("escape")
        restored = await wait_for_page(app, pilot)
        assert restored is not original and restored.document.chapter.uid == "3"
        assert restored.reading_anchor == adopted.anchor
        assert store.load("reader", "1") == adopted
        assert original.picture.image is None and not directory.exists()


@pytest.mark.parametrize("choice", ["cancel", "select"])
async def test_catalogue_close_during_delayed_sync_respects_explicit_selection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    choice: str,
) -> None:
    """choice 决定取消或选章；迟到 HTTP 只能恢复未被明确操作替代的原书页。"""
    cloud: dict[str, int] = {}
    entered, release = asyncio.Event(), asyncio.Event()
    async with reading_app(tmp_path, monkeypatch, cloud=cloud, gate=(entered, release)) as (
        app,
        pilot,
        store,
    ):
        original = await wait_for_page(app, pilot)
        reader = reader_for(app)
        assert reader.sync is not None and original.reading_anchor is not None
        reader.sync.record(original.document, original.reading_anchor, updated_at=100)
        cloud.update(chapterUid=4, chapterOffset=0, updateTime=200, progress=30)
        await pilot.press("t")
        task = asyncio.create_task(reader.synchronize())
        await asyncio.wait_for(entered.wait(), 3)
        try:
            if choice == "select":
                await pilot.press("j", "enter")
                selected = await wait_for_page(app, pilot)
                assert selected.document.chapter.uid == "3"
            else:
                await pilot.press("escape")
            release.set()
            await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 3)
            current = await wait_for_page(app, pilot)
            assert current.document.chapter.uid == ("3" if choice == "select" else "4")
            saved = store.load("reader", "1")
            assert saved is not None and saved.chapter_uid == current.document.chapter.uid
            assert original.picture.image is None and not original.session.directory.exists()
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("exit_reason", ["leave", "login"])
async def test_late_sync_after_leaving_book_keeps_new_screen_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    exit_reason: str,
) -> None:
    """离书中的同步响应不能重新打开书页或访问已移除控件。"""
    cloud: dict[str, int] = {}
    entered, release = asyncio.Event(), asyncio.Event()
    async with reading_app(tmp_path, monkeypatch, cloud=cloud, gate=(entered, release)) as (
        app,
        pilot,
        _store,
    ):
        original = await wait_for_page(app, pilot)
        reader = reader_for(app)
        assert reader.sync is not None and original.reading_anchor is not None
        reader.sync.record(original.document, original.reading_anchor, updated_at=100)
        cloud.update(chapterUid=4, chapterOffset=0, updateTime=200, progress=30)
        task = asyncio.create_task(reader.synchronize())
        await asyncio.wait_for(entered.wait(), 3)
        try:
            if exit_reason == "login":
                from weread_cli.ui.session_recovery import SessionExpired

                await app.on_session_expired(SessionExpired(reader))
            else:
                original.action_back()

            async def leaving() -> None:
                """等待控制器开始离书后才放行外部响应。"""
                while not reader.transitioning:
                    await pilot.pause(0.02)

            await asyncio.wait_for(leaving(), 3)
            release.set()
            await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 3)
            await pilot.pause()
            await asyncio.wait_for(app.workers.wait_for_complete(), 5)
            if exit_reason == "login":
                from weread_cli.ui.login import LoginScreen

                assert isinstance(app.screen, LoginScreen)
            else:
                assert isinstance(app.screen, LibraryScreen)
            assert reader.pending_cloud_resume is None
            assert original.picture.image is None and not original.session.directory.exists()
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)
