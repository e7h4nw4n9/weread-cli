"""只发送调用者刚轮换的在线区间，不枚举或补传历史账本。"""

import asyncio
from collections.abc import Callable
from typing import Literal

import httpx

from weread_tui.core.diagnostics import failure, info, warning
from weread_tui.core.positions import PositionError
from weread_tui.sync.position_sync import PositionSync
from weread_tui.weread.chapter_protocol import ContentError
from weread_tui.weread.provider import AuthenticationExpired, ProviderError
from weread_tui.weread.web_reader import WebSessionExpired

TimeSettlementStatus = Literal["accepted", "unknown", "local", "rolled_back", "skipped"]
_LOCAL_FALLBACK_STATUS = "时长未上传：当前区间已本地保留"
_UPLOAD_FAILED_LOCAL_STATUS = "时长上传失败：本地记录保留"
_ROLLED_BACK_STATUS = "时长暂未上传：已滚回本次累计，稍后重试"


async def settle_online(
    sync: PositionSync,
    interval_id: str,
    current: Callable[[], bool],
    *,
    manual: bool = False,
    on_rollback: Callable[[float], None] | None = None,
    allow_rollback: Callable[[], bool] | None = None,
) -> TimeSettlementStatus:
    """借用 sync 的书籍锁结算单次在线时长区间 interval_id，返回本次结算终态。

    current 核实本次同步是否仍有效（未被登出或会话失效终止）；manual 允许越过此前拒绝阻塞标记重试；
    on_rollback 非空且发生发送前失败（尚未进入写入意图或明确未发送）且 allow_rollback（默认同 current）为真时，
    先删除临时 current 记录再回调无损滚回秒数。
    """
    store, book = sync.store, sync.book
    interval = next(
        (
            item
            for item in store.time_intervals(book.account_id, book.book_id)
            if item.interval_id == interval_id and item.status == "current"
        ),
        None,
    )
    if interval is None:
        return "skipped"
    final_status: TimeSettlementStatus = "local"
    try:
        async with sync.lock:
            sync.remote = None
            sync.authentication_expired = False
            sync.key_expired = False
            if current() and interval.seconds >= 1:
                sync.notice_level = "warning"
                sync.status = _LOCAL_FALLBACK_STATUS
                async with asyncio.timeout(8):
                    await sync._sync(manual=manual, interval=interval, current=current)
    except AuthenticationExpired as error:
        failure("sync.reading_time.authentication", error)
        sync.key_expired = True
        sync.notice_level = "error"
        sync.status = "时长上传失败：官方 API Key 已失效；本地记录保留"
    except WebSessionExpired as error:
        failure("sync.reading_time.session", error)
        sync.authentication_expired = True
        sync.notice_level = "error"
        sync.status = "时长上传失败：登录已失效；本地记录保留"
    except (TimeoutError, httpx.RequestError, ProviderError) as error:
        warning("sync.reading_time.deferred", book_id=book.book_id, exception=type(error).__name__)
        sync.notice_level = "warning"
        sync.status = _UPLOAD_FAILED_LOCAL_STATUS
    except (httpx.HTTPStatusError, ContentError, PositionError, ValueError) as error:
        failure(
            "sync.reading_time",
            error,
            book_id=book.book_id,
            status_code=error.response.status_code
            if isinstance(error, httpx.HTTPStatusError)
            else None,
        )
        sync.notice_level = "warning"
        sync.status = _UPLOAD_FAILED_LOCAL_STATUS
    finally:
        saved = next(
            (
                item
                for item in store.time_intervals(book.account_id, book.book_id)
                if item.interval_id == interval_id
            ),
            None,
        )
        if saved is not None:
            if saved.status == "intent":
                store.set_time_status(interval_id, "unknown")
                final_status = "unknown"
            elif saved.status == "current":
                can_rollback = current if allow_rollback is None else allow_rollback
                if (
                    on_rollback is not None
                    and can_rollback()
                    and sync.remote is None
                    and store.delete_current_time_interval(interval_id)
                ):
                    on_rollback(saved.seconds)
                    final_status = "rolled_back"
                    info(
                        "sync.reading_time.rolled_back",
                        book_id=book.book_id,
                        seconds=int(saved.seconds),
                    )
                    if sync.status in (_LOCAL_FALLBACK_STATUS, _UPLOAD_FAILED_LOCAL_STATUS):
                        sync.status = _ROLLED_BACK_STATUS
                else:
                    store.set_time_status(interval_id, "local")
                    final_status = "local"
            elif saved.status == "accepted":
                final_status = "accepted"
            elif saved.status == "unknown":
                final_status = "unknown"
            else:
                final_status = "local"
            if final_status == "accepted":
                info(
                    "sync.reading_time.completed",
                    book_id=book.book_id,
                    status=final_status,
                    seconds=int(saved.seconds),
                )
                if str(sync.notice_level) != "information":
                    sync.status = "时长报告已接收；阅读位置暂未核实，请稍后重试位置同步"
            if final_status == "unknown":
                warning(
                    "sync.reading_time.unknown", book_id=book.book_id, seconds=int(saved.seconds)
                )
                sync.notice_level = "warning"
                sync.status = "时长待确认：未重发；位置读回不代表时长已接收"
    return final_status
