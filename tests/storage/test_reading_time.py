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


def test_book_level_checkpoint_rebind_not_sent_revert_and_safe_delete(tmp_path: Path) -> None:
    """书籍级区间支持跨章更新元数据、整数秒不拆余量行、not_sent 原子撤回与仅删 current 记录。"""
    import json
    from dataclasses import asdict

    from weread_tui.core.models import Book, Chapter, ChapterDocument
    from weread_tui.reading.source_positions import prepare_document

    store = ProgressStore(tmp_path / "progress.sqlite3")
    book = Book("a", "b", "书")
    doc1 = ChapterDocument(book, Chapter("c1", "第一章"), "甲乙", "txt")
    doc2 = ChapterDocument(book, Chapter("c2", "第二章"), "丙丁", "txt")
    anchor1 = prepare_document(doc1.source, "txt").anchor_from_source(1)
    anchor2 = prepare_document(doc2.source, "txt").anchor_from_source(1)

    # 1. 同一书籍级 current 区间跨章 checkpoint 时，chapter_uid 与 anchor 同步更新
    store.time_checkpoint(
        "s1", TimeInterval("iv-book", "a", "b", "c1", 20.0, json.dumps(asdict(anchor1)))
    )
    store.time_checkpoint(
        "s1", TimeInterval("iv-book", "a", "b", "c2", 60.0, json.dumps(asdict(anchor2)))
    )
    current_row = store.time_intervals("a", "b")[0]
    assert (current_row.chapter_uid, current_row.seconds, current_row.anchor) == (
        "c2",
        60.0,
        json.dumps(asdict(anchor2)),
    )

    # 2. start_time_attempt 同步更新区间位置元数据；整数秒不产生额外 local 余量行
    store.save(doc2, anchor2, sync_offset=1)
    event2 = store.pending_position("a", "b")
    assert event2 is not None
    # 故意传入旧章节元数据的时间区间，验证 start_time_attempt 改绑为 event2 的新章位置
    store.time_checkpoint(
        "s1", TimeInterval("iv-int", "a", "b", "c1", 60.0, json.dumps(asdict(anchor1)))
    )
    assert store.start_time_attempt(
        TimeInterval("iv-int", "a", "b", "c1", 60.0, json.dumps(asdict(anchor1))),
        event2,
        previous_pending=event2,
    )
    records = {item.interval_id: item for item in store.time_intervals("a", "b")}
    assert len(records) == 2  # 没有因整数秒拆出多余的 local 行
    assert records["iv-int"].status == "intent"
    assert records["iv-int"].chapter_uid == "c2"
    assert records["iv-int"].anchor == json.dumps(asdict(anchor2))

    # 3. intent 状态绝不可被 delete_current_time_interval 删除
    assert not store.delete_current_time_interval("iv-int")

    # 4. rebind_time_attempt 在 intent 状态下原子切换位置与 attempt
    store.save(doc1, anchor1, sync_offset=1)
    event1 = store.pending_position("a", "b")
    assert event1 is not None
    assert store.rebind_time_attempt("iv-int", event2, event1, previous_pending=event1)
    rebound = next(item for item in store.time_intervals("a", "b") if item.interval_id == "iv-int")
    assert rebound.chapter_uid == "c1"
    assert rebound.anchor == json.dumps(asdict(anchor1))
    assert store.pending_position("a", "b", attempt=True) == event1

    # 5. revert_not_sent_time_attempt 原子撤销 attempt 并还原为 current，随后可安全删除
    store.revert_not_sent_time_attempt("iv-int", event1)
    assert store.pending_position("a", "b", attempt=True) is None
    reverted = next(item for item in store.time_intervals("a", "b") if item.interval_id == "iv-int")
    assert reverted.status == "current"
    assert store.delete_current_time_interval("iv-int")
    assert all(item.interval_id != "iv-int" for item in store.time_intervals("a", "b"))

    # 6. unknown 与 local 记录绝不可被 delete_current_time_interval 删除
    store.time_checkpoint("s1", TimeInterval("iv-local", "a", "b", "c1", 5.0, "", "local"))
    store.time_checkpoint("s1", TimeInterval("iv-unk", "a", "b", "c1", 10.0, "", "unknown"))
    assert not store.delete_current_time_interval("iv-local")
    assert not store.delete_current_time_interval("iv-unk")
    remaining_ids = {item.interval_id for item in store.time_intervals("a", "b")}
    assert {"iv-book", "iv-local", "iv-unk"} == remaining_ids

    # 7. time_checkpoints 在外部写锁冲突时须保留全部批次快照（不因首个失败丢失第二个离线桶）
    writer = sqlite3.connect(store.path)
    writer.execute("BEGIN IMMEDIATE")
    try:
        with pytest.raises(sqlite3.OperationalError):
            store.time_checkpoints(
                "s2",
                [
                    TimeInterval("iv-batch-on", "a", "b", "c1", 2.0, "", "local"),
                    TimeInterval("iv-batch-off", "a", "b", "c2", 8.5, "", "local"),
                ],
            )
        assert {"iv-batch-on", "iv-batch-off"} <= set(store.unsaved_time)
    finally:
        writer.rollback()
        writer.close()
    store.flush_time_checkpoints()
    saved_map = {item.interval_id: item for item in store.time_intervals("a", "b")}
    assert saved_map["iv-batch-on"].seconds == 2.0
    assert saved_map["iv-batch-off"].seconds == 8.5
