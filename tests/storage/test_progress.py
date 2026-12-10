"""通过真实 SQLite 文件验证本地阅读记录。"""

import json
import sqlite3
from pathlib import Path

from weread_cli.core.models import Book, Chapter, ChapterDocument
from weread_cli.core.positions import ContentAnchor
from weread_cli.storage.progress import ProgressStore
from weread_cli.sync.models import PendingPosition, ReadingProgress


def test_position_survives_reopening_database_and_accounts_are_isolated(tmp_path: Path) -> None:
    """tmp_path 保存真实数据库；重建存储对象后仍按账号读取相同字符。"""
    path = tmp_path / "progress.sqlite3"
    document = ChapterDocument(Book("alice", "book", "书"), Chapter("chapter", "章"), "原文", "txt")
    anchor = ContentAnchor("t0", 1, document.revision)
    ProgressStore(path).save(document, anchor, updated_at=123.5)
    reopened = ProgressStore(path)
    saved = reopened.load("alice", "book")
    assert saved is not None
    assert saved.chapter_uid == "chapter"
    assert saved.anchor == anchor
    assert saved.updated_at == 123.5
    assert reopened.load("bob", "book") is None


def test_latest_chapter_and_previous_content_versions_remain_available(tmp_path: Path) -> None:
    """tmp_path 隔离数据库；切章更新最近位置，新版本不覆盖旧版本记录。"""
    store = ProgressStore(tmp_path / "progress.sqlite3")
    first = ChapterDocument(Book("alice", "book", "书"), Chapter("first", "首章"), "旧正文", "txt")
    old = store.save(first, ContentAnchor("t0", 1, first.revision), updated_at=10)
    second = ChapterDocument(first.book, Chapter("second", "次章"), "下一章", "txt")
    store.save(second, ContentAnchor("t0", 2, second.revision), updated_at=20)
    latest = store.load("alice", "book")
    assert latest is not None and latest.chapter_uid == "second"
    assert store.load("alice", "book", "first") == old
    changed = ChapterDocument(first.book, first.chapter, "新正文", "txt")
    store.save(changed, ContentAnchor("t0", 2, changed.revision), updated_at=30)
    assert store.load("alice", "book", "first", first.revision) == old
    latest = store.load("alice", "book")
    assert latest is not None and latest.anchor.revision == changed.revision


def test_block_sync_matches_by_position_fingerprint_ignoring_event_id_and_timestamp(
    tmp_path: Path,
) -> None:
    """拒绝阻塞按账号、书籍、章节、源偏移与锚点持久化并匹配，忽略事件标识与时间戳。"""
    path = tmp_path / "progress.sqlite3"
    store = ProgressStore(path)
    anchor = ContentAnchor("t0", 2, "rev-1")
    blocked_event = PendingPosition(
        "evt-1",
        ReadingProgress("alice", "book-1", "ch-2", anchor, 100.0),
        12,
    )
    store.block_sync(blocked_event)

    reopened = ProgressStore(path)
    same_position_other_event = PendingPosition(
        "iv-random-99",
        ReadingProgress("alice", "book-1", "ch-2", anchor, 999.5),
        12,
    )
    assert reopened.sync_blocked(same_position_other_event) is True

    # 持久化载荷不应包含随机事件标识或阅读时间戳。
    with sqlite3.connect(path) as conn:
        raw = conn.execute(
            "SELECT payload FROM position_sync WHERE account_id=? AND book_id=? AND kind='blocked'",
            ("alice", "book-1"),
        ).fetchone()
    assert raw is not None
    payload = json.loads(str(raw[0]))
    assert "event_id" not in payload
    assert "updated_at" not in payload

    # 任一位置指纹维度变化均不再命中旧阻塞记录。
    variants = [
        PendingPosition("evt-2", ReadingProgress("alice", "book-1", "ch-2", anchor, 100.0), 13),
        PendingPosition(
            "evt-2",
            ReadingProgress("alice", "book-1", "ch-2", ContentAnchor("t0", 3, "rev-1"), 100.0),
            12,
        ),
        PendingPosition(
            "evt-2",
            ReadingProgress("alice", "book-1", "ch-2", ContentAnchor("t1", 2, "rev-1"), 100.0),
            12,
        ),
        PendingPosition(
            "evt-2",
            ReadingProgress("alice", "book-1", "ch-2", ContentAnchor("t0", 2, "rev-2"), 100.0),
            12,
        ),
        PendingPosition("evt-2", ReadingProgress("alice", "book-1", "ch-3", anchor, 100.0), 12),
        PendingPosition("evt-2", ReadingProgress("alice", "book-2", "ch-2", anchor, 100.0), 12),
        PendingPosition("evt-2", ReadingProgress("bob", "book-1", "ch-2", anchor, 100.0), 12),
    ]
    for candidate in variants:
        assert reopened.sync_blocked(candidate) is False


def test_sync_blocked_is_backward_compatible_with_legacy_pending_position_payload(
    tmp_path: Path,
) -> None:
    """旧库中直接写入 PendingPosition.encode() 的阻塞记录无需迁移即可按位置指纹匹配。"""
    path = tmp_path / "legacy.sqlite3"
    store = ProgressStore(path)
    anchor = ContentAnchor("t0", 4, "rev-legacy")
    legacy_event = PendingPosition(
        "old-evt-id",
        ReadingProgress("alice", "book-1", "ch-5", anchor, 500.0),
        20,
    )
    with sqlite3.connect(path) as conn:
        conn.execute(
            "INSERT INTO position_sync VALUES (?, ?, ?, ?)",
            ("alice", "book-1", "blocked", legacy_event.encode()),
        )
        conn.commit()

    same_pos = PendingPosition(
        "new-interval-id",
        ReadingProgress("alice", "book-1", "ch-5", anchor, 888.0),
        20,
    )
    moved_pos = PendingPosition(
        "new-interval-id",
        ReadingProgress("alice", "book-1", "ch-5", ContentAnchor("t0", 5, "rev-legacy"), 888.0),
        24,
    )
    assert store.sync_blocked(same_pos) is True
    assert store.sync_blocked(moved_pos) is False

    # 损坏载荷安全降级为未阻塞，不抛出异常。
    with sqlite3.connect(path) as conn:
        conn.execute(
            "UPDATE position_sync SET payload=? WHERE account_id=? AND book_id=? AND kind='blocked'",
            ("{not-json", "alice", "book-1"),
        )
        conn.commit()
    assert store.sync_blocked(same_pos) is False


def test_finish_attempt_with_receipt_and_adopt_cloud_clear_stale_blocked_record(
    tmp_path: Path,
) -> None:
    """核实写入（带回执）或采用云端进度后清理陈旧阻塞记录；无回执清理意图不误删阻塞。"""
    store = ProgressStore(tmp_path / "cleanup.sqlite3")
    book = Book("alice", "book-1", "书")
    doc = ChapterDocument(book, Chapter("ch-2", "二章"), "甲乙丙丁", "txt")
    anchor = ContentAnchor("t0", 1, doc.revision)
    store.save(doc, anchor, updated_at=100.0, sync_offset=1)
    pending = store.pending_position("alice", "book-1")
    assert pending is not None

    # 1. 写入拒绝阻塞后，无回执的 finish_attempt 不得清理阻塞；带回执核实后原子清理。
    store.block_sync(pending)
    assert store.sync_blocked(pending) is True
    store.start_attempt(pending)
    store.finish_attempt(pending)
    assert store.sync_blocked(pending) is True
    store.start_attempt(pending)
    store.finish_attempt(pending, "ch-2:1:100")
    assert store.sync_blocked(pending) is False

    # 2. 存在 pending 时采用云端进度，原子清理阻塞记录。
    store.save(doc, anchor, updated_at=120.0, sync_offset=1)
    pending2 = store.pending_position("alice", "book-1")
    assert pending2 is not None
    store.block_sync(pending2)
    cloud_doc = ChapterDocument(book, Chapter("ch-3", "三章"), "戊己庚", "txt")
    cloud_anchor = ContentAnchor("t0", 2, cloud_doc.revision)
    assert store.adopt_cloud(pending2, cloud_doc, cloud_anchor, 200.0) is True
    assert store.sync_blocked(pending2) is False

    # 3. 无 pending 时采用云端进度（allow_no_pending=True），同样清理阻塞记录。
    saved = store.load("alice", "book-1")
    assert saved is not None
    no_pending_event = PendingPosition("iv-1", saved, 2)
    store.block_sync(no_pending_event)
    assert store.sync_blocked(no_pending_event) is True
    assert (
        store.adopt_cloud(
            no_pending_event,
            cloud_doc,
            ContentAnchor("t0", 3, cloud_doc.revision),
            260.0,
            allow_no_pending=True,
        )
        is True
    )
    assert store.sync_blocked(no_pending_event) is False


def test_last_opened_book_persists_overwrites_isolates_accounts_and_preserves_reading_invariants(
    tmp_path: Path,
) -> None:
    """本机最近打开记录支持覆写、重启持久化与账号隔离，且绝不改写本地阅读记录或待同步位置。"""
    path = tmp_path / "last_opened.sqlite3"
    store = ProgressStore(path)
    assert store.last_opened_book("alice") is None

    book_a = Book("alice", "book-a", "甲书")
    doc_a = ChapterDocument(book_a, Chapter("ch-1", "一章"), "正文甲", "txt")
    anchor_a = ContentAnchor("t0", 1, doc_a.revision)
    store.save(doc_a, anchor_a, updated_at=100.0)

    first = store.record_last_opened("alice", "book-a", opened_at=200.0)
    assert first.book_id == "book-a"
    assert first.opened_at == 200.0
    assert store.last_opened_book("alice") == first
    assert store.last_opened_book("bob") is None

    # 覆盖同账号的最近打开记录，同时写入另一账号的独立记录。
    second = store.record_last_opened("alice", "book-b", opened_at=350.0)
    bob_record = store.record_last_opened("bob", "book-c", opened_at=500.0)

    reopened = ProgressStore(path)
    assert reopened.last_opened_book("alice") == second
    assert reopened.last_opened_book("bob") == bob_record

    # 不变量：绝不修改 reading_progress 的阅读更新时间，也绝不制造待同步位置。
    saved = reopened.load("alice", "book-a")
    assert saved is not None
    assert saved.updated_at == 100.0
    assert reopened.reading_times("alice") == {"book-a": 100.0}
    assert reopened.pending_books("alice") == []
    assert reopened.pending_position("alice", "book-a") is None
    assert reopened.pending_position("alice", "book-b") is None


def test_book_layout_preferences_persist_isolate_and_delete(tmp_path: Path) -> None:
    """单书排版覆写按账号与书籍持久化、支持覆写与删除，且容忍非法历史脏数据。"""
    from weread_cli.storage.progress import BookLayoutPreference

    path = tmp_path / "layout.sqlite3"
    store = ProgressStore(path)
    assert store.book_layout("alice", "book-a") is None
    assert store.delete_book_layout("alice", "book-a") is False

    saved = store.save_book_layout(
        "alice",
        "book-a",
        font_scale=1.2,
        line_height=1.8,
        letter_spacing_scale=0.6,
        updated_at=100.0,
    )
    assert saved == BookLayoutPreference(1.2, 1.8, 0.6, 100.0)
    assert store.book_layout("alice", "book-a") == saved
    assert store.book_layout("alice", "book-b") is None
    assert store.book_layout("bob", "book-a") is None

    updated = store.save_book_layout(
        "alice",
        "book-a",
        font_scale=1.3,
        line_height=2.0,
        letter_spacing_scale=0.0,
        updated_at=200.0,
    )
    store.save_book_layout(
        "bob",
        "book-a",
        font_scale=0.9,
        line_height=1.4,
        letter_spacing_scale=1.2,
        updated_at=250.0,
    )

    reopened = ProgressStore(path)
    assert reopened.book_layout("alice", "book-a") == updated
    assert reopened.book_layout("bob", "book-a") == BookLayoutPreference(0.9, 1.4, 1.2, 250.0)

    assert reopened.delete_book_layout("alice", "book-a") is True
    assert reopened.delete_book_layout("alice", "book-a") is False
    assert reopened.book_layout("alice", "book-a") is None
    assert reopened.book_layout("bob", "book-a") is not None

    # 历史数据库若被手工改写为非法非正值，读取应安全忽略而非崩溃。
    with sqlite3.connect(path) as conn:
        conn.execute(
            "UPDATE book_layout_preferences SET font_scale=-1.0 WHERE account_id=? AND book_id=?",
            ("bob", "book-a"),
        )
        conn.commit()
    assert reopened.book_layout("bob", "book-a") is None
