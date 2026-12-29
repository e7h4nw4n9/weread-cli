"""真实 Pilot、SQLite 与书架/书页接线下的按 s 同步、拒绝重试与重启补传验证。"""

import asyncio
from pathlib import Path

import pytest
from support.ui_harness import CloudServer, open_page, sync_app, visible_messages
from textual.widgets import Footer, Header, Static

from weread_cli.ui.library import LibraryScreen


async def test_idle_sync_and_reflow_do_not_create_additional_reading_events(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """翻页仅本地落盘不自动回传，恢复及重排不增加写入，按 s 才手动同步并在空闲时提示。"""
    server = CloudServer()
    async with sync_app(tmp_path, monkeypatch, server) as (app, pilot, store):
        screen = await open_page(app, pilot)
        text = str(screen.query_one("#graphics-status", Static).content)
        assert "第 " in text and not any(word in text for word in ("字号", "行距", "同步"))
        assert not screen.query(Header) and not screen.query(Footer)
        assert not server.writes and store.pending_position("reader", "1") is None
        await pilot.press("l")
        saved = store.load("reader", "1")
        assert saved is not None and store.pending_position("reader", "1") is not None
        await pilot.press("plus", "shift+up")
        await asyncio.wait_for(app.workers.wait_for_complete(), 15)
        assert store.load("reader", "1") == saved
        assert not server.writes
        await pilot.press("s")
        await asyncio.wait_for(server.started.wait(), 5)
        await asyncio.wait_for(app.workers.wait_for_complete(), 15)
        assert len(server.writes) == 1 and screen.sync is not None
        assert store.pending_position("reader", "1") is None
        assert store.sync_receipt("reader", "1") is not None
        await pilot.press("s")
        await asyncio.wait_for(app.workers.wait_for_complete(), 5)
        await pilot.pause()
        assert len(server.writes) == 1
        assert any("不足 1 秒" in msg for msg in visible_messages(app))


@pytest.mark.parametrize("removed_from_shelf", [False, True])
async def test_offline_position_is_automatically_uploaded_after_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, removed_from_shelf: bool
) -> None:
    """离线先本地保存，重启在书架核实云端后自动补传，不使用重启时间作为阅读时间。"""
    server = CloudServer()
    async with sync_app(tmp_path, monkeypatch, server) as (app, pilot, store):
        await open_page(app, pilot)
        await pilot.press("l")
        saved = store.load("reader", "1")
        server.offline = True
        await pilot.press("escape")
        await asyncio.wait_for(app.workers.wait_for_complete(), 10)
        assert isinstance(app.screen, LibraryScreen)
        assert store.pending_position("reader", "1") is not None and not server.writes
    server.offline = False
    server.empty_shelf = removed_from_shelf
    async with sync_app(tmp_path, monkeypatch, server) as (app, _, store):
        await asyncio.wait_for(app.workers.wait_for_complete(), 15)
        assert len(server.writes) == 1
        assert store.pending_position("reader", "1") is None
        assert store.load("reader", "1") == saved


async def test_explicit_refusal_waits_for_s_instead_of_automatic_resend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """服务拒绝后离书不重发，重新选书时按 s 才执行显式重试。"""
    server = CloudServer()
    server.refuse = True
    async with sync_app(tmp_path, monkeypatch, server) as (app, pilot, store):
        await open_page(app, pilot)
        await pilot.press("l", "s")
        await asyncio.wait_for(app.workers.wait_for_complete(), 10)
        assert len(server.writes) == 1
        await pilot.press("escape")
        await asyncio.wait_for(app.workers.wait_for_complete(), 10)
        assert len(server.writes) == 1 and store.pending_position("reader", "1") is not None
        server.refuse = False
        await open_page(app, pilot)
        await pilot.press("s")
        await asyncio.wait_for(app.workers.wait_for_complete(), 10)
        assert len(server.writes) == 2 and store.pending_position("reader", "1") is None


async def test_first_reading_creates_pending_but_reopening_does_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """首次显示正文属于阅读事件并在离书时完成首次同步；已有本地位置的自动恢复不产生新事件。"""
    server = CloudServer()
    server.cloud = {}
    async with sync_app(tmp_path, monkeypatch, server) as (app, pilot, store):
        await open_page(app, pilot)
        pending = store.pending_position("reader", "1")
        assert pending is not None
        await pilot.press("escape")
        await asyncio.wait_for(app.workers.wait_for_complete(), 10)
        assert len(server.writes) == 1
        assert store.pending_position("reader", "1") is None
        await open_page(app, pilot)
        assert store.pending_position("reader", "1") is None
        assert len(server.writes) == 1
