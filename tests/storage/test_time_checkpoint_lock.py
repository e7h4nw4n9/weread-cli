"""失败时长在同一存储实例中保留原会话身份，不随阅读器移除丢失。"""

import sqlite3
from pathlib import Path

import pytest

from weread_cli.storage.progress import ProgressStore
from weread_cli.storage.reading_time import TimeInterval


def test_next_reader_checkpoint_retries_original_session_snapshot(tmp_path: Path) -> None:
    """tmp_path 隔离数据库；真实写锁释放后，新会话检查点重试旧区间且不重复累计。"""
    store = ProgressStore(tmp_path / "progress.sqlite3")
    interval = TimeInterval("old", "a", "book", "chapter-1", 2.5, "old-anchor")
    writer = sqlite3.connect(store.path)
    writer.execute("BEGIN IMMEDIATE")
    try:
        with pytest.raises(sqlite3.OperationalError):
            store.time_checkpoint("old-session", interval)
        assert store.unsaved_time["old"][0] == "old-session"
        assert store.unsaved_time["old"][1].status == "local"
    finally:
        writer.rollback()
        writer.close()
    store.time_checkpoint("new-session", TimeInterval("new", "a", "book", "chapter-2", 1))
    old, new = store.time_intervals("a", "book")
    assert (old.interval_id, old.chapter_uid, old.anchor, old.seconds, old.status) == (
        "old",
        "chapter-1",
        "old-anchor",
        2.5,
        "local",
    )
    assert new.chapter_uid == "chapter-2"
    assert not store.unsaved_time
    store.flush_time_checkpoints()
    assert len(store.time_intervals("a", "book")) == 2
    with sqlite3.connect(store.path) as database:
        assert database.execute(
            "SELECT session_id FROM reading_time WHERE interval_id='old'"
        ).fetchone() == ("old-session",)
