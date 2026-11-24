"""同步日志的数据结构；只持久化位置及回执，不保存凭据或正文。"""

from dataclasses import asdict, dataclass
import json
import sqlite3
from typing import TYPE_CHECKING

from weread_tui.positions import ContentAnchor


@dataclass(frozen=True)
class PendingPosition:
    """event_id 区分实际阅读事件；position 保留实际时间，offset 为原文 UTF-16 坐标。"""

    event_id: str
    position: "ReadingProgress"
    offset: int

    def encode(self) -> str:
        """序列化当前位置，不包含原文或网页上下文。"""
        return json.dumps(asdict(self))

    @classmethod
    def decode(cls, value: str) -> "PendingPosition":
        """从数据库 value 恢复阅读事件。"""
        from weread_tui.progress import ReadingProgress
        data = json.loads(value)
        position = data["position"]
        position["anchor"] = ContentAnchor(**position["anchor"])
        return cls(data["event_id"], ReadingProgress(**position), data["offset"])


# 类型导入避免进度存储与同步日志的运行时循环依赖。
if TYPE_CHECKING:
    from weread_tui.progress import ReadingProgress


def put_record(database: sqlite3.Connection, account: str, book: str, kind: str, payload: str) -> None:
    """在调用方事务 database 中写入 account/book 的 kind 日志与 payload。"""
    database.execute("INSERT INTO position_sync VALUES (?, ?, ?, ?) ON CONFLICT(account_id, book_id, kind) DO UPDATE SET payload=excluded.payload",
                     (account, book, kind, payload))


def get_record(database: sqlite3.Connection, account: str, book: str, kind: str) -> str | None:
    """从 database 读取 account/book 的 kind 日志，不创建默认回执。"""
    row = database.execute("SELECT payload FROM position_sync WHERE account_id=? AND book_id=? AND kind=?",
                           (account, book, kind)).fetchone()
    return str(row[0]) if row else None
