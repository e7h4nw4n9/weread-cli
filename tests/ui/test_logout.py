"""清除登录的 CLI 和真实界面行为。"""

import asyncio
from pathlib import Path

import pytest
from test_position_sync_ui import open_page, sync_app
from test_session_recovery import RecoveryServer
from textual.widgets import Input

from weread_tui.account.credentials import Credentials
from weread_tui.ui.login import LoginScreen


async def test_palette_logout_keeps_progress_and_cancel_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """通过命令面板清除、扫码与取消，阅读进度及缓存保留。"""
    server = RecoveryServer(cancel=True)
    async with sync_app(tmp_path, monkeypatch, server) as (app, pilot, store):
        await open_page(app, pilot)
        saved = store.load("reader", "1")
        await pilot.press("ctrl+p")
        app.screen.query_one(Input).value = "退出登录"
        await pilot.pause()
        await pilot.press("down", "enter")
        async with asyncio.timeout(15):
            while not isinstance(app.screen, LoginScreen):
                await pilot.pause(0.02)
        assert app.account.credentials == Credentials()
        assert app.recovery is None
        await pilot.press("escape")
        await pilot.pause()
        assert app.is_running
        assert app.query_one("#login").display
        assert store.load("reader", "1") == saved
