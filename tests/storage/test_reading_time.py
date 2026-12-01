"""临时数据库验证账本隔离、绝对检查点和事务回滚。"""

import sqlite3
from pathlib import Path

import pytest

from weread_tui.storage.progress import ProgressStore
from weread_tui.storage.reading_time import TimeInterval, checkpoint


def test_checkpoint_recovery_and_account_isolation(tmp_path: Path) -> None:
    """tmp_path 隔离数据库；重启保留旧小数秒，未知区间不自动重发。"""
    store = ProgressStore(tmp_path / "progress.sqlite3")
    store.time_checkpoint("old", TimeInterval("first", "a", "book", "c1", 5.25, "position"))
    store.time_checkpoint("old", TimeInterval("first", "a", "book", "c1", 10.75, "last-position"))
    store.time_checkpoint("old", TimeInterval("unknown", "a", "book", "c1", 3.5, status="unknown"))
    store.time_checkpoint("old", TimeInterval("other", "b", "book", "c1", 9))
    restarted = ProgressStore(store.path)
    restarted.recover_reading_time("a", "book", "new")
    records = restarted.time_intervals("a", "book")
    assert [(item.seconds, item.status) for item in records] == [(10.75, "local"), (3.5, "unknown")]
    assert records[0].anchor == "last-position"
    assert restarted.time_intervals("b", "book")[0].status == "current"
    restarted.time_checkpoint("new", TimeInterval("second", "a", "book", "c2", 1.25))
    assert sum(item.seconds for item in restarted.time_intervals("a", "book")) == 15.5


def test_shared_transaction_rolls_back_time_and_position_intent(tmp_path: Path) -> None:
    """tmp_path 提供共库；业务事务失败时位置与时长意图都不留下半次写入。"""
    store = ProgressStore(tmp_path / "progress.sqlite3")
    with pytest.raises(RuntimeError), sqlite3.connect(store.path) as database:
        checkpoint(database, "run", TimeInterval("interval", "a", "b", "c", 5.125))
        database.execute("INSERT INTO position_sync VALUES ('a', 'b', 'attempt', 'intent')")
        raise RuntimeError("模拟写入前中断")
    assert store.time_intervals("a", "b") == []
    assert store.pending_position("a", "b", attempt=True) is None


def test_time_intent_is_atomic_and_restart_keeps_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """tmp_path/monkeypatch 验证两类意图一起提交或回滚，重启不把意图当成未发送。"""
    import weread_tui.storage.progress as progress_module
    from weread_tui.core.models import Book, Chapter, ChapterDocument
    from weread_tui.reading.source_positions import prepare_document

    store = ProgressStore(tmp_path / "progress.sqlite3")
    document = ChapterDocument(Book("a", "b", "书"), Chapter("c", "章"), "正文", "txt")
    anchor = prepare_document(document.source, "txt").anchor_from_source(0)
    store.save(document, anchor, sync_offset=0)
    event = store.pending_position("a", "b")
    assert event is not None
    interval = TimeInterval("interval", "a", "b", "c", 1.9)
    store.time_checkpoint("old", interval)
    from weread_tui.storage.sync_records import put_record

    original = put_record

    def fail(*args: object) -> None:
        """args 为位置事务参数；模拟第二条意图写入失败。"""
        raise sqlite3.OperationalError("模拟事务故障")

    monkeypatch.setattr(progress_module, "put_record", fail)
    with pytest.raises(sqlite3.OperationalError):
        store.start_time_attempt(interval, event)
    assert store.time_intervals("a", "b") == [interval]
    assert store.pending_position("a", "b", attempt=True) is None
    monkeypatch.setattr(progress_module, "put_record", original)
    assert store.start_time_attempt(interval, event)
    assert not store.start_time_attempt(interval, event)
    store.time_checkpoint("old", TimeInterval("interval", "a", "b", "c", 99))
    assert store.time_intervals("a", "b")[0].seconds == 1
    restarted = ProgressStore(store.path)
    restarted.recover_reading_time("a", "b", "new")
    records = restarted.time_intervals("a", "b")
    assert [(item.seconds, item.status) for item in records] == [
        (1, "unknown"),
        (pytest.approx(0.9), "local"),
    ]
    assert restarted.pending_position("a", "b", attempt=True) == event
