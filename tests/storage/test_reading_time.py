"""临时数据库验证账本隔离、绝对检查点和事务回滚。"""

from pathlib import Path
import sqlite3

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
