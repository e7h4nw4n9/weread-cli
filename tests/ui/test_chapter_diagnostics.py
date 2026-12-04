"""章节读取失败通过安全本地日志诊断。"""

import asyncio
from pathlib import Path

import httpx
import pytest
from textual.app import App

from weread_cli.account.account import AccountService
from weread_cli.account.credentials import Credentials, CredentialStore
from weread_cli.core import diagnostics
from weread_cli.core.models import Book, Chapter
from weread_cli.ui.reader import ReaderScreen
from weread_cli.weread.provider import WereadProvider


async def test_chapter_http_failure_is_logged_without_private_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """tmp_path 隔离日志与缓存；HTTP 故障通过实际章节读取入口触发。"""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    assert diagnostics.configure()
    transport = httpx.MockTransport(
        lambda request: httpx.Response(503, text="private-response-marker")
    )
    account = AccountService(CredentialStore(), transport=transport)
    provider = WereadProvider(
        Credentials(vid="reader", skey="private-session-marker"), transport, tmp_path
    )
    app = App[None]()
    async with app.run_test() as pilot:
        await app.push_screen(
            ReaderScreen(provider, account, Book("reader", "1", "书"), Chapter("2", "章"))
        )
        await pilot.pause()
        await asyncio.wait_for(app.workers.wait_for_complete(), 10)
        text = (tmp_path / ".local/state/weread-cli/weread.log").read_text()
        assert "chapter.load" in text
        assert "private-response-marker" not in text and "private-session-marker" not in text
