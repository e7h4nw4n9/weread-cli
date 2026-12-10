"""无界面依赖的阅读会话协调器：收口同步结算、有效阅读时长记账、锁降级与离书队列移交。"""

import asyncio
import json
import sqlite3
from collections.abc import Callable, Coroutine, Sequence
from dataclasses import dataclass
from uuid import uuid4

from weread_cli.account.account import AccountService
from weread_cli.core.diagnostics import failure
from weread_cli.core.models import Book, ChapterDocument
from weread_cli.core.positions import ContentAnchor
from weread_cli.reading.reading_clock import ReadingClock
from weread_cli.reading.reading_resume import ResumePlan
from weread_cli.reading.time_ledger import BookTimeLedger
from weread_cli.storage.progress import ProgressStore
from weread_cli.storage.reading_time import TimeInterval
from weread_cli.sync.exit_queue import BookExitSyncQueue
from weread_cli.sync.models import NoticeLevel, PendingPosition, SyncOutcome
from weread_cli.sync.position_sync import PositionSync
from weread_cli.weread.provider import WereadProvider


@dataclass(frozen=True)
class SyncTaskEvent:
    """前台任务浮层更新事件，对应阅读控制器的同步任务通知。"""

    version: int
    text: str
    finished: bool = False
    level: NoticeLevel = "information"
    cancelled: bool = False


@dataclass(frozen=True)
class SyncNoticeEvent:
    """应用级后台同步通知事件，携带去重键值与凭据失效信号。"""

    account_id: str
    book_id: str
    text: str
    level: NoticeLevel
    manual: bool = False
    auth_expired: bool = False


@dataclass(frozen=True)
class SessionCallbacks:
    """阅读会话协调器向宿主界面发出的轻量显式回调集合。"""

    on_sync_task: Callable[[SyncTaskEvent], None] | None = None
    on_sync_notice: Callable[[SyncNoticeEvent], None] | None = None
    on_storage_error: Callable[[str], None] | None = None
    on_cloud_takeover: Callable[[], None] | None = None
    on_status_changed: Callable[[], None] | None = None
    get_current_anchor: Callable[[], ContentAnchor | None] | None = None
    is_attached: Callable[[], bool] | None = None
    schedule_task: Callable[[Coroutine[object, object, None], str], object] | None = None


class ReadingSessionCoordinator:
    """封装单本书籍阅读期间的同步状态机、有效阅读时长账本与离书收口逻辑。"""

    CHECKPOINT_INTERVAL_SECONDS = 5.0
    AUTO_TIME_SYNC_THRESHOLD_SECONDS = 60
    AUTO_TIME_SYNC_BACKOFF_SECONDS = 60.0

    def __init__(
        self,
        provider: WereadProvider,
        account: AccountService,
        book: Book,
        progress: ProgressStore | None = None,
        *,
        sync: PositionSync | None = None,
        clock: Callable[[], float] | None = None,
        recover_time: bool = True,
        owns_provider: bool = False,
        callbacks: SessionCallbacks | None = None,
    ) -> None:
        """初始化书籍同步协调器与有效阅读时长账本，按 recover_time 决定是否回收历史未收口时长。"""
        self.provider = provider
        self.account = account
        self.book = book
        self.progress = progress
        self._owns_provider = owns_provider
        self._callbacks = callbacks or SessionCallbacks()
        self.sync: PositionSync | None = (
            sync
            if sync is not None
            else (PositionSync(provider, progress, book) if progress is not None else None)
        )
        self.document: ChapterDocument | None = None
        self.closing = False
        self.transitioning = False
        self.syncing = False
        self.sync_aborted = False
        self.sync_task: asyncio.Task[object] | None = None
        self.close_task: asyncio.Task[None] | None = None
        self._background_tasks: set[asyncio.Task[object]] = set()
        self.sync_notice_version = 0
        self.manual_notice_requested = False
        self.manual_followup_requested = False
        self.pending_cloud_resume: ResumePlan | None = None
        self._reading_generation = 0
        self.reading_clock = ReadingClock() if clock is None else ReadingClock(now=clock)
        self.time_session = uuid4().hex
        self.time_ledger = BookTimeLedger(book.account_id, book.book_id)
        self.time_anchor = ""
        self.time_saved_at = self.reading_clock.last
        self.auto_time_sync_retry_at = 0.0
        self._time_summary: tuple[float, float] | None = (0.0, 0.0)

        if progress is not None:
            if recover_time:
                try:
                    progress.recover_reading_time(book.account_id, book.book_id, self.time_session)
                except sqlite3.Error as error:
                    self.time_storage_failed(error)
                else:
                    self.refresh_reading_time_summary()
            else:
                self.refresh_reading_time_summary()

    @property
    def time_interval(self) -> str:
        """返回当前在线或离线桶的活跃时长区间标识。"""
        return self.time_ledger.active_interval_id(offline=self._is_offline_reading())

    @property
    def owns_provider(self) -> bool:
        """返回协调器当前是否仍持有待回收的自有连接池所有权。"""
        return self._owns_provider

    def take_owned_provider(self) -> WereadProvider | None:
        """原子取出尚未移交离书队列的自有连接池所有权，供宿主销毁时统一关闭。"""
        if not self._owns_provider:
            return None
        self._owns_provider = False
        return self.provider

    def _is_offline_reading(self) -> bool:
        """判断当前是否处于断网降级离线阅读状态；离线期间不触发在线时长上报。"""
        if self.document is not None:
            return self.document.from_cache
        return self.provider.using_cache

    def _current_time_anchor(self) -> str:
        """同步并序列化当前阅读锚点，未提供时沿用最近一次缓存锚点。"""
        getter = self._callbacks.get_current_anchor
        anchor = getter() if getter is not None else None
        if anchor is not None:
            self.time_anchor = json.dumps(
                {
                    "revision": anchor.revision,
                    "run_id": anchor.run_id,
                    "text_offset": anchor.text_offset,
                }
            )
        return self.time_anchor

    def _absorb_reading_time(self) -> None:
        """结算单调时钟增量并按当前正文是否离线降级分别记入在线桶或离线桶。"""
        total = self.reading_clock.advance()
        if self.document is None:
            return
        self.time_ledger.absorb(
            total,
            offline=self.document.from_cache,
            chapter_uid=self.document.chapter.uid,
            anchor=self._current_time_anchor(),
        )

    def _notify_status_changed(self) -> None:
        """触发宿主的调试栏与状态展示刷新回调。"""
        if self._callbacks.on_status_changed is not None:
            self._callbacks.on_status_changed()

    def _update_time_summary_from_records(self, records: Sequence[TimeInterval]) -> None:
        """从已读取的本书时长记录 records 汇总并缓存本地保留与待确认秒数。"""
        local = sum(item.seconds for item in records if item.status == "local")
        unknown = sum(item.seconds for item in records if item.status == "unknown")
        self._time_summary = (local, unknown)

    def set_document(self, document: ChapterDocument | None) -> None:
        """结算旧正文累计时长并切换当前活跃正文 document，同时推进阅读代次。"""
        self._absorb_reading_time()
        self.document = document
        if document is None:
            self.pending_cloud_resume = None
        self._reading_generation += 1

    def begin_load(self) -> None:
        """开始新一轮章节加载或强刷时暂停计时、清空挂起云端恢复目标并推进代次。"""
        self.reading_clock.pause("加载")
        self.pending_cloud_resume = None
        self._reading_generation += 1

    def begin_chapter_change(self) -> None:
        """切章前暂停计时、落盘当前检查点但不切分在线桶，清空旧正文与挂起云端恢复目标。"""
        self.reading_clock.pause("加载")
        self.flush_reading_time()
        self.pending_cloud_resume = None
        self.document = None
        self._reading_generation += 1

    def reading_changed(self) -> None:
        """真实阅读已落盘；清除挂起的云端恢复目标。"""
        self.pending_cloud_resume = None

    def consume_cloud_resume(self) -> ResumePlan | None:
        """消费并返回挂起的云端恢复目标，消费后清空暂存。"""
        plan = self.pending_cloud_resume
        self.pending_cloud_resume = None
        return plan

    def refresh_reading_time_summary(self) -> bool:
        """从本地存储刷新本书本地保留与待确认时长内存缓存，遇锁冲突标记暂不可读。"""
        if self.progress is None:
            self._time_summary = (0.0, 0.0)
            self._notify_status_changed()
            return True
        try:
            records = self.progress.time_intervals(self.book.account_id, self.book.book_id)
        except sqlite3.Error as error:
            failure("reading_time.status", error)
            self._time_summary = None
            self._notify_status_changed()
            return False
        self._update_time_summary_from_records(records)
        self._notify_status_changed()
        return True

    def time_storage_failed(self, error: sqlite3.Error) -> None:
        """记录 error 的安全诊断并明确通知宿主存储失败，不声称时长已经保存。"""
        self._time_summary = None
        self._notify_status_changed()
        failure("reading_time.storage", error)
        if self._callbacks.on_storage_error is not None:
            self._callbacks.on_storage_error(
                "本地阅读记录保存或读取失败；未保存时长仅暂存本进程，退出前请重试。"
            )

    def flush_reading_time(self, *, local_only: bool = False) -> bool:
        """保存当前在线与离线活跃桶及失败快照；local_only 冻结为 local，返回是否全部落盘。"""
        self._absorb_reading_time()
        if self.progress is None:
            return True
        checkpoints = self.time_ledger.pending_checkpoints(local_only=local_only)
        had_pending = bool(checkpoints) or bool(self.progress.unsaved_time)
        try:
            self.progress.time_checkpoints(self.time_session, checkpoints)
        except sqlite3.Error as error:
            self.time_storage_failed(error)
            return False
        self.time_saved_at = self.reading_clock.last
        if had_pending or self._time_summary is None:
            self.refresh_reading_time_summary()
        return True

    def _close_time_interval_checked(self, *, local_only: bool) -> tuple[bool, str | None]:
        """冻结并持久化区间，返回 (存储是否成功, 冻结出的区间标识)；区分存储锁失败与不足 1 秒。"""
        self._absorb_reading_time()
        if self.progress is None:
            return True, None
        chapter_uid = self.document.chapter.uid if self.document is not None else ""
        anchor = self._current_time_anchor()
        try:
            if local_only:
                frozen = self.time_ledger.freeze_local(chapter_uid=chapter_uid, anchor=anchor)
                self.time_anchor = ""
                self.progress.time_checkpoints(self.time_session, frozen)
                self.time_saved_at = self.reading_clock.last
                self.refresh_reading_time_summary()
                return True, frozen[0].interval_id if frozen else None
            # 在线冻结前先收集离线桶一并批量登记，避免锁冲突丢失离线快照，同时确保离线时长绝不混入在线上报。
            to_save = [
                item for item in self.time_ledger.pending_checkpoints() if item.status == "local"
            ]
            online_interval = (
                None
                if self._is_offline_reading()
                else self.time_ledger.freeze_online(chapter_uid=chapter_uid, anchor=anchor)
            )
            if online_interval is not None:
                to_save.append(online_interval)
            self.progress.time_checkpoints(self.time_session, to_save)
            self.time_saved_at = self.reading_clock.last
            self.refresh_reading_time_summary()
            return True, online_interval.interval_id if online_interval is not None else None
        except sqlite3.Error as error:
            self.time_storage_failed(error)
            return False, None

    def close_time_interval(self, *, local_only: bool = True) -> str | None:
        """冻结并轮换区间；在线模式仅冻结整数秒并保留 <1s 余量，离线降级始终仅记本地。"""
        _, interval_id = self._close_time_interval_checked(local_only=local_only)
        return interval_id

    def tick(self) -> None:
        """每秒刷新调试信息，每五秒持久化真实阅读余量，仅在线纯累计满 60 秒且不在退避期时触发自动上报。"""
        self._absorb_reading_time()
        if self.reading_clock.last - self.time_saved_at >= self.CHECKPOINT_INTERVAL_SECONDS:
            self.flush_reading_time()
        if (
            self.document is not None
            and not self._is_offline_reading()
            and self.time_ledger.online_seconds >= self.AUTO_TIME_SYNC_THRESHOLD_SECONDS
            and self.reading_clock.last >= self.auto_time_sync_retry_at
            and self.sync is not None
            and not self.syncing
            and not self.closing
            and not self.transitioning
        ):
            self._schedule_task(self.settle_current_time(), "time-sync")
        self._notify_status_changed()

    def _schedule_task(self, coro: Coroutine[object, object, None], group: str) -> None:
        """按宿主调度器或默认事件循环启动后台同步协程 coro，并持有强引用直至结束。"""
        if self._callbacks.schedule_task is not None:
            self._callbacks.schedule_task(coro, group)
            return
        task: asyncio.Task[object] = asyncio.create_task(coro)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    def _is_host_attached(self) -> bool:
        """判断宿主界面当前是否仍处于已挂载交互态。"""
        if self._callbacks.is_attached is not None:
            return self._callbacks.is_attached()
        return not self.closing

    def _is_sync_active(self) -> bool:
        """核实当前同步未被登出或会话失效强行中止；正常离书后在途同步仍允许平稳收口。"""
        return not self.sync_aborted

    def _can_rollback_reading_time(self) -> bool:
        """仅当阅读页仍处于活跃阅读期时允许将发送前失败的在线秒数滚回内存账本。"""
        return not self.sync_aborted and not self.closing and not self.transitioning

    def _emit_sync_task(
        self,
        version: int,
        text: str,
        *,
        finished: bool = False,
        level: NoticeLevel = "information",
        cancelled: bool = False,
    ) -> None:
        """向宿主投递一条同步任务浮层事件。"""
        if self._callbacks.on_sync_task is not None:
            self._callbacks.on_sync_task(
                SyncTaskEvent(version, text, finished=finished, level=level, cancelled=cancelled)
            )

    def _emit_sync_notice(
        self,
        text: str,
        level: NoticeLevel,
        *,
        auth_expired: bool = False,
    ) -> None:
        """向宿主应用投递一条带凭据失效标记 auth_expired 的后台同步通知事件。"""
        if self._callbacks.on_sync_notice is not None:
            self._callbacks.on_sync_notice(
                SyncNoticeEvent(
                    self.book.account_id,
                    self.book.book_id,
                    text,
                    level,
                    manual=False,
                    auth_expired=auth_expired,
                )
            )

    def _post_sync_notice(self, outcome: SyncOutcome) -> None:
        """将单次同步不可变结果 outcome 转为应用级去重通知事件。"""
        self._emit_sync_notice(
            outcome.status,
            outcome.notice_level,
            auth_expired=outcome.authentication_expired or outcome.key_expired,
        )

    def _apply_sync_outcome_state(self, outcome: SyncOutcome) -> None:
        """根据单次同步结果 outcome 刷新时长内存汇总并同步账号失效状态。"""
        self.refresh_reading_time_summary()
        if outcome.authentication_expired:
            self.account.web_status = "已失效"
        if outcome.key_expired:
            self.account.key_status = "已失效"

    def rollback_reading_time(self, seconds: float) -> None:
        """发送前失败时将未发出的在线整数秒无损滚回当前在线桶，设置 60 秒自动重试退避并刷新检查点。"""
        self.time_ledger.rollback_online(seconds)
        self.auto_time_sync_retry_at = (
            self.reading_clock.now() + self.AUTO_TIME_SYNC_BACKOFF_SECONDS
        )
        self.flush_reading_time()

    def _has_uploadable_online_time(self, *, has_position: bool) -> bool:
        """判断当前是否存在可上报的在线整数有效时长（非离线降级、满 1 秒且存在本书位置）。"""
        return (
            not self._is_offline_reading()
            and int(self.time_ledger.online_seconds) >= 1
            and has_position
        )

    def _inspect_sync_readiness(
        self,
    ) -> tuple[PendingPosition | None, PendingPosition | None, bool]:
        """结算阅读时钟并查询本书待同步位置、未核实意图以及是否存在可上报在线整数秒。"""
        self._absorb_reading_time()
        assert self.progress is not None
        account, book = self.book.account_id, self.book.book_id
        pending = self.progress.pending_position(account, book)
        attempt = self.progress.pending_position(account, book, attempt=True)
        has_position = pending is not None or self.progress.load(account, book) is not None
        return pending, attempt, self._has_uploadable_online_time(has_position=has_position)

    def _prepare_manual_followup(
        self, *, started: PendingPosition | None, was_manual: bool
    ) -> tuple[bool, str | None]:
        """前序同步结束后消费排队中的手动跟进请求；started/was_manual 用于判定是否仍有新进度或 ≥1 秒在线时长。"""
        self.manual_followup_requested = False
        if self.progress is None:
            return False, None
        pending, _, has_time = self._inspect_sync_readiness()
        has_new_pending = pending is not None and (
            pending != started or (not was_manual and self.progress.sync_blocked(pending))
        )
        if not has_new_pending and not has_time:
            return False, None
        if has_time:
            saved, next_interval = self._close_time_interval_checked(local_only=False)
            if not saved:
                return False, None
            return True, next_interval
        return True, None

    def retry_sync(self) -> None:
        """响应手动 s 合并回传最新进度与已累计在线整数秒；有同步在途时提示并排队跟进一次。"""
        if self.sync is None or self.progress is None or self.closing or self.transitioning:
            return
        if self.syncing:
            self.manual_notice_requested = True
            self.manual_followup_requested = True
            self._emit_sync_task(self.sync_notice_version, "正在同步…")
            return
        try:
            pending, attempt, has_time = self._inspect_sync_readiness()
        except sqlite3.Error as error:
            self.time_storage_failed(error)
            return
        if pending is None and attempt is None and not has_time:
            self.sync_notice_version += 1
            status_text = (
                "暂无待同步进度，离线阅读时长仅本地保留"
                if self._is_offline_reading() and self.time_ledger.offline_seconds >= 1
                else "暂无待同步进度，有效阅读时长不足 1 秒"
            )
            self._emit_sync_task(
                self.sync_notice_version,
                status_text,
                finished=True,
                level="information",
            )
            return
        self._schedule_task(
            self.synchronize(manual=True, include_online_time=has_time),
            "sync",
        )

    async def synchronize(
        self,
        *,
        manual: bool = False,
        time_interval: str | None = None,
        allow_rollback: bool = False,
        include_online_time: bool = False,
    ) -> None:
        """执行单次位置或在线时长同步；manual 允许显式重试，allow_rollback 控制发送前滚回，include_online_time 在占位后按需冻结在线整数秒。"""
        if self.sync is None or self.syncing or self.sync_aborted or self.closing:
            return
        self.syncing = True
        self.sync_task = asyncio.current_task()
        self.sync_notice_version += 1
        if manual:
            self._emit_sync_task(self.sync_notice_version, "正在同步…")
        current_manual = manual
        current_interval = time_interval
        current_allow_rollback = allow_rollback
        try:
            if current_interval is None and include_online_time:
                saved, frozen_id = self._close_time_interval_checked(local_only=False)
                if not saved:
                    if current_manual or self.manual_notice_requested:
                        self._emit_sync_task(
                            self.sync_notice_version,
                            "本地阅读记录保存或读取失败；同步未完成",
                            finished=True,
                            level="error",
                        )
                    return
                current_interval = frozen_id
                current_allow_rollback = frozen_id is not None
            while True:
                generation = self._reading_generation
                started = (
                    self.progress.pending_position(self.book.account_id, self.book.book_id)
                    if self.progress is not None
                    else None
                )
                if current_interval is None:
                    outcome = await self.sync.sync(manual=current_manual)
                else:
                    outcome = await self.sync.settle_time(
                        current_interval,
                        self._is_sync_active,
                        manual=current_manual,
                        on_rollback=self.rollback_reading_time if current_allow_rollback else None,
                        allow_rollback=self._can_rollback_reading_time
                        if current_allow_rollback
                        else None,
                    )
                    if outcome.time_status == "accepted":
                        self.auto_time_sync_retry_at = 0.0
                self._apply_sync_outcome_state(outcome)
                if self.closing or self.transitioning:
                    self._post_sync_notice(outcome)
                    return
                remote = outcome.remote
                if (
                    self.manual_followup_requested
                    and remote is None
                    and not outcome.authentication_expired
                    and not outcome.key_expired
                ):
                    should_follow, next_interval = self._prepare_manual_followup(
                        started=started, was_manual=current_manual
                    )
                    if should_follow:
                        current_manual = True
                        current_interval = next_interval
                        current_allow_rollback = next_interval is not None
                        continue
                if current_manual or self.manual_notice_requested:
                    self._emit_sync_task(
                        self.sync_notice_version,
                        outcome.status,
                        finished=True,
                        level=outcome.notice_level,
                    )
                    if outcome.notice_level == "information":
                        self._post_sync_notice(outcome)
                else:
                    self._post_sync_notice(outcome)
                self.manual_notice_requested = False
                self.manual_followup_requested = False
                if (
                    remote is not None
                    and not self.closing
                    and self.document is not None
                    and generation == self._reading_generation
                ):
                    self.pending_cloud_resume = ResumePlan(remote, None, "采用较新云端阅读位置。")
                    if self._callbacks.on_cloud_takeover is not None:
                        self._callbacks.on_cloud_takeover()
                return
        except asyncio.CancelledError:
            self.refresh_reading_time_summary()
            raise
        except sqlite3.Error as error:
            self._time_summary = None
            if self._is_host_attached():
                self.time_storage_failed(error)
                if current_manual or self.manual_notice_requested:
                    self._emit_sync_task(
                        self.sync_notice_version,
                        "本地阅读记录保存或读取失败；同步未完成",
                        finished=True,
                        level="error",
                    )
            else:
                failure("reading_time.storage", error)
                self._emit_sync_notice("本地阅读记录保存或读取失败；同步未完成", "error")
        finally:
            self.syncing = False
            self.sync_task = None
            self.manual_notice_requested = False
            self.manual_followup_requested = False

    async def settle_current_time(self) -> None:
        """冻结在线整数秒并单次结算，发送前失败时无损滚回当前在线桶。"""
        if self.sync is None or self.syncing or self.transitioning or self.closing:
            return
        interval_id = self.close_time_interval(local_only=False)
        if interval_id is not None:
            await self.synchronize(time_interval=interval_id, allow_rollback=True)

    def _has_pending_position(self) -> bool:
        """判断本书在持久存储中是否存在待同步位置或未核实写入意图。"""
        if self.progress is None:
            return False
        account_id, book_id = self.book.account_id, self.book.book_id
        return (
            self.progress.pending_position(account_id, book_id) is not None
            or self.progress.pending_position(account_id, book_id, attempt=True) is not None
        )

    def _pending_current_interval(self, interval_id: str | None) -> str | None:
        """核实冻结的 interval_id 在持久账本中仍处于 current 且满 1 秒，否则返回 None。"""
        if interval_id is None or self.progress is None:
            return None
        records = self.progress.time_intervals(self.book.account_id, self.book.book_id)
        interval = next((item for item in records if item.interval_id == interval_id), None)
        if interval is not None and interval.status == "current" and interval.seconds >= 1:
            return interval_id
        return None

    def _finalize_left_interval(
        self, interval_id: str | None, *, notify_error: bool = False
    ) -> None:
        """将未能上传且仍停留在 current 状态的 interval_id 兜底转为 local；notify_error 控制是否通知宿主报错。"""
        if self.progress is None or interval_id is None:
            return
        try:
            records = self.progress.time_intervals(self.book.account_id, self.book.book_id)
            changed = False
            for item in records:
                if item.interval_id == interval_id and item.status == "current":
                    self.progress.set_time_status(interval_id, "local")
                    changed = True
            if changed:
                self.refresh_reading_time_summary()
            else:
                self._update_time_summary_from_records(records)
                self._notify_status_changed()
        except sqlite3.Error as error:
            self._time_summary = None
            if notify_error and self._is_host_attached():
                self.time_storage_failed(error)
            else:
                failure("reading_time.storage", error)

    async def settle_local_only(self) -> None:
        """登出、会话失效或无应用级离书队列时仅做本地冻结并取消旧同步，不再阻塞等待网络结算。"""
        self.reading_clock.pause("加载")
        self.sync_aborted = True
        interval_id: str | None = None
        try:
            _, interval_id = self._close_time_interval_checked(local_only=True)
            # 旧同步必须完成取消清理，避免离书后仍写旧位置；不能取消自身。
            previous = self.sync_task
            if previous is not None and previous is not asyncio.current_task():
                previous.cancel()
                await asyncio.gather(previous, return_exceptions=True)
        except sqlite3.Error as error:
            self.time_storage_failed(error)
        finally:
            self._finalize_left_interval(interval_id, notify_error=True)

    def _enqueue_exit_sync(
        self,
        queue: BookExitSyncQueue,
        *,
        saved: bool,
        interval_id: str | None,
        inflight: asyncio.Task[object] | None,
    ) -> None:
        """将本次离书状态移交应用级同书串行队列 queue，不阻塞当前界面返回。"""
        needs_sync = False
        if saved and self.sync is not None and self.progress is not None:
            if interval_id is not None:
                needs_sync = True
            else:
                try:
                    needs_sync = self._has_pending_position()
                except sqlite3.Error as error:
                    self.time_storage_failed(error)
        if not needs_sync and inflight is None:
            return
        owned_provider = self.take_owned_provider()
        sync = self.sync
        progress = self.progress

        async def run_exit_sync() -> None:
            """在同书在途任务结束后执行本次离书进度与时长合并回传。"""
            if self.sync_aborted or not saved or sync is None or progress is None:
                return
            if self.account.web_status == "已失效" or self.account.key_status == "已失效":
                return
            try:
                active_interval = self._pending_current_interval(interval_id)
                if active_interval is not None:
                    outcome = await sync.settle_time(active_interval, self._is_sync_active)
                else:
                    if not self._has_pending_position():
                        return
                    outcome = await sync.sync()
                self._apply_sync_outcome_state(outcome)
                self._post_sync_notice(outcome)
            except sqlite3.Error as error:
                self._time_summary = None
                failure("reading_time.storage", error)
                self._emit_sync_notice("本地阅读记录保存或读取失败；离书同步未完成", "error")

        async def cleanup_exit_sync() -> None:
            """确保被取消或失败后未上传区间退回 local，并释放移交的自有连接池。"""
            self._finalize_left_interval(interval_id)
            if owned_provider is not None:
                await owned_provider.aclose()

        queue.enqueue(
            self.book.account_id,
            self.book.book_id,
            run_exit_sync,
            wait_for=inflight,
            on_cleanup=cleanup_exit_sync,
        )

    async def close(
        self,
        *,
        local_only: bool = False,
        exit_queue: BookExitSyncQueue | None = None,
    ) -> None:
        """幂等冻结当前阅读会话；local_only 仅本地收口，否则在提供 exit_queue 时零阻塞移交后台串行回传。"""
        if self.closing:
            if local_only:
                self.sync_aborted = True
            return
        if local_only and self.close_task is not None and not self.close_task.done():
            self.close_task.cancel()
            await asyncio.gather(self.close_task, return_exceptions=True)
            self.close_task = None
        if self.close_task is None:
            self.close_task = asyncio.create_task(
                self._finish_close(local_only=local_only, exit_queue=exit_queue)
            )
        await asyncio.shield(self.close_task)

    async def _finish_close(
        self,
        *,
        local_only: bool,
        exit_queue: BookExitSyncQueue | None,
    ) -> None:
        """按 local_only 与 exit_queue 执行离书冻结并推进代次。"""
        self.transitioning = True
        self.pending_cloud_resume = None
        queue = None if local_only else exit_queue
        if queue is not None:
            self.reading_clock.pause("离书")
            saved, interval_id = self._close_time_interval_checked(local_only=False)
            inflight = (
                self.sync_task if self.sync_task is not None and not self.sync_task.done() else None
            )
            self.closing = True
            self.flush_reading_time(local_only=True)
            self._reading_generation += 1
            self._enqueue_exit_sync(queue, saved=saved, interval_id=interval_id, inflight=inflight)
            return
        await self.settle_local_only()
        self.closing = True
        self.flush_reading_time(local_only=True)
        self._reading_generation += 1

    def finalize_unmount(self) -> None:
        """宿主卸载时的兜底收口：暂停计时、刷新本地检查点、清空挂起云端恢复并取消同步任务通知。"""
        self.reading_clock.pause("离书")
        self.flush_reading_time(local_only=True)
        self.closing = True
        self.pending_cloud_resume = None
        self._emit_sync_task(self.sync_notice_version, "", cancelled=True)
        self._reading_generation += 1

    def reading_time_status(self) -> str:
        """直接读取内存缓存汇总，返回本次本书累计、本地保留、待确认秒数及暂停原因。"""
        if self._time_summary is None:
            return f"有效 {int(self.reading_clock.total)}秒 · 本地记录暂不可读 · {self.reading_clock.reason}"
        local, unknown = self._time_summary
        return f"有效 {int(self.reading_clock.total)}秒 · 本地保留 {int(local)}秒 · 待确认 {int(unknown)}秒 · {self.reading_clock.reason}"
