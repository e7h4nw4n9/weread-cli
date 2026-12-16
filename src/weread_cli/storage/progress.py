"""按账号隔离、按正文版本保留的 SQLite 阅读记录。"""

import json
import math
import sqlite3
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from uuid import uuid4

from weread_cli.core.models import ChapterDocument
from weread_cli.core.positions import ContentAnchor
from weread_cli.storage import reading_time
from weread_cli.storage.reading_time import TimeInterval
from weread_cli.storage.sync_records import get_record, put_record
from weread_cli.sync.models import PendingPosition, PositionFingerprint, ReadingProgress


@dataclass(frozen=True)
class LastOpenedBook:
    """按账号记录的本机最近打开书籍标识与时间戳。"""

    book_id: str
    opened_at: float


@dataclass(frozen=True)
class BookLayoutPreference:
    """按账号与书籍保存的单书排版覆写快照。"""

    font_scale: float
    line_height: float
    letter_spacing_scale: float
    updated_at: float = 0.0


class ProgressStore:
    """每次位置变化立即提交，读取和重排不修改阅读时间。"""

    def __init__(self, path: Path) -> None:
        """path 指向本地数据库，各操作结束即提交并关闭连接。"""
        self.path = path
        self.unsaved_time: dict[str, tuple[str, TimeInterval]] = {}
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as database:
            reading_time.initialize(database)
            # 构造存储代表启动恢复；曾进入发送边界的时长绝不能按未发送重放。
            database.execute("UPDATE reading_time SET status='unknown' WHERE status='intent'")
            database.execute("""
                CREATE TABLE IF NOT EXISTS reading_progress (
                    account_id TEXT NOT NULL, book_id TEXT NOT NULL, chapter_uid TEXT NOT NULL,
                    revision TEXT NOT NULL, run_id TEXT NOT NULL, text_offset INTEGER NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (account_id, book_id, chapter_uid, revision)
                )
            """)

            database.execute("""
                CREATE TABLE IF NOT EXISTS position_sync (
                    account_id TEXT NOT NULL, book_id TEXT NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL,
                    PRIMARY KEY (account_id, book_id, kind)
                )
            """)
            database.execute("""
                CREATE TABLE IF NOT EXISTS last_opened_book (
                    account_id TEXT NOT NULL PRIMARY KEY,
                    book_id TEXT NOT NULL,
                    opened_at REAL NOT NULL
                )
            """)
            database.execute("""
                CREATE TABLE IF NOT EXISTS book_layout_preferences (
                    account_id TEXT NOT NULL,
                    book_id TEXT NOT NULL,
                    font_scale REAL NOT NULL,
                    line_height REAL NOT NULL,
                    letter_spacing_scale REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (account_id, book_id)
                )
            """)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """提供短生命周期连接；锁冲突立即返回，避免 UI 线程等待默认五秒。"""
        database = sqlite3.connect(self.path, timeout=0)
        try:
            with database:
                yield database
        finally:
            database.close()

    def save(
        self,
        document: ChapterDocument,
        anchor: ContentAnchor,
        *,
        updated_at: float | None = None,
        sync_offset: int | None = None,
    ) -> ReadingProgress:
        """保存 document 的 anchor；updated_at 默认取实际变化时间；sync_offset 非空时在同一事务合并待同步事件。"""
        position = ReadingProgress(
            document.book.account_id,
            document.book.book_id,
            document.chapter.uid,
            anchor,
            time.time() if updated_at is None else updated_at,
        )
        with self._connect() as database:
            self._save_position(database, position)
            if sync_offset is not None:
                event = PendingPosition(uuid4().hex, position, sync_offset)
                put_record(
                    database, position.account_id, position.book_id, "pending", event.encode()
                )
        return position

    @staticmethod
    def _save_position(database: sqlite3.Connection, position: ReadingProgress) -> None:
        """在 database 当前事务中保存 position，不独立提交。"""
        anchor = position.anchor
        database.execute(
            """
                INSERT INTO reading_progress VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (account_id, book_id, chapter_uid, revision) DO UPDATE SET
                    run_id=excluded.run_id, text_offset=excluded.text_offset, updated_at=excluded.updated_at
            """,
            (
                position.account_id,
                position.book_id,
                position.chapter_uid,
                anchor.revision,
                anchor.run_id,
                anchor.text_offset,
                position.updated_at,
            ),
        )

    def load(
        self,
        account_id: str,
        book_id: str,
        chapter_uid: str | None = None,
        revision: str | None = None,
    ) -> ReadingProgress | None:
        """读取 account_id/book_id 的最近位置，chapter_uid/revision 可限定章节或历史版本。"""
        query = "SELECT account_id, book_id, chapter_uid, revision, run_id, text_offset, updated_at FROM reading_progress"
        query += " WHERE account_id=? AND book_id=?"
        parameters = [account_id, book_id]
        for column, value in (("chapter_uid", chapter_uid), ("revision", revision)):
            if value is not None:
                query += f" AND {column}=?"
                parameters.append(value)
        with self._connect() as database:
            row = database.execute(
                query + " ORDER BY updated_at DESC, rowid DESC LIMIT 1", parameters
            ).fetchone()
        if row is None:
            return None
        return ReadingProgress(
            str(row[0]),
            str(row[1]),
            str(row[2]),
            ContentAnchor(str(row[4]), int(row[5]), str(row[3])),
            float(row[6]),
        )

    def reading_times(self, account_id: str) -> dict[str, float]:
        """批量读取 account_id 各书最近的实际阅读时间，不更新记录。"""
        with self._connect() as database:
            rows = database.execute(
                "SELECT book_id, MAX(updated_at) FROM reading_progress WHERE account_id=? GROUP BY book_id",
                (account_id,),
            ).fetchall()
        return {str(book_id): float(timestamp) for book_id, timestamp in rows}

    def record_last_opened(
        self,
        account_id: str,
        book_id: str,
        *,
        opened_at: float | None = None,
    ) -> LastOpenedBook:
        """覆盖保存 account_id 的本机最近打开书籍与时间戳，不修改本地阅读记录或待同步位置。"""
        timestamp = time.time() if opened_at is None else opened_at
        with self._connect() as database:
            database.execute(
                """
                INSERT INTO last_opened_book (account_id, book_id, opened_at)
                VALUES (?, ?, ?)
                ON CONFLICT (account_id) DO UPDATE SET
                    book_id=excluded.book_id,
                    opened_at=excluded.opened_at
                """,
                (account_id, book_id, timestamp),
            )
        return LastOpenedBook(book_id, timestamp)

    def last_opened_book(self, account_id: str) -> LastOpenedBook | None:
        """查询 account_id 的本机最近打开记录，无记录时返回 None。"""
        with self._connect() as database:
            row = database.execute(
                "SELECT book_id, opened_at FROM last_opened_book WHERE account_id=?",
                (account_id,),
            ).fetchone()
        if row is None:
            return None
        return LastOpenedBook(str(row[0]), float(row[1]))

    def book_layout(self, account_id: str, book_id: str) -> BookLayoutPreference | None:
        """查询 account_id 下 book_id 的单书排版覆写，无记录或数据非法时返回 None。"""
        with self._connect() as database:
            row = database.execute(
                """
                SELECT font_scale, line_height, letter_spacing_scale, updated_at
                FROM book_layout_preferences
                WHERE account_id=? AND book_id=?
                """,
                (account_id, book_id),
            ).fetchone()
        if row is None:
            return None
        try:
            font_scale = float(row[0])
            line_height = float(row[1])
            letter_spacing_scale = float(row[2])
            updated_at = float(row[3])
        except (TypeError, ValueError):
            return None
        if (
            not math.isfinite(font_scale)
            or not math.isfinite(line_height)
            or not math.isfinite(letter_spacing_scale)
            or font_scale <= 0
            or line_height <= 0
            or letter_spacing_scale < 0
        ):
            return None
        return BookLayoutPreference(font_scale, line_height, letter_spacing_scale, updated_at)

    def save_book_layout(
        self,
        account_id: str,
        book_id: str,
        *,
        font_scale: float,
        line_height: float,
        letter_spacing_scale: float,
        updated_at: float | None = None,
    ) -> BookLayoutPreference:
        """覆写保存 account_id 下 book_id 的单书排版快照，不影响阅读记录与待同步位置。"""
        timestamp = time.time() if updated_at is None else updated_at
        preference = BookLayoutPreference(
            float(font_scale),
            float(line_height),
            float(letter_spacing_scale),
            timestamp,
        )
        with self._connect() as database:
            database.execute(
                """
                INSERT INTO book_layout_preferences (
                    account_id, book_id, font_scale, line_height, letter_spacing_scale, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT (account_id, book_id) DO UPDATE SET
                    font_scale=excluded.font_scale,
                    line_height=excluded.line_height,
                    letter_spacing_scale=excluded.letter_spacing_scale,
                    updated_at=excluded.updated_at
                """,
                (
                    account_id,
                    book_id,
                    preference.font_scale,
                    preference.line_height,
                    preference.letter_spacing_scale,
                    preference.updated_at,
                ),
            )
        return preference

    def delete_book_layout(self, account_id: str, book_id: str) -> bool:
        """删除 account_id 下 book_id 的单书排版覆写，返回是否实际删除了记录。"""
        with self._connect() as database:
            cursor = database.execute(
                "DELETE FROM book_layout_preferences WHERE account_id=? AND book_id=?",
                (account_id, book_id),
            )
        return cursor.rowcount > 0

    def pending_position(
        self, account: str, book: str, *, attempt: bool = False
    ) -> PendingPosition | None:
        """读取 account/book 最新待发送事件；attempt 指定曾经可能发出的未核实事件。"""
        with self._connect() as database:
            value = get_record(database, account, book, "attempt" if attempt else "pending")
        return PendingPosition.decode(value) if value else None

    def start_attempt(
        self, event: PendingPosition, *, previous_pending: PendingPosition | None = None
    ) -> None:
        """发送 event 前持久化意图，中断或异常后必须先读回而非重复发送；若 previous_pending 仍为当前待同步项则原子更新为 event。"""
        account, book = event.position.account_id, event.position.book_id
        encoded = event.encode()
        with self._connect() as database:
            if (
                previous_pending is not None
                and previous_pending != event
                and get_record(database, account, book, "pending") == previous_pending.encode()
            ):
                put_record(database, account, book, "pending", encoded)
            put_record(database, account, book, "attempt", encoded)

    def finish_attempt(self, event: PendingPosition, receipt: str | None = None) -> None:
        """完成 event 核验；receipt 保存实际云端指纹并清理陈旧阻塞记录，晚回执不能删去新阅读事件。"""
        account, book = event.position.account_id, event.position.book_id
        with self._connect() as database:
            if receipt is not None:
                put_record(database, account, book, "receipt", receipt)
                database.execute(
                    "DELETE FROM position_sync WHERE account_id=? AND book_id=? AND kind='pending' AND payload=?",
                    (account, book, event.encode()),
                )
                database.execute(
                    "DELETE FROM position_sync WHERE account_id=? AND book_id=? AND kind='blocked'",
                    (account, book),
                )
            database.execute(
                "DELETE FROM position_sync WHERE account_id=? AND book_id=? AND kind='attempt' AND payload=?",
                (account, book, event.encode()),
            )

    def sync_receipt(self, account: str, book: str) -> str | None:
        """读取 account/book 上次已核实的云端指纹。"""
        with self._connect() as database:
            return get_record(database, account, book, "receipt")

    def adopt_cloud(
        self,
        event: PendingPosition,
        document: ChapterDocument,
        anchor: ContentAnchor,
        updated_at: float,
        *,
        allow_no_pending: bool = False,
        receipt: str | None = None,
    ) -> bool:
        """仅当 event 仍是当前事件时原子采用云端 document/anchor/updated_at，不覆盖新阅读；receipt 非空时一并落盘。"""
        account, book = event.position.account_id, event.position.book_id
        with self._connect() as database:
            pending = get_record(database, account, book, "pending")
            if pending != event.encode():
                if pending is not None or not allow_no_pending:
                    return False
                row = database.execute(
                    "SELECT chapter_uid, revision, run_id, text_offset, updated_at FROM reading_progress WHERE account_id=? AND book_id=? ORDER BY updated_at DESC, rowid DESC LIMIT 1",
                    (account, book),
                ).fetchone()
                position = event.position
                if row is None:
                    if get_record(database, account, book, "attempt") != event.encode():
                        return False
                elif row != (
                    position.chapter_uid,
                    position.anchor.revision,
                    position.anchor.run_id,
                    position.anchor.text_offset,
                    position.updated_at,
                ):
                    return False
            position = ReadingProgress(account, book, document.chapter.uid, anchor, updated_at)
            self._save_position(database, position)
            if receipt is not None:
                put_record(database, account, book, "receipt", receipt)
            database.execute(
                "DELETE FROM position_sync WHERE account_id=? AND book_id=? AND kind IN ('pending', 'attempt', 'blocked')",
                (account, book),
            )
        return True

    def block_sync(self, event: PendingPosition) -> None:
        """按位置指纹持久化被服务明确拒绝的 event，忽略随机事件标识与时间戳。"""
        fingerprint = PositionFingerprint.from_event(event)
        with self._connect() as database:
            put_record(
                database,
                fingerprint.account_id,
                fingerprint.book_id,
                "blocked",
                fingerprint.encode(),
            )

    def sync_blocked(self, event: PendingPosition) -> bool:
        """按位置指纹判断 event 是否命中上次明确拒绝阻塞，兼容既有旧格式阻塞记录。"""
        with self._connect() as database:
            raw = get_record(database, event.position.account_id, event.position.book_id, "blocked")
        if raw is None:
            return False
        return PositionFingerprint.decode(raw) == PositionFingerprint.from_event(event)

    def pending_books(self, account: str) -> list[str]:
        """枚举 account 持久队列中的书籍，不依赖当前书架是否仍包含它。"""
        with self._connect() as database:
            rows = database.execute(
                "SELECT DISTINCT book_id FROM position_sync WHERE account_id=? AND kind IN ('pending', 'attempt')",
                (account,),
            ).fetchall()
        return [str(row[0]) for row in rows]

    def time_checkpoint(self, session_id: str, interval: TimeInterval) -> None:
        """保存 session_id 本次 interval 的绝对秒数及位置；重复调用不会累计两次。"""
        self.time_checkpoints(session_id, (interval,))

    def time_checkpoints(self, session_id: str, intervals: Sequence[TimeInterval]) -> None:
        """批量登记 session_id 下的多个 intervals 快照后统一落盘；任一锁冲突均保留全部快照供重试。"""
        for interval in intervals:
            self.unsaved_time[interval.interval_id] = (session_id, interval)
        self.flush_time_checkpoints()

    def flush_time_checkpoints(self) -> None:
        """重试本进程暂存的原会话快照；失败区间仅本地保留，不改绑新章节。"""
        for interval_id, (session_id, interval) in list(self.unsaved_time.items()):
            try:
                with self._connect() as database:
                    reading_time.checkpoint(database, session_id, interval)
            except sqlite3.Error:
                # 后续 Reader 复用同一存储；离书不丢快照，退出进程仍无法保证保存。
                self.unsaved_time = {
                    key: (session, replace(item, status="local"))
                    for key, (session, item) in self.unsaved_time.items()
                }
                raise
            del self.unsaved_time[interval_id]

    def time_intervals(self, account: str, book: str) -> list[TimeInterval]:
        """读取 account/book 的全部本地时长区间。"""
        with self._connect() as database:
            return reading_time.intervals(database, account, book)

    def recover_reading_time(self, account: str, book: str, session_id: str) -> None:
        """将 account/book 旧会话的未发送区间改为本地保留，绝不累计停机时间。"""
        with self._connect() as database:
            database.execute(
                "UPDATE reading_time SET status='unknown' WHERE account_id=? AND book_id=? AND status='intent'",
                (account, book),
            )
            database.execute(
                "UPDATE reading_time SET status='local' WHERE account_id=? AND book_id=? AND session_id<>? AND status='current'",
                (account, book, session_id),
            )

    def set_time_status(self, interval_id: str, status: str) -> None:
        """按 interval_id 更新同步状态，未知回执可标记 unknown 而不重复发送。"""
        with self._connect() as database:
            database.execute(
                "UPDATE reading_time SET status=? WHERE interval_id=?", (status, interval_id)
            )

    def delete_current_time_interval(self, interval_id: str) -> bool:
        """仅删除尚未进入写入意图的临时 current 时长区间 interval_id，用于发送前失败的无损滚回。"""
        with self._connect() as database:
            cursor = database.execute(
                "DELETE FROM reading_time WHERE interval_id=? AND status='current'",
                (interval_id,),
            )
        if cursor.rowcount > 0:
            self.unsaved_time.pop(interval_id, None)
            return True
        return False

    def revert_not_sent_time_attempt(self, interval_id: str, event: PendingPosition) -> None:
        """写回明确未发送时原子撤销位置意图 event 与时长意图 interval_id，将区间还原为 current 供滚回或本地保留。"""
        account, book = event.position.account_id, event.position.book_id
        with self._connect() as database:
            database.execute(
                "DELETE FROM position_sync WHERE account_id=? AND book_id=? AND kind='attempt' AND payload=?",
                (account, book, event.encode()),
            )
            database.execute(
                "UPDATE reading_time SET status='current' WHERE interval_id=? AND status='intent'",
                (interval_id,),
            )

    def rebind_time_attempt(
        self,
        interval_id: str,
        previous_event: PendingPosition,
        event: PendingPosition,
        *,
        previous_pending: PendingPosition | None = None,
    ) -> bool:
        """在受控重试前将 intent 状态的 interval_id 从 previous_event 原子改绑到最新位置 event。

        previous_pending 非空且仍为当前待同步项时一并更新 pending，确保位置与时长意图保持一致。
        """
        account, book = event.position.account_id, event.position.book_id
        bound_chapter_uid = event.position.chapter_uid
        bound_anchor = json.dumps(asdict(event.position.anchor))
        encoded = event.encode()
        with self._connect() as database:
            row = database.execute(
                "SELECT status FROM reading_time WHERE interval_id=?",
                (interval_id,),
            ).fetchone()
            if (
                row is None
                or row[0] != "intent"
                or get_record(database, account, book, "attempt") != previous_event.encode()
            ):
                return False
            database.execute(
                "UPDATE reading_time SET chapter_uid=?, anchor=? WHERE interval_id=?",
                (bound_chapter_uid, bound_anchor, interval_id),
            )
            if (
                previous_pending is not None
                and previous_pending != event
                and get_record(database, account, book, "pending") == previous_pending.encode()
            ):
                put_record(database, account, book, "pending", encoded)
            put_record(database, account, book, "attempt", encoded)
        return True

    def start_time_attempt(
        self,
        interval: TimeInterval,
        event: PendingPosition,
        *,
        previous_pending: PendingPosition | None = None,
    ) -> bool:
        """将 interval 的整数秒意图与 event 位置意图原子保存并更新区间位置元数据，小数余量本地保留。

        previous_pending 非空且仍为当前待同步项时同步更新 pending 为 event。
        """
        bound_chapter_uid = event.position.chapter_uid
        bound_anchor = json.dumps(asdict(event.position.anchor))
        with self._connect() as database:
            row = database.execute(
                "SELECT session_id, seconds, status FROM reading_time WHERE interval_id=?",
                (interval.interval_id,),
            ).fetchone()
            if (
                row is None
                or row[2] != "current"
                or row[1] != interval.seconds
                or int(interval.seconds) < 1
            ):
                return False
            seconds = int(interval.seconds)
            remainder = interval.seconds - seconds
            if remainder:
                reading_time.checkpoint(
                    database,
                    row[0],
                    TimeInterval(
                        uuid4().hex,
                        interval.account_id,
                        interval.book_id,
                        bound_chapter_uid,
                        remainder,
                        bound_anchor,
                        "local",
                    ),
                )
            database.execute(
                "UPDATE reading_time SET chapter_uid=?, anchor=?, seconds=?, status='intent' WHERE interval_id=?",
                (bound_chapter_uid, bound_anchor, seconds, interval.interval_id),
            )
            account, book = event.position.account_id, event.position.book_id
            encoded = event.encode()
            if (
                previous_pending is not None
                and previous_pending != event
                and get_record(database, account, book, "pending") == previous_pending.encode()
            ):
                put_record(database, account, book, "pending", encoded)
            put_record(database, account, book, "attempt", encoded)
        return True
