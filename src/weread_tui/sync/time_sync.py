"""只发送调用者刚轮换的在线区间，不枚举或补传历史账本。"""

import asyncio
from collections.abc import Callable

import httpx

from weread_tui.core.diagnostics import failure, info, warning
from weread_tui.core.positions import PositionError
from weread_tui.sync.position_sync import PositionSync
from weread_tui.weread.chapter_protocol import ContentError
from weread_tui.weread.provider import AuthenticationExpired, ProviderError
from weread_tui.weread.web_reader import WebSessionExpired


async def settle_online(sync: PositionSync, interval_id: str, current: Callable[[], bool]) -> None:
    """借用 sync 的书籍锁；interval_id 必须为本次在线区间，current 核实阅读代次。"""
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
        return
    try:
        async with sync.lock:
            sync.remote = None
            sync.authentication_expired = False
            sync.key_expired = False
            if not current() or interval.seconds < 1:
                return
            sync.notice_level = "warning"
            sync.status = "时长未上传：当前区间已本地保留"
            async with asyncio.timeout(8):
                await sync._sync(manual=False, interval=interval, current=current)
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
        sync.status = "时长上传失败：本地记录保留"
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
        sync.status = "时长上传失败：本地记录保留"
    finally:
        saved = next(
            item
            for item in store.time_intervals(book.account_id, book.book_id)
            if item.interval_id == interval_id
        )
        final_status = saved.status
        if saved.status == "intent":
            store.set_time_status(interval_id, "unknown")
            final_status = "unknown"
        elif saved.status == "current":
            store.set_time_status(interval_id, "local")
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
            warning("sync.reading_time.unknown", book_id=book.book_id, seconds=int(saved.seconds))
            sync.notice_level = "warning"
            sync.status = "时长待确认：未重发；位置读回不代表时长已接收"
