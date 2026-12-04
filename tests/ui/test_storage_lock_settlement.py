"""外部 SQLite 写锁不占用结算预算，失败区间保留原身份供重试。"""

import asyncio
import logging
import sqlite3
from dataclasses import replace
from pathlib import Path
from time import monotonic

import httpx
import pytest
from textual.app import App

from weread_cli.account.account import AccountService
from weread_cli.account.credentials import Credentials, CredentialStore
from weread_cli.core import diagnostics
from weread_cli.core.models import Book, Chapter, ChapterDocument
from weread_cli.storage.progress import ProgressStore
from weread_cli.ui.reader import ReaderScreen
from weread_cli.weread.provider import WereadProvider


@pytest.mark.parametrize("local_only", [False, True])
async def test_external_writer_preserves_failed_interval_without_blocking_ui(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    local_only: bool,
) -> None:
    """local_only 覆盖正常结算与登出；真实外部写锁必须立即失败且不丢章节信息。"""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(ReaderScreen, "on_mount", lambda self: None)
    assert diagnostics.configure()
    handler = diagnostics.logger.handlers[0]
    assert isinstance(handler, logging.handlers.RotatingFileHandler)

    def broken_log(*args: object, **kwargs: object) -> None:
        """args/kwargs 接收日志参数；日志故障不能把检查点失败升级为 UI 崩溃。"""
        raise OSError("private-log-marker")

    monkeypatch.setattr(handler, "emit", broken_log)
    book = Book("reader", "1", "书")
    chapter = Chapter("2", "旧章")
    store = ProgressStore(tmp_path / "progress.sqlite3")
    provider = WereadProvider(
        Credentials(vid="reader", skey="private-session-marker"),
        httpx.MockTransport(lambda request: httpx.Response(503)),
        tmp_path,
    )
    reader = ReaderScreen(
        provider, AccountService(CredentialStore()), book, chapter, progress=store
    )
    reader.document = ChapterDocument(book, chapter, "甲乙", "txt")
    reader.reading_clock.total = 2.5
    reader.time_anchor = "original-anchor"
    interval_id = reader.time_interval
    app: App[None] = App()
    async with app.run_test() as pilot:
        await app.push_screen(reader)
        writer = sqlite3.connect(store.path)
        writer.execute("BEGIN IMMEDIATE")
        try:
            started = monotonic()
            await asyncio.wait_for(reader.settle_before_transition(local_only=local_only), 1)
            assert monotonic() - started < 0.5
            await pilot.pause()
            assert reader.sync_task is None and not reader.syncing
            assert not store.time_intervals("reader", "1")
            # 切章后写入新检查点不能改绑旧区间的身份、位置或秒数。
            reader.document = replace(reader.document, chapter=Chapter("3", "新章"))
            reader.reading_clock.total += 1
            reader.time_anchor = "new-anchor"
        finally:
            writer.rollback()
            writer.close()
        assert reader.flush_reading_time()
        old, new = store.time_intervals("reader", "1")
        # 在线结算按整数秒冻结（2.0s）并将 0.5s 余量滚入下轮（1.5s），local_only 全量冻结（2.5s / 1.0s）。
        assert (old.interval_id, old.chapter_uid, old.anchor, old.seconds, old.status) == (
            interval_id,
            "2",
            "original-anchor",
            2.5 if local_only else 2.0,
            "local",
        )
        assert (new.chapter_uid, new.anchor, new.seconds) == (
            "3",
            "new-anchor",
            1.0 if local_only else 1.5,
        )
        assert reader.flush_reading_time()
        assert len(store.time_intervals("reader", "1")) == 2
        writer = sqlite3.connect(store.path)
        writer.execute("BEGIN EXCLUSIVE")
        try:
            assert not reader.refresh_reading_time_summary()
            assert "本地记录暂不可读" in reader.reading_time_status()
            await reader.synchronize()
            assert reader.sync_task is None and not reader.syncing
        finally:
            writer.rollback()
            writer.close()
        assert reader.flush_reading_time()
        assert "本地记录暂不可读" not in reader.reading_time_status()


async def test_external_writer_during_cleanup_does_not_crash_or_claim_save(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """tmp_path 隔离真实数据库；写锁在检查点成功后出现，覆盖 finally 的状态更新失败。"""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(ReaderScreen, "on_mount", lambda self: None)
    store = ProgressStore(tmp_path / "progress.sqlite3")
    book, chapter = Book("reader", "1", "书"), Chapter("2", "章")
    provider = WereadProvider(Credentials(vid="reader", skey="test"), cache_root=tmp_path)
    reader = ReaderScreen(
        provider, AccountService(CredentialStore()), book, chapter, progress=store
    )
    reader.document = ChapterDocument(book, chapter, "甲乙", "txt")
    reader.reading_clock.total = 2
    interval_id = reader.time_interval
    writer = sqlite3.connect(store.path)

    async def lock_after_checkpoint(
        *, manual: bool = False, time_interval: str | None = None
    ) -> None:
        """manual/time_interval 对齐同步接口；外部事务在 finally 前持有真实写锁。"""
        assert time_interval == interval_id
        writer.execute("BEGIN IMMEDIATE")

    monkeypatch.setattr(reader, "synchronize", lock_after_checkpoint)
    app: App[None] = App()
    async with app.run_test() as pilot:
        await app.push_screen(reader)
        try:
            started = monotonic()
            await reader.settle_before_transition()
            assert monotonic() - started < 0.5
            # 清理失败不能伪造 local/accepted；持久账本保留 current 等待恢复处理。
            assert store.time_intervals("reader", "1")[0].status == "current"
            await pilot.pause()
        finally:
            writer.rollback()
            writer.close()
