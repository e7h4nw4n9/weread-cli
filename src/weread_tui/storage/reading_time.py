"""与进度共库的独立时长账本；绝对检查点避免重复结算。"""

import sqlite3
from dataclasses import dataclass


@dataclass(frozen=True)
class TimeInterval:
    """区间身份、结算位置和真实秒数；状态供在线同步单独更新。"""

    interval_id: str
    account_id: str
    book_id: str
    chapter_uid: str
    seconds: float
    anchor: str = ""
    status: str = "current"


def initialize(database: sqlite3.Connection) -> None:
    """在 database 当前事务建立账本，不独立提交。"""
    database.execute("""CREATE TABLE IF NOT EXISTS reading_time (
        interval_id TEXT PRIMARY KEY, session_id TEXT NOT NULL, account_id TEXT NOT NULL,
        book_id TEXT NOT NULL, chapter_uid TEXT NOT NULL, seconds REAL NOT NULL,
        anchor TEXT NOT NULL, status TEXT NOT NULL)""")


def checkpoint(database: sqlite3.Connection, session_id: str, interval: TimeInterval) -> None:
    """在 database 当前事务按 interval 的绝对秒数与最新章节位置更新，允许与位置意图原子提交。"""
    database.execute(
        """INSERT INTO reading_time VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(interval_id) DO UPDATE SET chapter_uid=excluded.chapter_uid,
        seconds=excluded.seconds, anchor=excluded.anchor,
        status=CASE WHEN excluded.status='local' THEN 'local' ELSE reading_time.status END
        WHERE reading_time.status IN ('current', 'local')""",
        (
            interval.interval_id,
            session_id,
            interval.account_id,
            interval.book_id,
            interval.chapter_uid,
            interval.seconds,
            interval.anchor,
            interval.status,
        ),
    )


def intervals(database: sqlite3.Connection, account: str, book: str) -> list[TimeInterval]:
    """读取 account/book 账本，严格隔离账号。"""
    rows = database.execute(
        """SELECT interval_id, account_id, book_id, chapter_uid, seconds, anchor, status
        FROM reading_time WHERE account_id=? AND book_id=? ORDER BY rowid""",
        (account, book),
    ).fetchall()
    return [TimeInterval(*row) for row in rows]
