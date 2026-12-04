"""选择续读来源并加载对应章节，云端失败时保留本地记录。"""

from contextlib import suppress
from dataclasses import dataclass, replace
from time import time
from typing import Literal

from weread_cli.core.diagnostics import warning
from weread_cli.core.models import Book, Chapter, ChapterDocument
from weread_cli.core.positions import ContentAnchor, PositionError
from weread_cli.reading.cloud_positions import cloud_anchor
from weread_cli.reading.source_positions import prepare_document
from weread_cli.storage.progress import ProgressStore
from weread_cli.sync.models import CloudProgress, ReadingProgress
from weread_cli.sync.policy import choose_progress, cloud_fingerprint, matches_position
from weread_cli.weread.chapter_protocol import ContentError
from weread_cli.weread.provider import ProviderError, WereadProvider
from weread_cli.weread.web_reader import WebSessionExpired


@dataclass(frozen=True)
class ResumePlan:
    """position 是选中的记录，fallback 保留云端恢复失败时可用的本地记录，offline_fallback 标记云端查询断网回退。"""

    position: ReadingProgress | CloudProgress
    fallback: ReadingProgress | None
    notice: str
    offline_fallback: bool = False

    def local_fallback(self, reason: str) -> "ResumePlan | None":
        """仅在当前来源是云端时按 reason 回退一次，避免循环或覆盖旧记录。"""
        if isinstance(self.position, CloudProgress) and self.fallback is not None:
            return ResumePlan(self.fallback, None, f"{reason} 采用本地阅读位置。")
        return None


@dataclass(frozen=True)
class ResumePoint:
    """anchor 已转换为本地字符，updated_at 保留原阅读时间，source/notice 说明来源。"""

    anchor: ContentAnchor
    updated_at: float | None
    source: Literal["local", "cloud"]
    notice: str


async def select_resume(
    provider: WereadProvider, store: ProgressStore, book: Book
) -> ResumePlan | None:
    """通过 provider 只读查询 book 的位置，与 store 的本地实际阅读时间比较。"""
    local = store.load(book.account_id, book.book_id)
    try:
        cloud = await provider.get_cloud_progress(book)
    except ProviderError as error:
        if local is None:
            raise
        warning(
            "library.resume", book_id=book.book_id, exception=type(error).__name__, fallback="local"
        )
        return ResumePlan(
            local, None, f"云端位置读取失败：{error} 采用本地阅读位置。", offline_fallback=True
        )
    now = time()
    if cloud is not None and cloud.updated_at is not None and cloud.updated_at > now:
        cloud = replace(cloud, updated_at=None)
    # 自身已核实的上传时间不是其他设备的新阅读时间。
    attempt = store.pending_position(book.account_id, book.book_id, attempt=True)
    if cloud is not None and attempt is not None and matches_position(attempt, cloud):
        store.finish_attempt(attempt, cloud_fingerprint(cloud))
    chosen = choose_progress(
        local, cloud, now=now, receipt=store.sync_receipt(book.account_id, book.book_id)
    )
    if chosen == "cloud":
        assert cloud is not None
        notice = "采用云端阅读位置。"
        if cloud.updated_at is None:
            notice += "云端阅读时间未知，无法比较新旧。"
        return ResumePlan(cloud, local, notice)
    if chosen == "local":
        assert local is not None
        return ResumePlan(local, None, "采用本地阅读位置。")
    return None


async def load_resume(
    provider: WereadProvider,
    book: Book,
    chapters: list[Chapter],
    plan: ResumePlan,
    *,
    prefer_cache: bool = False,
) -> tuple[ChapterDocument, ResumePoint, ResumePlan]:
    """加载 plan 的章节并转换锚点；仅在线正常且采用本地记录时允许 prefer_cache 直通原始缓存。"""
    try:
        chapter = next(
            (chapter for chapter in chapters if chapter.uid == plan.position.chapter_uid), None
        )
        if chapter is None:
            raise PositionError("保存的章节已不在目录中，旧记录已保留。")
        use_cache = (
            prefer_cache
            and isinstance(plan.position, ReadingProgress)
            and not plan.offline_fallback
            and not provider.using_cache
        )
        document = await provider.get_chapter(book, chapter, prefer_cache=use_cache)
        position = plan.position
        if isinstance(position, CloudProgress):
            if document.from_cache:
                raise PositionError("仅有缓存正文，不能用它确认新的云端坐标。")
            point = ResumePoint(
                cloud_anchor(document, position), position.updated_at, "cloud", plan.notice
            )
        else:
            anchor = position.anchor
            with suppress(PositionError):
                anchor = prepare_document(document.source, document.format).normalize_anchor(anchor)
            point = ResumePoint(anchor, position.updated_at, "local", plan.notice)
        return document, point, plan
    except WebSessionExpired:
        raise
    except (ContentError, ProviderError, PositionError) as error:
        fallback = plan.local_fallback(f"云端位置无法恢复：{error}")
        if fallback is None:
            raise
        return await load_resume(provider, book, chapters, fallback)
