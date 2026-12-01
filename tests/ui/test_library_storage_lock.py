"""真实书架操作遇外部 SQLite 排他锁时保持可用，不把读取失败当成无记录。"""

import asyncio
import sqlite3
from pathlib import Path

import pytest
from test_reader_lifecycle import reading_app, wait_for_page
from textual.pilot import Pilot
from textual.widgets import ListView

from weread_tui.core import diagnostics
from weread_tui.ui.app import WereadApp
from weread_tui.ui.library import LibraryScreen
from weread_tui.ui.reader import ReaderScreen


async def wait_for_library(app: WereadApp, pilot: Pilot[None]) -> LibraryScreen:
    """等待 app/pilot 完成实际返回书架及相关后台任务。"""

    async def ready() -> LibraryScreen:
        """仅以实际书架成为当前屏幕为返回条件。"""
        while True:
            screen = app.screen
            if isinstance(screen, LibraryScreen):
                return screen
            await pilot.pause(0.02)

    library = await asyncio.wait_for(ready(), 5)
    await app.workers.wait_for_complete()
    return library


@pytest.mark.parametrize(
    "operation,stage",
    [
        ("return", "library.order"),
        ("open", "library.open"),
        ("sync", "library.sync"),
    ],
)
async def test_library_survives_real_exclusive_lock_and_recovers_after_release(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    stage: str,
) -> None:
    """operation 通过 Pilot/正式后台入口触发；stage 验证安全诊断，不替换存储方法。"""
    async with reading_app(tmp_path, monkeypatch, cloud={}) as (app, pilot, store):
        await wait_for_page(app, pilot)
        if operation != "return":
            await pilot.press("escape")
            await wait_for_library(app, pilot)
        assert diagnostics.configure()
        log = tmp_path / ".local/state/weread-tui/weread.log"
        before = log.stat().st_size
        writer = sqlite3.connect(store.path)
        writer.execute("BEGIN EXCLUSIVE")
        try:
            if operation == "return":
                await pilot.press("escape")
                library = await wait_for_library(app, pilot)
            else:
                screen = app.screen
                assert isinstance(screen, LibraryScreen)
                library = screen
                if operation == "open":
                    await pilot.press("enter")
                else:
                    library.retry_pending_books()
                await app.workers.wait_for_complete()
            await pilot.pause()
            assert app.is_running and app.screen is library
            assert not any(isinstance(screen, ReaderScreen) for screen in app.screen_stack)
            assert library.books and len(library.query_one("#books", ListView).children) == len(
                library.books
            )
            content = log.read_bytes()[before:].decode()
            assert f'"stage": "{stage}"' in content
            assert '"exception": "OperationalError"' in content
            assert '"frames": [' in content
            assert "private" not in content
        finally:
            writer.rollback()
            writer.close()
        # 排他锁释放后，重试仍可打开已保存位置，不需退出或重建应用。
        await pilot.press("enter")
        page = await wait_for_page(app, pilot)
        assert page.document.chapter.uid == "2"
