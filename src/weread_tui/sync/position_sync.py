"""当前书籍的位置同步；写入意图先落盘，未知结果只读回，不重放旧报文。"""

import asyncio
import json
from collections.abc import Callable
from dataclasses import replace
from secrets import randbelow
from time import time
from typing import Literal

import httpx

from weread_tui.core.diagnostics import debug, failure, info, warning
from weread_tui.core.models import Book, ChapterDocument
from weread_tui.core.positions import ContentAnchor, PositionError
from weread_tui.reading.cloud_positions import cloud_anchor
from weread_tui.reading.source_positions import prepare_document
from weread_tui.storage.progress import ProgressStore
from weread_tui.storage.reading_time import TimeInterval
from weread_tui.sync.models import CloudProgress, PendingPosition, ReadingProgress
from weread_tui.sync.policy import choose_progress, cloud_fingerprint, matches_position
from weread_tui.weread.chapter_protocol import ContentError
from weread_tui.weread.client import create_web_client
from weread_tui.weread.provider import AuthenticationExpired, ProviderError, WereadProvider
from weread_tui.weread.web_reader import WebSessionExpired
from weread_tui.weread.write_client import WriteClient, matching_account, renew_session
from weread_tui.weread.write_context import position_context
from weread_tui.weread.write_protocol import enter_payload, reading_payload, utf16_length


class PositionSync:
    """按书籍串行同步，调用者决定停稳计时、生命周期和界面更新。"""

    def __init__(self, provider: WereadProvider, store: ProgressStore, book: Book) -> None:
        """provider/store 为真实 HTTP 与持久存储边界，book 固定当前账号和书籍。"""
        self.provider, self.store, self.book = provider, store, book
        self.documents: dict[str, ChapterDocument] = {}
        self.lock = asyncio.Lock()
        self.notice_level: Literal["information", "warning", "error"] = "information"
        self.status = (
            "待同步" if store.pending_position(book.account_id, book.book_id) else "本地已保存"
        )
        if store.pending_position(book.account_id, book.book_id, attempt=True) is not None:
            self.notice_level = "warning"
            self.status = "待确认：上次写入需要读回核实"
        self.remote: CloudProgress | None = None
        self.authentication_expired = False
        self.key_expired = False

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
        self.notice_level = "information"
        self.status = "本地已保存 · 待同步"
        debug(
            "sync.position.recorded",
            book_id=document.book.book_id,
            chapter_uid=document.chapter.uid,
        )
        return saved

    async def sync(self, *, manual: bool = False) -> None:
        """单次有界同步；不可确定的写入先读回核对，不自动重复业务请求。"""
        async with self.lock:
            try:
                async with asyncio.timeout(8):
                    self.remote = None
                    self.authentication_expired = False
                    self.key_expired = False
                    await self._sync(manual=manual)
            except AuthenticationExpired as error:
                failure("sync.position.authentication", error, book_id=self.book.book_id)
                self.key_expired = True
                self.notice_level = "error"
                self.status = "同步失败：官方 API Key 已失效，请返回首页补充；本地记录保留"
            except WebSessionExpired as error:
                failure("sync.position.session", error, book_id=self.book.book_id)
                self.authentication_expired = True
                self.notice_level = "error"
                self.status = "同步失败：登录已失效，请返回首页重新登录；本地记录保留"
            except httpx.HTTPStatusError as error:
                failure(
                    "sync.position.http",
                    error,
                    book_id=self.book.book_id,
                    status_code=error.response.status_code,
                )
                self.authentication_expired = error.response.status_code in (401, 403)
                self.notice_level = "error"
                self.status = (
                    "同步失败：登录已失效，请返回首页重新登录；本地记录保留"
                    if self.authentication_expired
                    else "同步失败：服务暂不可用；本地记录保留"
                )
            except (ContentError, PositionError, ValueError) as error:
                failure("sync.position.content", error, book_id=self.book.book_id)
                self.notice_level = "error"
                self.status = f"同步失败：{error}；本地记录保留"
            except (TimeoutError, httpx.RequestError, ProviderError) as error:
                attempt = self.store.pending_position(
                    self.book.account_id, self.book.book_id, attempt=True
                )
                warning(
                    "sync.position.deferred",
                    book_id=self.book.book_id,
                    exception=type(error).__name__,
                    has_attempt=attempt is not None,
                )
                self.notice_level = "warning" if attempt else "error"
                self.status = (
                    "待确认：稍后读回核实，未重发" if attempt else "同步失败：本地已保存，等待重试"
                )

    async def _sync(
        self,
        *,
        manual: bool,
        interval: TimeInterval | None = None,
        current: Callable[[], bool] = lambda: True,
    ) -> None:
        """读取回执、比较真实时间，再使用已验证的位置报文写入一次。"""
        account, book = self.book.account_id, self.book.book_id
        event = self.store.pending_position(account, book)
        original = event
        attempt = self.store.pending_position(account, book, attempt=True)
        if event is None and attempt is not None:
            cloud = await self.provider.get_cloud_progress(self.book)
            if matches_position(attempt, cloud):
                assert cloud is not None
                self.store.finish_attempt(attempt, cloud_fingerprint(cloud))
                info(
                    "sync.position.completed",
                    book_id=book,
                    chapter_uid=attempt.position.chapter_uid,
                )
            else:
                warning("sync.position.unconfirmed", book_id=book)
                self.notice_level = "warning"
                self.status = "待确认：上次写入尚未核实，未重发"
                return
        if interval is not None:
            position = self.store.load(account, book)
            document = self.documents.get(interval.chapter_uid)
            if position is None or document is None or position.chapter_uid != interval.chapter_uid:
                return
            prepared = prepare_document(document.source, document.format)
            try:
                anchor = prepared.normalize_anchor(ContentAnchor(**json.loads(interval.anchor)))
                stored_anchor = prepared.normalize_anchor(position.anchor)
            except PositionError:
                return
            if anchor != stored_anchor:
                return
            if event is None:
                offset = prepared.source_offset(anchor)
                event = PendingPosition(
                    interval.interval_id, position, utf16_length(document.source[:offset])
                )
        if event is None:
            self.status = "暂无待同步进度"
            self.notice_level = "information"
            return
        if self.store.sync_blocked(event) and not manual:
            warning("sync.position.blocked", book_id=book)
            self.notice_level = "error"
            self.status = "同步失败：服务拒绝，等待手动重试；本地记录保留"
            return
        cloud = await self.provider.get_cloud_progress(self.book)
        attempt = self.store.pending_position(account, book, attempt=True)
        if attempt is not None:
            if matches_position(attempt, cloud):
                assert cloud is not None
                self.store.finish_attempt(attempt, cloud_fingerprint(cloud))
                info(
                    "sync.position.completed",
                    book_id=book,
                    chapter_uid=attempt.position.chapter_uid,
                )
                self.notice_level = "information"
                self.status = "同步成功"
                event = self.store.pending_position(account, book)
                if event is None:
                    return
            else:
                if (
                    cloud is not None
                    and choose_progress(
                        event.position,
                        cloud,
                        now=time(),
                        receipt=self.store.sync_receipt(account, book),
                    )
                    == "cloud"
                ):
                    await self.adopt_remote(
                        event, cloud, allow_no_pending=interval is not None and original is None
                    )
                else:
                    warning("sync.position.unconfirmed", book_id=book)
                    self.notice_level = "warning"
                    self.status = "待确认：上次写入尚未核实，未重发"
                return
        if (
            cloud is not None
            and choose_progress(
                event.position, cloud, now=time(), receipt=self.store.sync_receipt(account, book)
            )
            == "cloud"
        ):
            await self.adopt_remote(
                event, cloud, allow_no_pending=interval is not None and original is None
            )
            return
        document = self.documents.get(event.position.chapter_uid)
        if document is None or not document.verified_online:
            chapters = await self.provider.get_chapters(self.book)
            chapter = next(
                (item for item in chapters if item.uid == event.position.chapter_uid), None
            )
            if chapter is None:
                raise PositionError("待同步章节不在当前目录中。")
            document = await self.provider.get_chapter(self.book, chapter)
        prepared = prepare_document(document.source, document.format)
        if not document.verified_online or not prepared.accepts_revision(
            event.position.anchor.revision
        ):
            raise PositionError("正文版本未确认，旧位置保留。")
        # 基于当前实际原始正文重算 UTF-16 源偏移，避免动态图片地址长度变化导致外发偏移漂移。
        send_offset = utf16_length(document.source[: prepared.source_offset(event.position.anchor)])
        send_event = replace(event, offset=send_offset) if send_offset != event.offset else event
        if cloud is None or cloud.percentage is None:
            raise ValueError("云端缺少可沿用的实际百分比，未猜测写入。")
        async with create_web_client(self.provider.credentials, self.provider.transport) as client:
            if not await matching_account(client, self.provider.credentials.api_key):
                raise WebSessionExpired("读写账号未匹配。")
            renewal = await renew_session(client, "/web/book/read")
            code = renewal.get("errCode", renewal.get("errcode", 0))
            if code in (-2010, -2012, -2013):
                raise WebSessionExpired("网页会话续期已失效。")
            if renewal.get("succ") != 1 or code:
                raise ValueError("网页会话续期未确认，未写入位置。")
            if not await matching_account(client, self.provider.credentials.api_key):
                raise WebSessionExpired("续期后账号未匹配。")
            context = await position_context(
                client, book, event.position.chapter_uid, require_timing_token=interval is not None
            )
            # 准备后再次比较跨端进度；服务未提供条件写入，仍不能承诺原子冲突保护。
            latest_cloud = await self.provider.get_cloud_progress(self.book)
            if (
                latest_cloud is not None
                and choose_progress(
                    event.position,
                    latest_cloud,
                    now=time(),
                    receipt=self.store.sync_receipt(account, book),
                )
                == "cloud"
            ):
                await self.adopt_remote(
                    event, latest_cloud, allow_no_pending=interval is not None and original is None
                )
                return
            # 准备上下文时可能又阅读了新位置；过期事件不再发出。
            if self.store.pending_position(account, book) != original or not current():
                return
            if interval is None:
                payload = enter_payload(context, send_event.offset, cloud.percentage, int(time()))
                self.store.start_attempt(send_event, previous_pending=original)
            else:
                payload = reading_payload(
                    context,
                    send_event.offset,
                    cloud.percentage,
                    int(interval.seconds),
                    int(time() * 1000),
                    randbelow(1_000_000_000),
                )
                if not self.store.start_time_attempt(
                    interval, send_event, previous_pending=original
                ):
                    return
            try:
                result = await WriteClient(client, context).write_position(payload)
            except BaseException:
                if interval is not None:
                    self.store.set_time_status(interval.interval_id, "unknown")
                raise
            if interval is not None:
                self.store.set_time_status(
                    interval.interval_id,
                    "accepted"
                    if result.status == "confirmed"
                    else "local"
                    if result.status in ("not_sent", "rejected")
                    else "unknown",
                )
            if result.status in ("not_sent", "rejected"):
                self.store.finish_attempt(send_event)
                if result.status == "rejected":
                    self.store.block_sync(send_event)
                if result.http_status in (401, 403) or result.data.get(
                    "errCode", result.data.get("errcode")
                ) in (-2010, -2012, -2013):
                    raise WebSessionExpired("网页会话已失效。")
                warning(
                    "sync.position.rejected",
                    book_id=book,
                    result=result.status,
                    http_status=result.http_status,
                )
                self.notice_level = "error"
                self.status = (
                    "同步失败：确定未发送，稍后重试"
                    if result.status == "not_sent"
                    else "同步失败：服务拒绝，等待手动重试"
                )
                return
        returned = await self.provider.get_cloud_progress(self.book)
        if matches_position(send_event, returned):
            assert returned is not None
            self.store.finish_attempt(send_event, cloud_fingerprint(returned))
            info(
                "sync.position.completed", book_id=book, chapter_uid=send_event.position.chapter_uid
            )
            self.notice_level = "information"
            self.status = (
                "同步成功"
                if self.store.pending_position(account, book) is None
                else "本地已保存 · 待同步"
            )
        else:
            warning("sync.position.unconfirmed", book_id=book)
            self.notice_level = "warning"
            self.status = "待确认：云端尚未匹配，未重发"

    async def adopt_remote(
        self, event: PendingPosition, cloud: CloudProgress, *, allow_no_pending: bool = False
    ) -> None:
        """核实 cloud 正文后恢复，event 在网络等待后已过期则不修改本地。"""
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
        if self.store.adopt_cloud(
            event, document, anchor, cloud.updated_at, allow_no_pending=allow_no_pending
        ):
            info("sync.position.adopted", book_id=self.book.book_id, chapter_uid=cloud.chapter_uid)
            self.remote = cloud
            self.notice_level = "information"
            self.status = "已采用较新云端位置"
