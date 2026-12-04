"""当前书籍的位置同步与在线时长结算；写入意图先落盘，未知结果只读回，不重放旧报文。"""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, replace
from secrets import randbelow
from time import time
from typing import Literal

import httpx

from weread_cli.account.web_session import ResponseAccountMismatch
from weread_cli.core.diagnostics import debug, failure, info, warning
from weread_cli.core.models import Book, ChapterDocument
from weread_cli.core.positions import ContentAnchor, PositionError
from weread_cli.reading.cloud_positions import cloud_anchor
from weread_cli.reading.source_positions import prepare_document
from weread_cli.storage.progress import ProgressStore
from weread_cli.storage.reading_time import TimeInterval
from weread_cli.sync.models import (
    CloudProgress,
    NoticeLevel,
    PendingPosition,
    ReadingProgress,
    SyncOutcome,
    TimeSettlementStatus,
)
from weread_cli.sync.policy import (
    choose_progress,
    cloud_fingerprint,
    matches_position,
    readback_matches_write,
)
from weread_cli.weread.chapter_protocol import ContentError
from weread_cli.weread.provider import AuthenticationExpired, ProviderError, WereadProvider
from weread_cli.weread.web_reader import WebSessionExpired
from weread_cli.weread.write_client import (
    WriteClient,
    WriteResult,
    is_auth_http_status,
)
from weread_cli.weread.write_context import position_context
from weread_cli.weread.write_protocol import (
    WriteContext,
    enter_payload,
    reading_payload,
    utf16_length,
)

_LOCAL_FALLBACK_STATUS = "时长未上传：当前区间已本地保留"
_BLOCKED_LOCAL_STATUS = "时长未上传：当前位置曾被服务拒绝，已转为本地保留，翻页或按 s 重试"
_UPLOAD_FAILED_LOCAL_STATUS = "时长上传失败：本地记录保留"
_ROLLED_BACK_STATUS = "时长暂未上传：已滚回本次累计，稍后重试"
_READBACK_RECHECK_DELAYS: tuple[float, ...] = (0.3, 0.7)
_AdoptOutcome = Literal["none", "in_place", "reloaded"]


@dataclass(frozen=True)
class _ContextDiagnostics:
    """单次写回使用的上下文脱敏观测元数据，仅含布尔值与取整秒数。"""

    cached: bool
    age_seconds: float | None
    pc_eq_ps: bool
    renewed_this_sync: bool


@dataclass
class _SyncState:
    """单次位置同步或在线时长结算内部的局部可变草稿，结束后冻结为 SyncOutcome。"""

    status: str
    notice_level: NoticeLevel = "information"
    remote: CloudProgress | None = None
    authentication_expired: bool = False
    key_expired: bool = False
    time_status: TimeSettlementStatus | None = None
    blocked: bool = False
    context_diagnostics: _ContextDiagnostics | None = None

    def context_log_fields(self) -> dict[str, object]:
        """导出供告警日志使用的严格脱敏上下文状态字段。"""
        diag = self.context_diagnostics
        if diag is None:
            return {
                "context_cached": None,
                "context_age_s": None,
                "pc_eq_ps": None,
                "renewed_this_sync": None,
            }
        return {
            "context_cached": diag.cached,
            "context_age_s": diag.age_seconds,
            "pc_eq_ps": diag.pc_eq_ps,
            "renewed_this_sync": diag.renewed_this_sync,
        }

    def to_outcome(self) -> SyncOutcome:
        """生成不可变同步结果对象，彻底隔离后续翻页或其他调用。"""
        return SyncOutcome(
            status=self.status,
            notice_level=self.notice_level,
            remote=self.remote,
            authentication_expired=self.authentication_expired,
            key_expired=self.key_expired,
            time_status=self.time_status,
        )


def _build_write_payload(
    context: WriteContext,
    send_event: PendingPosition,
    percentage: int,
    interval: TimeInterval | None,
) -> tuple[WriteContext, dict[str, str | int | bool]]:
    """保持 context 初始化时的页面客户端时钟不变，仅推进发送时间为 send_event 与 interval 构造报文。"""
    if interval is None:
        now_sec = int(time())
        payload = enter_payload(context, send_event.offset, percentage, now_sec)
        return context, payload
    now_ms = int(time() * 1000)
    payload = reading_payload(
        context,
        send_event.offset,
        percentage,
        int(interval.seconds),
        now_ms,
        randbelow(1000),
    )
    return context, payload


class PositionSync:
    """按书籍串行收口位置同步与在线时长结算，每次同步均返回不可变 SyncOutcome。"""

    def __init__(self, provider: WereadProvider, store: ProgressStore, book: Book) -> None:
        """provider/store 为真实 HTTP 与持久存储边界，book 固定当前账号和书籍。"""
        self.provider, self.store, self.book = provider, store, book
        self.documents: dict[str, ChapterDocument] = {}
        self.lock = asyncio.Lock()

    def attach(self, document: ChapterDocument) -> None:
        """注册已读取的 document 以核对版本，不产生新的阅读事件。"""
        if (
            document.book.account_id != self.book.account_id
            or document.book.book_id != self.book.book_id
        ):
            raise PositionError("同步正文不属于当前账号或书籍。")
        self.documents[document.chapter.uid] = document

    def record(
        self, document: ChapterDocument, anchor: ContentAnchor, *, updated_at: float | None = None
    ) -> ReadingProgress:
        """实际阅读 document 的 anchor，原子保存本地位置与最新待同步事件。"""
        self.attach(document)
        prepared = prepare_document(document.source, document.format)
        normalized = prepared.normalize_anchor(anchor)
        offset = prepared.source_offset(normalized)
        saved = self.store.save(
            document,
            normalized,
            updated_at=updated_at,
            sync_offset=utf16_length(document.source[:offset]),
        )
        debug(
            "sync.position.recorded",
            book_id=document.book.book_id,
            chapter_uid=document.chapter.uid,
        )
        return saved

    async def sync(self, *, manual: bool = False) -> SyncOutcome:
        """单次有界位置同步并返回不可变结果；不可确定的写入先读回核对，不自动重复业务请求。"""
        async with self.lock:
            account, book = self.book.account_id, self.book.book_id
            initial_status = (
                "本地已保存 · 待同步"
                if self.store.pending_position(account, book) is not None
                else "暂无待同步进度"
            )
            state = _SyncState(status=initial_status)
            await self._run_guarded(state, manual=manual)
            return state.to_outcome()

    def _find_time_interval(
        self, interval_id: str, *, status: str | None = None
    ) -> TimeInterval | None:
        """按 interval_id（及可选 status）查询当前书籍的时长区间记录。"""
        return next(
            (
                item
                for item in self.store.time_intervals(self.book.account_id, self.book.book_id)
                if item.interval_id == interval_id and (status is None or item.status == status)
            ),
            None,
        )

    @staticmethod
    def _mark_web_session_expired(state: _SyncState, *, is_time: bool) -> None:
        """统一标记网页会话失效及对应的错误提示文案。"""
        state.authentication_expired = True
        state.notice_level = "error"
        state.status = (
            "时长上传失败：登录已失效；本地记录保留"
            if is_time
            else "同步失败：登录已失效，请返回首页重新登录；本地记录保留"
        )

    async def settle_time(
        self,
        interval_id: str,
        current: Callable[[], bool],
        *,
        manual: bool = False,
        on_rollback: Callable[[float], None] | None = None,
        allow_rollback: Callable[[], bool] | None = None,
    ) -> SyncOutcome:
        """持锁读取并结算单次在线时长区间 interval_id，返回不可变同步结果。

        current 核实本次同步是否仍有效（未被登出或会话失效终止）；manual 允许越过此前拒绝阻塞标记重试；
        on_rollback 非空且发生发送前失败（尚未进入写入意图或明确未发送）且 allow_rollback（默认同 current）为真时，
        先删除临时 current 记录再回调无损滚回秒数。
        """
        async with self.lock:
            interval = self._find_time_interval(interval_id, status="current")
            if interval is None:
                return SyncOutcome(
                    status="暂无待结算时长",
                    notice_level="information",
                    time_status="skipped",
                )
            state = _SyncState(status=_LOCAL_FALLBACK_STATUS, notice_level="warning")
            try:
                if current() and interval.seconds >= 1:
                    await self._run_guarded(
                        state,
                        manual=manual,
                        interval=interval,
                        current=current,
                    )
            finally:
                self._finalize_time_settlement(
                    state,
                    interval_id,
                    current=current,
                    on_rollback=on_rollback,
                    allow_rollback=allow_rollback,
                )
            return state.to_outcome()

    async def _run_guarded(
        self,
        state: _SyncState,
        *,
        manual: bool,
        interval: TimeInterval | None = None,
        current: Callable[[], bool] = lambda: True,
    ) -> None:
        """在 8 秒有界超时内执行核心同步，并对位置同步与时长结算共用统一异常分类。"""
        is_time = interval is not None
        prefix = "sync.reading_time" if is_time else "sync.position"
        try:
            async with asyncio.timeout(8):
                await self._sync(state, manual=manual, interval=interval, current=current)
        except AuthenticationExpired as error:
            failure(f"{prefix}.authentication", error, book_id=self.book.book_id)
            state.key_expired = True
            state.notice_level = "error"
            state.status = (
                "时长上传失败：官方 API Key 已失效；本地记录保留"
                if is_time
                else "同步失败：官方 API Key 已失效，请返回首页补充；本地记录保留"
            )
        except (WebSessionExpired, ResponseAccountMismatch) as error:
            failure(f"{prefix}.session", error, book_id=self.book.book_id)
            self._mark_web_session_expired(state, is_time=is_time)
        except httpx.HTTPStatusError as error:
            status_code = error.response.status_code
            failure(
                f"{prefix}.http",
                error,
                book_id=self.book.book_id,
                status_code=status_code,
            )
            if is_auth_http_status(status_code):
                self._mark_web_session_expired(state, is_time=is_time)
            else:
                state.notice_level = "warning" if is_time else "error"
                state.status = (
                    _UPLOAD_FAILED_LOCAL_STATUS
                    if is_time
                    else "同步失败：服务暂不可用；本地记录保留"
                )
        except (ContentError, PositionError, ValueError) as error:
            failure(f"{prefix}.content", error, book_id=self.book.book_id)
            state.notice_level = "warning" if is_time else "error"
            state.status = (
                _UPLOAD_FAILED_LOCAL_STATUS if is_time else f"同步失败：{error}；本地记录保留"
            )
        except (TimeoutError, httpx.RequestError, ProviderError) as error:
            attempt = self.store.pending_position(
                self.book.account_id, self.book.book_id, attempt=True
            )
            warning(
                f"{prefix}.deferred",
                book_id=self.book.book_id,
                exception=type(error).__name__,
                has_attempt=attempt is not None,
            )
            if is_time:
                state.notice_level = "warning"
                state.status = _UPLOAD_FAILED_LOCAL_STATUS
            else:
                state.notice_level = "warning" if attempt else "error"
                state.status = (
                    "待确认：稍后读回核实，未重发" if attempt else "同步失败：本地已保存，等待重试"
                )

    def _finalize_time_settlement(
        self,
        state: _SyncState,
        interval_id: str,
        *,
        current: Callable[[], bool],
        on_rollback: Callable[[float], None] | None,
        allow_rollback: Callable[[], bool] | None,
    ) -> None:
        """在持锁 finally 中落定时长区间终态、按需执行发送前无损滚回并收口提示文案。"""
        book = self.book.book_id
        saved = self._find_time_interval(interval_id)
        if saved is None:
            state.time_status = "local"
            return
        final_status: TimeSettlementStatus
        if saved.status == "intent":
            self.store.set_time_status(interval_id, "unknown")
            final_status = "unknown"
        elif saved.status == "current":
            can_rollback = current if allow_rollback is None else allow_rollback
            if (
                on_rollback is not None
                and can_rollback()
                and state.remote is None
                and not state.authentication_expired
                and not state.key_expired
                and not state.blocked
                and self.store.delete_current_time_interval(interval_id)
            ):
                on_rollback(saved.seconds)
                final_status = "rolled_back"
                info(
                    "sync.reading_time.rolled_back",
                    book_id=book,
                    seconds=int(saved.seconds),
                )
                if state.status in (_LOCAL_FALLBACK_STATUS, _UPLOAD_FAILED_LOCAL_STATUS):
                    state.status = _ROLLED_BACK_STATUS
            else:
                self.store.set_time_status(interval_id, "local")
                final_status = "local"
        elif saved.status == "accepted":
            final_status = "accepted"
        elif saved.status == "unknown":
            final_status = "unknown"
        else:
            final_status = "local"
        state.time_status = final_status
        if final_status == "accepted":
            info(
                "sync.reading_time.completed",
                book_id=book,
                status=final_status,
                seconds=int(saved.seconds),
            )
            if state.notice_level != "information":
                state.status = "时长报告已接收；阅读位置暂未核实，请稍后重试位置同步"
        elif final_status == "unknown":
            warning(
                "sync.reading_time.unknown",
                book_id=book,
                seconds=int(saved.seconds),
                **state.context_log_fields(),
            )
            if not state.authentication_expired and not state.key_expired:
                state.notice_level = "warning"
                state.status = "时长待确认：未重发；位置读回不代表时长已接收"

    def _log_position_mismatch(
        self,
        stage: str,
        *,
        expected: PendingPosition,
        cloud: CloudProgress | None,
        reason: str,
        write_result: WriteResult | None = None,
        state: _SyncState | None = None,
    ) -> None:
        """记录严格脱敏的位置未核实或旧写入意图放弃告警，仅含结构化诊断字段与坐标对比。"""
        extra = state.context_log_fields() if state is not None else {}
        warning(
            stage,
            book_id=self.book.book_id,
            write_result=write_result.status if write_result is not None else None,
            http_status=write_result.http_status if write_result is not None else None,
            reason=reason,
            response_keys=list(write_result.response_keys) if write_result is not None else [],
            expected_chapter_uid=expected.position.chapter_uid,
            expected_offset=expected.offset,
            cloud_chapter_uid=cloud.chapter_uid if cloud is not None else None,
            cloud_offset=cloud.chapter_offset if cloud is not None else None,
            **extra,
        )

    def _attempt_compare_event(
        self,
        event: PendingPosition | None,
        original: PendingPosition | None,
        attempt: PendingPosition,
    ) -> tuple[PendingPosition, bool]:
        """为既有 attempt 核实阶段确定本地比较基准事件及是否允许无 pending 采用云端。"""
        if event is not None:
            return event, original is None
        local = self.store.load(self.book.account_id, self.book.book_id)
        if local is not None:
            same_position = (local.chapter_uid, local.anchor) == (
                attempt.position.chapter_uid,
                attempt.position.anchor,
            )
            offset = attempt.offset if same_position else self._local_position_offset(local)
            return PendingPosition(attempt.event_id, local, offset), True
        return attempt, True

    async def _adopt_if_cloud_newer(
        self,
        state: _SyncState,
        event: PendingPosition,
        cloud: CloudProgress | None,
        *,
        allow_no_pending: bool,
    ) -> _AdoptOutcome:
        """若 cloud 较 event 更新则核实正文并采用云端进度，区分原地更新（同锚点）与跳转重载。"""
        if (
            cloud is None
            or choose_progress(
                event.position,
                cloud,
                now=time(),
                receipt=self.store.sync_receipt(self.book.account_id, self.book.book_id),
            )
            != "cloud"
        ):
            return "none"
        return await self._adopt_remote(state, event, cloud, allow_no_pending=allow_no_pending)

    async def _reconcile_attempt(
        self,
        state: _SyncState,
        attempt: PendingPosition,
        cloud: CloudProgress | None,
        event: PendingPosition | None,
        original: PendingPosition | None,
        *,
        manual: bool,
        interval: TimeInterval | None,
    ) -> tuple[PendingPosition | None, PendingPosition | None]:
        """核实未确认旧意图 attempt，按结果完成、采用云端或有条件放弃，返回待继续同步的 (original, event)。"""
        account, book = self.book.account_id, self.book.book_id
        is_time = interval is not None
        if matches_position(attempt, cloud):
            assert cloud is not None
            self.store.finish_attempt(attempt, cloud_fingerprint(cloud))
            info(
                "sync.position.completed",
                book_id=book,
                chapter_uid=attempt.position.chapter_uid,
            )
            state.notice_level = "information"
            state.status = "同步成功"
            if interval is not None:
                original, event = self._latest_book_event(interval)
            else:
                event = self.store.pending_position(account, book)
                original = event
            if event is None or self._is_blocked(state, event, manual=manual, is_time=is_time):
                return None, None
            return original, event
        compare_event, allow_no_pending = self._attempt_compare_event(event, original, attempt)
        adopted = await self._adopt_if_cloud_newer(
            state, compare_event, cloud, allow_no_pending=allow_no_pending
        )
        if adopted == "reloaded":
            return None, None
        if adopted == "in_place":
            if interval is None:
                return None, None
            original, event = self._latest_book_event(interval)
            if event is None or self._is_blocked(state, event, manual=manual, is_time=True):
                return None, None
            return original, event
        has_new_position = (
            compare_event.position.chapter_uid,
            compare_event.position.anchor,
        ) != (attempt.position.chapter_uid, attempt.position.anchor)
        supersede_reason: str | None = None
        if has_new_position:
            supersede_reason = "newer_position"
        elif interval is not None:
            supersede_reason = "new_time_interval"
        elif manual:
            supersede_reason = "manual_sync"
        if supersede_reason is None:
            self._log_position_mismatch(
                "sync.position.unconfirmed",
                expected=attempt,
                cloud=cloud,
                reason="attempt_unmatched",
            )
            state.notice_level = "warning"
            state.status = "待确认：上次写入尚未核实，未重发"
            return None, None
        # 严守不伪造同步回执、不删新待同步位置、不重放旧待确认时长：仅清理旧位置写入意图后继续同步。
        self._log_position_mismatch(
            "sync.position.attempt_superseded",
            expected=attempt,
            cloud=cloud,
            reason=supersede_reason,
        )
        self.store.finish_attempt(attempt)
        if event is None:
            if (manual or has_new_position) and self.store.load(account, book) is not None:
                event = compare_event
                original = None
            else:
                if interval is None:
                    state.status = "暂无待同步进度"
                    state.notice_level = "information"
                return None, None
        if self._is_blocked(state, event, manual=manual, is_time=is_time):
            return None, None
        return original, event

    async def _sync(
        self,
        state: _SyncState,
        *,
        manual: bool,
        interval: TimeInterval | None = None,
        current: Callable[[], bool] = lambda: True,
    ) -> None:
        """读取回执、比较真实时间，再使用已验证的位置报文写入一次。"""
        account, book = self.book.account_id, self.book.book_id
        is_time = interval is not None
        attempt = self.store.pending_position(account, book, attempt=True)
        if interval is not None:
            original, event = self._latest_book_event(interval)
        else:
            event = self.store.pending_position(account, book)
            original = event
        if event is None and attempt is None:
            if interval is None:
                state.status = "暂无待同步进度"
                state.notice_level = "information"
            return
        if (
            attempt is None
            and event is not None
            and self._is_blocked(state, event, manual=manual, is_time=is_time)
        ):
            return
        require_timing_token = interval is not None
        prefetched_context: WriteContext | BaseException | None = None
        prefetched_chapter_uid: str | None = None
        prefetch_epoch = self.provider.write_context_epoch
        # 仅在无未核实意图、账号核对仍在保鲜窗口内、上下文缓存未命中且持有网页会话时，
        # 并发拉取云端进度与阅读页上下文；上下文异常延迟到确认需要写回后再消化，避免云端较新时误报错。
        if (
            attempt is None
            and event is not None
            and not self.provider.needs_write_account_check()
            and self.provider.cached_write_context(
                book, event.position.chapter_uid, require_timing_token=require_timing_token
            )
            is None
            and self.provider.has_web_session
        ):
            web_client = self.provider.web_client()
            prefetched_chapter_uid = event.position.chapter_uid
            cloud_result, context_result = await asyncio.gather(
                self.provider.get_cloud_progress(self.book),
                position_context(
                    web_client,
                    book,
                    prefetched_chapter_uid,
                    require_timing_token=require_timing_token,
                ),
                return_exceptions=True,
            )
            if isinstance(cloud_result, BaseException):
                raise cloud_result
            cloud = cloud_result
            prefetched_context = context_result
        else:
            cloud = await self.provider.get_cloud_progress(self.book)
        if attempt is not None:
            original, event = await self._reconcile_attempt(
                state,
                attempt,
                cloud,
                event,
                original,
                manual=manual,
                interval=interval,
            )
            if event is None:
                return
        assert event is not None
        adopted = await self._adopt_if_cloud_newer(
            state, event, cloud, allow_no_pending=interval is not None and original is None
        )
        if adopted == "reloaded":
            return
        if adopted == "in_place":
            if interval is None:
                return
            original, event = self._latest_book_event(interval)
            if event is None or self._is_blocked(state, event, manual=manual, is_time=True):
                return
        send_event = await self._prepare_send_event(event)
        if self._is_blocked(state, send_event, manual=manual, is_time=is_time):
            return
        if cloud is None or cloud.percentage is None:
            raise ValueError("云端缺少可沿用的实际百分比，未猜测写入。")
        await self.provider.ensure_write_account()
        client = self.provider.web_client()
        renewed_this_sync = False
        if self.provider.write_context_epoch != prefetch_epoch:
            prefetched_context = None
        context_cached = False
        if interval is None:
            matched_prefetched = (
                prefetched_context
                if prefetched_chapter_uid == send_event.position.chapter_uid
                else None
            )
            context, renewed_this_sync, context_cached = await self._obtain_write_context(
                client,
                book,
                send_event.position.chapter_uid,
                require_timing_token=False,
                renewed_this_sync=renewed_this_sync,
                prefetched=matched_prefetched,
            )
            # 准备上下文时可能又阅读了新位置；无时长写回让过期事件自然让路。
            if self.store.pending_position(account, book) != original or not current():
                return
            self.store.start_attempt(send_event, previous_pending=original)
        else:
            # 书籍级时长回传：准备期间若用户继续翻页或切章，改绑本书最新有效位置并按需切换新章上下文。
            context_ready: WriteContext | None = None
            while True:
                if not current():
                    return
                latest_original, latest_event = self._latest_book_event(interval)
                if latest_event is None:
                    return
                changed = latest_original != original or latest_event.position != event.position
                if changed:
                    if self._is_blocked(state, latest_event, manual=manual, is_time=True):
                        return
                    loop_adopted = await self._adopt_if_cloud_newer(
                        state, latest_event, cloud, allow_no_pending=latest_original is None
                    )
                    if loop_adopted == "reloaded":
                        return
                    if loop_adopted == "in_place":
                        latest_original, latest_event = self._latest_book_event(interval)
                        if latest_event is None or self._is_blocked(
                            state, latest_event, manual=manual, is_time=True
                        ):
                            return
                    original, event = latest_original, latest_event
                    send_event = await self._prepare_send_event(event)
                    if self._is_blocked(state, send_event, manual=manual, is_time=True):
                        return
                if context_ready is not None and not changed:
                    break
                if (
                    context_ready is None
                    or context_ready.chapter_uid != send_event.position.chapter_uid
                ):
                    matched_prefetched = (
                        prefetched_context
                        if prefetched_chapter_uid == send_event.position.chapter_uid
                        else None
                    )
                    prefetched_context = None
                    (
                        context_ready,
                        renewed_this_sync,
                        context_cached,
                    ) = await self._obtain_write_context(
                        client,
                        book,
                        send_event.position.chapter_uid,
                        require_timing_token=True,
                        renewed_this_sync=renewed_this_sync,
                        prefetched=matched_prefetched,
                    )
            context = context_ready
            if not self.store.start_time_attempt(interval, send_event, previous_pending=original):
                return
        expected_pending = send_event if original is not None else None
        result, send_event = await self._write_with_controlled_retry(
            state,
            client,
            context,
            send_event,
            cloud.percentage,
            interval,
            renewed_this_sync=renewed_this_sync,
            context_cached=context_cached,
            expected_pending=expected_pending,
            current=current,
        )
        if result is None:
            return
        if result.status == "not_sent":
            if interval is not None:
                self.store.revert_not_sent_time_attempt(interval.interval_id, send_event)
            else:
                self.store.finish_attempt(send_event)
            warning(
                "sync.position.rejected",
                book_id=book,
                result=result.status,
                http_status=result.http_status,
                reason=result.reason,
                response_keys=list(result.response_keys),
            )
            state.notice_level = "error"
            state.status = "同步失败：确定未发送，稍后重试"
            return
        if interval is not None:
            self.store.set_time_status(
                interval.interval_id,
                "accepted"
                if result.status == "confirmed"
                else "local"
                if result.status == "rejected"
                else "unknown",
            )
        if result.status == "rejected":
            self.store.finish_attempt(send_event)
            if result.is_auth_rejection:
                raise WebSessionExpired("网页会话已失效。")
            self.store.block_sync(send_event)
            warning(
                "sync.position.rejected",
                book_id=book,
                result=result.status,
                http_status=result.http_status,
                reason=result.reason,
                response_keys=list(result.response_keys),
            )
            state.notice_level = "error"
            state.status = "同步失败：服务拒绝，等待手动重试"
            return
        returned = await self.provider.get_cloud_progress(self.book)
        matched = readback_matches_write(send_event, returned, previous_cloud=cloud)
        if not matched and result.status == "confirmed":
            # 写回已获云端确认但读回滞后时，按有界退避最多只读复核两次，绝不重发写请求。
            for delay in _READBACK_RECHECK_DELAYS:
                await asyncio.sleep(delay)
                returned = await self.provider.get_cloud_progress(self.book)
                matched = readback_matches_write(send_event, returned, previous_cloud=cloud)
                if matched:
                    break
        if matched:
            assert returned is not None
            self.store.finish_attempt(send_event, cloud_fingerprint(returned))
            info(
                "sync.position.completed", book_id=book, chapter_uid=send_event.position.chapter_uid
            )
            state.notice_level = "information"
            state.status = (
                "同步成功"
                if self.store.pending_position(account, book) is None
                else "本地已保存 · 待同步"
            )
        else:
            self._log_position_mismatch(
                "sync.position.unconfirmed",
                expected=send_event,
                cloud=returned,
                reason="readback_mismatch" if result.status == "confirmed" else result.reason,
                write_result=result,
                state=state,
            )
            state.notice_level = "warning"
            state.status = "待确认：云端尚未匹配，未重发"

    def _is_blocked(
        self,
        state: _SyncState,
        event: PendingPosition,
        *,
        manual: bool,
        is_time: bool = False,
    ) -> bool:
        """检查 event 是否命中上次拒绝阻塞标记；manual 为真时允许越过阻塞并重试。"""
        if not manual and self.store.sync_blocked(event):
            state.blocked = True
            warning(
                "sync.reading_time.blocked" if is_time else "sync.position.blocked",
                book_id=self.book.book_id,
            )
            if is_time:
                state.notice_level = "warning"
                state.status = _BLOCKED_LOCAL_STATUS
            else:
                state.notice_level = "error"
                state.status = "同步失败：服务拒绝，等待手动重试；本地记录保留"
            return True
        return False

    def _local_position_offset(self, position: ReadingProgress) -> int:
        """优先用已附着或已缓存的同版本正文计算位置源偏移，避免无待同步位置时恒落为 0。"""
        document = self.documents.get(position.chapter_uid)
        if document is None and not self.provider.using_cache:
            document = self.provider.load_cached_chapter(self.book, position.chapter_uid)
        if document is None:
            return 0
        prepared = prepare_document(document.source, document.format)
        if not prepared.accepts_revision(position.anchor.revision):
            return 0
        try:
            return utf16_length(document.source[: prepared.source_offset(position.anchor)])
        except PositionError:
            return 0

    def _latest_book_event(
        self, interval: TimeInterval
    ) -> tuple[PendingPosition | None, PendingPosition | None]:
        """读取本书最新待同步位置或本地阅读记录，返回 (待同步原事件, 用于上报的位置事件)。"""
        account, book = self.book.account_id, self.book.book_id
        pending = self.store.pending_position(account, book)
        if pending is not None:
            return pending, pending
        position = self.store.load(account, book)
        if position is None:
            return None, None
        return None, PendingPosition(
            interval.interval_id, position, self._local_position_offset(position)
        )

    async def _prepare_send_event(self, event: PendingPosition) -> PendingPosition:
        """解析 event 对应正文并按当前实际原始正文重算 UTF-16 源偏移，避免动态图片地址长度变化导致漂移。"""
        document = await self._resolve_upload_document(event)
        prepared = prepare_document(document.source, document.format)
        send_offset = utf16_length(document.source[: prepared.source_offset(event.position.anchor)])
        return replace(event, offset=send_offset) if send_offset != event.offset else event

    async def _resolve_upload_document(self, event: PendingPosition) -> ChapterDocument:
        """为本机待同步 event 取得版本匹配的正文；在线命中的本人原始缓存免重拉，断网降级文档禁止直接信任。"""
        revision = event.position.anchor.revision
        document = self.documents.get(event.position.chapter_uid)
        if document is not None and not document.from_cache:
            prepared = prepare_document(document.source, document.format)
            if prepared.accepts_revision(revision):
                return document
            if document.verified_online:
                raise PositionError("正文版本未确认，旧位置保留。")
        elif document is None and not self.provider.using_cache:
            cached = self.provider.load_cached_chapter(self.book, event.position.chapter_uid)
            if (
                cached is not None
                and not cached.from_cache
                and prepare_document(cached.source, cached.format).accepts_revision(revision)
            ):
                self.attach(cached)
                return cached
        chapters = await self.provider.get_chapters(self.book)
        chapter = next((item for item in chapters if item.uid == event.position.chapter_uid), None)
        if chapter is None:
            raise PositionError("待同步章节不在当前目录中。")
        online = await self.provider.get_chapter(self.book, chapter)
        prepared = prepare_document(online.source, online.format)
        if (
            online.from_cache
            or not online.verified_online
            or not prepared.accepts_revision(revision)
        ):
            raise PositionError("正文版本未确认，旧位置保留。")
        self.attach(online)
        return online

    async def _fetch_and_store_context(
        self,
        client: httpx.AsyncClient,
        book_id: str,
        chapter_uid: str,
        *,
        require_timing_token: bool,
    ) -> WriteContext:
        """通过 client 拉取并缓存 book_id/chapter_uid 的写回上下文；拉取失败时立即清除旧缓存。"""
        try:
            context = await position_context(
                client, book_id, chapter_uid, require_timing_token=require_timing_token
            )
        except BaseException:
            self.provider.invalidate_write_context(book_id, chapter_uid)
            raise
        self.provider.store_write_context(context)
        return context

    async def _obtain_write_context(
        self,
        client: httpx.AsyncClient,
        book_id: str,
        chapter_uid: str,
        *,
        require_timing_token: bool,
        renewed_this_sync: bool,
        prefetched: WriteContext | BaseException | None,
    ) -> tuple[WriteContext, bool, bool]:
        """获取 book_id/chapter_uid 的写回上下文，返回 (上下文, 本轮是否已续期, 是否命中会话缓存)。

        client 为共享网页连接池；require_timing_token 指定是否必须含计时 token；
        renewed_this_sync 标记本轮同步是否已续期；prefetched 为并发预取结果或异常。
        """
        if isinstance(prefetched, WriteContext):
            self.provider.store_write_context(prefetched)
            return prefetched, renewed_this_sync, False
        renewal_epoch = self.provider.write_renewal_epoch
        if (
            isinstance(prefetched, WebSessionExpired)
            and not renewed_this_sync
            and prefetched.code != -2013
        ):
            await self.provider.renew_write_session(
                expected_epoch=renewal_epoch,
                rejection_code=prefetched.code,
                target_path=prefetched.target or "/web/reader/",
            )
            return (
                await self._fetch_and_store_context(
                    client, book_id, chapter_uid, require_timing_token=require_timing_token
                ),
                True,
                False,
            )
        if isinstance(prefetched, BaseException):
            self.provider.invalidate_write_context(book_id, chapter_uid)
            raise prefetched
        cached = self.provider.cached_write_context(
            book_id, chapter_uid, require_timing_token=require_timing_token
        )
        if cached is not None:
            return cached, renewed_this_sync, True
        try:
            context = await self._fetch_and_store_context(
                client, book_id, chapter_uid, require_timing_token=require_timing_token
            )
        except WebSessionExpired as error:
            if renewed_this_sync or error.code == -2013:
                raise
            await self.provider.renew_write_session(
                expected_epoch=renewal_epoch,
                rejection_code=error.code,
                target_path=error.target or "/web/reader/",
            )
            return (
                await self._fetch_and_store_context(
                    client, book_id, chapter_uid, require_timing_token=require_timing_token
                ),
                True,
                False,
            )
        return context, renewed_this_sync, False

    def _abort_rejected_attempt(
        self, send_event: PendingPosition, interval: TimeInterval | None
    ) -> None:
        """前次写回已明确拒绝且不再重发时，清理 send_event 意图并将 interval 转为本地保留。"""
        self.store.finish_attempt(send_event)
        if interval is not None:
            self.store.set_time_status(interval.interval_id, "local")

    async def _write_with_controlled_retry(
        self,
        state: _SyncState,
        client: httpx.AsyncClient,
        context: WriteContext,
        send_event: PendingPosition,
        percentage: int,
        interval: TimeInterval | None,
        *,
        renewed_this_sync: bool,
        context_cached: bool,
        expected_pending: PendingPosition | None,
        current: Callable[[], bool],
    ) -> tuple[WriteResult | None, PendingPosition]:
        """通过 client 发送写回报文并在明确认证失效或 -2054 时各受控重试一次，返回 (结果, 最终发送事件)。

        state 接收本次实际发送上下文的脱敏观测元数据；context 为初始写回上下文；
        send_event/percentage/interval 决定报文内容；renewed_this_sync 与 context_cached 标记续期与缓存命中；
        expected_pending 与 current 用于重试前核对事件时效。
        """
        account = self.book.account_id
        book_id = self.book.book_id
        chapter_uid = send_event.position.chapter_uid
        auth_retried = renewed_this_sync
        token_retried = False
        while True:
            renewal_epoch = self.provider.write_renewal_epoch
            send_context, payload = _build_write_payload(context, send_event, percentage, interval)
            state.context_diagnostics = _ContextDiagnostics(
                cached=context_cached,
                age_seconds=self.provider.write_context_age(book_id, chapter_uid),
                pc_eq_ps=send_context.pclts == send_context.psvts,
                renewed_this_sync=auth_retried,
            )
            try:
                result = await WriteClient(client, send_context).write_position(payload)
            except BaseException:
                self.provider.invalidate_write_context(book_id, chapter_uid)
                if interval is not None:
                    self.store.set_time_status(interval.interval_id, "unknown")
                raise
            if result.status == "confirmed":
                return result, send_event
            self.provider.invalidate_write_context(book_id, chapter_uid)
            if result.status != "rejected":
                return result, send_event
            rejection_code = result.data.get("errCode", result.data.get("errcode"))
            retry_auth = result.is_auth_rejection and not auth_retried and rejection_code != -2013
            retry_token = interval is not None and result.is_token_expired and not token_retried
            if not retry_auth and not retry_token:
                return result, send_event
            try:
                if retry_auth:
                    auth_retried = True
                    await self.provider.renew_write_session(
                        expected_epoch=renewal_epoch,
                        rejection_code=rejection_code,
                        target_path="/web/book/read",
                    )
                    context = await self._fetch_and_store_context(
                        client,
                        book_id,
                        chapter_uid,
                        require_timing_token=interval is not None,
                    )
                    context_cached = False
                else:
                    token_retried = True
                    try:
                        context = await self._fetch_and_store_context(
                            client,
                            book_id,
                            chapter_uid,
                            require_timing_token=True,
                        )
                        context_cached = False
                    except WebSessionExpired as error:
                        if auth_retried or error.code == -2013:
                            raise
                        auth_retried = True
                        await self.provider.renew_write_session(
                            expected_epoch=renewal_epoch,
                            rejection_code=error.code,
                            target_path=error.target or "/web/getConfig",
                        )
                        context = await self._fetch_and_store_context(
                            client,
                            book_id,
                            chapter_uid,
                            require_timing_token=True,
                        )
                        context_cached = False
                if not current():
                    self._abort_rejected_attempt(send_event, interval)
                    return None, send_event
                if interval is None:
                    # 续期或刷新上下文期间已翻页/切章；无时长写回直接让路，避免覆盖新位置。
                    if self.store.pending_position(account, book_id) != expected_pending:
                        self._abort_rejected_attempt(send_event, interval)
                        return None, send_event
                else:
                    # 时长写回在重试刷新期间若继续翻页/切章，改绑本书最新有效位置与新章上下文后重试。
                    while True:
                        if not current():
                            self._abort_rejected_attempt(send_event, interval)
                            return None, send_event
                        latest_original, latest_event = self._latest_book_event(interval)
                        if latest_event is None:
                            self._abort_rejected_attempt(send_event, interval)
                            return None, send_event
                        if (
                            latest_original == expected_pending
                            and latest_event.position == send_event.position
                        ):
                            break
                        new_send_event = await self._prepare_send_event(latest_event)
                        if context.chapter_uid != new_send_event.position.chapter_uid:
                            (
                                context,
                                auth_retried,
                                context_cached,
                            ) = await self._obtain_write_context(
                                client,
                                book_id,
                                new_send_event.position.chapter_uid,
                                require_timing_token=True,
                                renewed_this_sync=auth_retried,
                                prefetched=None,
                            )
                        if not current():
                            self._abort_rejected_attempt(send_event, interval)
                            return None, send_event
                        if not self.store.rebind_time_attempt(
                            interval.interval_id,
                            send_event,
                            new_send_event,
                            previous_pending=latest_original,
                        ):
                            self._abort_rejected_attempt(send_event, interval)
                            return None, send_event
                        send_event = new_send_event
                        expected_pending = send_event if latest_original is not None else None
                        chapter_uid = send_event.position.chapter_uid
            except BaseException:
                # 前次写回已明确拒绝且本次尚未重发，异常时清理意图避免误标未知状态。
                self._abort_rejected_attempt(send_event, interval)
                raise

    async def _adopt_remote(
        self,
        state: _SyncState,
        event: PendingPosition,
        cloud: CloudProgress,
        *,
        allow_no_pending: bool = False,
    ) -> _AdoptOutcome:
        """在线核实 cloud 正文后采用；同章同阅读锚点仅原地更新本地与回执而不触发 UI 重载。"""
        document = self.documents.get(cloud.chapter_uid)
        if document is None or not document.verified_online:
            chapters = await self.provider.get_chapters(self.book)
            chapter = next((item for item in chapters if item.uid == cloud.chapter_uid), None)
            if chapter is None:
                raise PositionError("云端章节不在当前目录，保留本地待同步位置。")
            document = await self.provider.get_chapter(self.book, chapter)
        if not document.verified_online or cloud.updated_at is None:
            raise PositionError("不能以缓存正文核实新云端位置。")
        anchor = cloud_anchor(document, cloud)
        same_location = (
            cloud.chapter_uid == event.position.chapter_uid and anchor == event.position.anchor
        )
        if not self.store.adopt_cloud(
            event,
            document,
            anchor,
            cloud.updated_at,
            allow_no_pending=allow_no_pending,
            receipt=cloud_fingerprint(cloud),
        ):
            return "none"
        info(
            "sync.position.adopted",
            book_id=self.book.book_id,
            chapter_uid=cloud.chapter_uid,
            in_place=same_location,
        )
        if same_location:
            state.notice_level = "information"
            state.status = "同步成功"
            return "in_place"
        state.remote = cloud
        state.notice_level = "information"
        state.status = "已采用较新云端位置"
        return "reloaded"
