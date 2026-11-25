"""同步日志的数据结构；只持久化位置及回执，不保存凭据或正文。"""

from dataclasses import asdict, dataclass
import json
import sqlite3
from typing import TYPE_CHECKING

from weread_tui.core.positions import ContentAnchor



def put_record(database: sqlite3.Connection, account: str, book: str, kind: str, payload: str) -> None:
    """在调用方事务 database 中写入 account/book 的 kind 日志与 payload。"""
    database.execute("INSERT INTO position_sync VALUES (?, ?, ?, ?) ON CONFLICT(account_id, book_id, kind) DO UPDATE SET payload=excluded.payload",
                     (account, book, kind, payload))


def get_record(database: sqlite3.Connection, account: str, book: str, kind: str) -> str | None:
    """从 database 读取 account/book 的 kind 日志，不创建默认回执。"""
    row = database.execute("SELECT payload FROM position_sync WHERE account_id=? AND book_id=? AND kind=?",
                           (account, book, kind)).fetchone()
    return str(row[0]) if row else None
