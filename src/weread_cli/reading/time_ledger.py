"""书籍级连续时长账本：隔离在线与离线桶、整数秒冻结与发送前失败无损滚回。"""

from dataclasses import dataclass, field
from uuid import uuid4

from weread_cli.storage.reading_time import TimeInterval


@dataclass
class _TimeBucket:
    """单个时长桶的活跃区间标识、累计秒数与最近章节位置元数据。"""

    interval_id: str = field(default_factory=lambda: uuid4().hex)
    seconds: float = 0.0
    chapter_uid: str = ""
    anchor: str = ""

    def add(self, delta: float, *, chapter_uid: str, anchor: str) -> None:
        """向本桶累加 delta 秒，并更新该桶的 chapter_uid 与 anchor 元数据。"""
        self.seconds += delta
        if chapter_uid:
            self.chapter_uid = chapter_uid
        if anchor or not self.anchor:
            self.anchor = anchor

    def snapshot(self, account_id: str, book_id: str, *, status: str) -> TimeInterval | None:
        """为 account_id/book_id 生成本桶当前 status 的检查点；无累计秒数时返回 None。"""
        if self.seconds <= 0:
            return None
        return TimeInterval(
            self.interval_id,
            account_id,
            book_id,
            self.chapter_uid,
            self.seconds,
            self.anchor,
            status,
        )

    def drain_local(
        self, account_id: str, book_id: str, *, fallback_chapter_uid: str, fallback_anchor: str
    ) -> TimeInterval | None:
        """将本桶全部累计秒数（含小数余量）冻结为 local 并轮换清空；保留本桶原章节与锚点。"""
        if self.seconds <= 0:
            return None
        interval = TimeInterval(
            self.interval_id,
            account_id,
            book_id,
            self.chapter_uid or fallback_chapter_uid,
            self.seconds,
            self.anchor or fallback_anchor,
            "local",
        )
        self.interval_id = uuid4().hex
        self.seconds = 0.0
        return interval


class BookTimeLedger:
    """按账号与书籍连续累计有效阅读秒数，严格隔离在线与离线时长桶。

    在线桶（status='current'）跨章连续累计，每次上报仅冻结整数秒，不足 1 秒的小数余量留在本桶滚入下轮；
    发送前失败可通过 rollback_online 无损滚回。离线桶（status='local'）独立记账，永不混入在线上报。
    """

    def __init__(self, account_id: str, book_id: str) -> None:
        """固定账号 account_id 与书籍 book_id，初始化独立的在线与离线活跃区间。"""
        self.account_id = account_id
        self.book_id = book_id
        self.clock_cursor = 0.0
        self._online = _TimeBucket()
        self._offline = _TimeBucket()

    @property
    def online_interval_id(self) -> str:
        """返回当前活跃在线桶的区间标识。"""
        return self._online.interval_id

    @property
    def online_seconds(self) -> float:
        """返回当前活跃在线桶尚未上报的累计秒数（含小数余量）。"""
        return self._online.seconds

    @property
    def offline_interval_id(self) -> str:
        """返回当前活跃离线桶的区间标识。"""
        return self._offline.interval_id

    @property
    def offline_seconds(self) -> float:
        """返回当前活跃离线桶累计的本地保留秒数。"""
        return self._offline.seconds

    def active_interval_id(self, *, offline: bool) -> str:
        """按 offline 返回当前在线桶或离线桶的活跃区间标识。"""
        return self._offline.interval_id if offline else self._online.interval_id

    def absorb(
        self,
        clock_total: float,
        *,
        offline: bool,
        chapter_uid: str,
        anchor: str,
    ) -> float:
        """将单调时钟总秒数 clock_total 相对上次游标的增量记入对应在线/离线桶，并更新该桶位置元数据。"""
        delta = clock_total - self.clock_cursor
        if delta <= 0:
            return 0.0
        self.clock_cursor = clock_total
        bucket = self._offline if offline else self._online
        bucket.add(delta, chapter_uid=chapter_uid, anchor=anchor)
        return delta

    def pending_checkpoints(self, *, local_only: bool = False) -> list[TimeInterval]:
        """生成当前非空在线与离线桶的检查点快照；local_only 为真时在线桶也标为 local。"""
        result: list[TimeInterval] = []
        online = self._online.snapshot(
            self.account_id, self.book_id, status="local" if local_only else "current"
        )
        if online is not None:
            result.append(online)
        offline = self._offline.snapshot(self.account_id, self.book_id, status="local")
        if offline is not None:
            result.append(offline)
        return result

    def freeze_online(self, *, chapter_uid: str = "", anchor: str = "") -> TimeInterval | None:
        """从在线桶冻结整数秒作为单次上报区间并轮换在线标识，不足 1 秒的小数余量留在本桶滚入下轮。

        chapter_uid 与 anchor 非空时优先作为冻结区间的当前位置元数据，否则沿用在线桶已记录位置。
        """
        whole = int(self._online.seconds)
        if whole < 1:
            return None
        interval = TimeInterval(
            self._online.interval_id,
            self.account_id,
            self.book_id,
            chapter_uid or self._online.chapter_uid,
            float(whole),
            anchor or self._online.anchor,
            "current",
        )
        self._online.interval_id = uuid4().hex
        self._online.seconds -= whole
        return interval

    def rollback_online(self, seconds: float) -> None:
        """发送前失败时将未发送的 seconds 无损滚回当前在线桶，绝不影响离线桶。"""
        if seconds > 0:
            self._online.seconds += seconds

    def freeze_local(self, *, chapter_uid: str = "", anchor: str = "") -> list[TimeInterval]:
        """将在线与离线桶的全部累计秒数（含小数余量）冻结为 local 区间并轮换清空。

        各桶优先保留自身已记录的章节与锚点；仅当桶内位置元数据为空时回退使用 chapter_uid 与 anchor。
        """
        frozen: list[TimeInterval] = []
        for bucket in (self._online, self._offline):
            drained = bucket.drain_local(
                self.account_id,
                self.book_id,
                fallback_chapter_uid=chapter_uid,
                fallback_anchor=anchor,
            )
            if drained is not None:
                frozen.append(drained)
        return frozen
