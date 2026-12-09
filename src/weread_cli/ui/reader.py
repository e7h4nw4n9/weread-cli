"""图形阅读的加载与续读控制；不再渲染独立文字阅读界面。"""

import asyncio
import json
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import replace
from functools import partial
from typing import ClassVar, Literal
from uuid import uuid4

from textual.app import App, ComposeResult
from textual.binding import BindingType
from textual.screen import Screen
from textual.timer import Timer
from textual.widgets import Static

from weread_cli.account.account import AccountService
from weread_cli.core.diagnostics import failure, info, warning
from weread_cli.core.models import Book, Chapter, ChapterDocument
from weread_cli.core.positions import PositionError
from weread_cli.reading.navigation import ChapterTarget
from weread_cli.reading.reading_clock import ReadingClock
from weread_cli.reading.reading_resume import ResumePlan, ResumePoint, load_resume
from weread_cli.reading.source_positions import prepare_document
from weread_cli.reading.time_ledger import BookTimeLedger
from weread_cli.rendering.graphics_render import RenderWorkerFactory
from weread_cli.rendering.letter_spacing import DEFAULT_LETTER_SPACING_SCALE
from weread_cli.rendering.session_render_cache import SessionRenderWorkspace
from weread_cli.storage.progress import ProgressStore
from weread_cli.storage.reading_time import TimeInterval
from weread_cli.sync.exit_queue import BookExitSyncQueue
from weread_cli.sync.models import PendingPosition, SyncOutcome
from weread_cli.sync.position_sync import PositionSync
from weread_cli.terminal.terminal import terminal_capabilities
from weread_cli.ui.catalogue import CatalogueScreen
from weread_cli.ui.graphics_screen import (
    GraphicsCallbacks,
    GraphicsRenderOptions,
    GraphicsScreen,
    GraphicsSessionOptions,
)
from weread_cli.ui.help_screen import HelpScreen
from weread_cli.ui.loading import LoadingState
from weread_cli.ui.navigation import LOADING_BINDINGS
from weread_cli.ui.session_recovery import SessionExpired
from weread_cli.ui.sync_notice import SyncNotice
from weread_cli.ui.task_messages import MessageHost, report
from weread_cli.weread.chapter_protocol import ContentError
from weread_cli.weread.provider import ProviderError, WereadProvider
from weread_cli.weread.web_reader import WebSessionExpired


class ReaderScreen(Screen[None]):
    """加载页只显示进度或错误，正文一律交给图形书页。"""

    BINDINGS: ClassVar[list[BindingType]] = [*LOADING_BINDINGS]
    PREFETCH_DELAY_SECONDS = 0.8
    TICK_INTERVAL_SECONDS = 1.0
    AUTO_TIME_SYNC_BACKOFF_SECONDS = 60.0
    DEFAULT_CSS = """
    ReaderScreen #reading-status { display: none; }
    ReaderScreen #debug-status {
        dock: bottom; height: auto; padding: 0 1;
        background: $surface; color: $text-muted;
    }
    """

    def __init__(
        self,
        provider: WereadProvider,
        account: AccountService,
        book: Book,
        chapter: Chapter,
        chapters: list[Chapter] | None = None,
        progress: ProgressStore | None = None,
        resume_plan: ResumePlan | None = None,
        *,
        load_notice: tuple[str, int] | None = None,
        owns_provider: bool = False,
        recover_time: bool = True,
        render_worker_factory: RenderWorkerFactory | None = None,
        prefetch_delay: float | None = None,
        tick_interval: float = TICK_INTERVAL_SECONDS,
        clock: Callable[[], float] | None = None,
    ) -> None:
        """provider/account 提供账号，book/chapter/chapters 指定内容，progress/resume_plan 控制续读，owns_provider 控制连接池回收，recover_time 控制进入时是否回收历史未收口时长，render_worker_factory/prefetch_delay/tick_interval/clock 可选注入渲染与时钟接缝。"""
        super().__init__()
        self.provider, self.account, self.book = provider, account, book
        self._owns_provider = owns_provider
        self._render_worker_factory = render_worker_factory
        self._prefetch_delay = prefetch_delay
        self._tick_interval = tick_interval
        self.chapter_target = ChapterTarget(chapter)
        self.chapter = chapter
        self.chapters = chapters if chapters is not None else [chapter]
        self.progress = progress
        self.resume_plan = resume_plan
        self.recovery_point: ResumePoint | None = None
        self.recovery_settings = (1.0, 1.6, DEFAULT_LETTER_SPACING_SCALE)
        self.document: ChapterDocument | None = None
        self.load_notice = load_notice
        self.load_version = 0
        self.prefetch_timer: Timer | None = None
        self.closing = False
        self.close_task: asyncio.Task[None] | None = None
        self.loading = False
        self.sync = PositionSync(provider, progress, book) if progress is not None else None
        self.syncing = False
        self.sync_aborted = False
        self.sync_task: asyncio.Task[object] | None = None
        self._host_app: App[object] | None = None
        self.settlement_lock = asyncio.Lock()
        self.transitioning = False
        self.sync_notice_version = 0
        self.manual_notice_requested = False
        self.manual_followup_requested = False
        self.record_start = resume_plan is None
        self.graphic_screen: GraphicsScreen | None = None
        self._render_workspace: SessionRenderWorkspace | None = None
        self.pending_cloud_resume: ResumePlan | None = None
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

    def compose(self) -> ComposeResult:
        """居中显示加载状态与底部调试栏，不提供文字正文或 g 模式切换。"""
        yield MessageHost()
        yield LoadingState("正在加载章节…", id="reader-loading")
        status = Static("", id="reading-status", markup=False)
        status.display = False
        yield status
        debug_bar = Static("", id="debug-status", markup=False)
        debug_bar.display = bool(getattr(self.app, "debug_mode", False))
        yield debug_bar

    def show_loading(self, message: str) -> None:
        """立即显示居中加载态与 message，同步更新底部调试栏。"""
        if not self.is_attached:
            return
        for loading in self.query("#reader-loading").results(LoadingState):
            loading.show(message)
        self.update_debug_status(message)

    def hide_loading(self, stage: str = "") -> None:
        """隐藏居中加载态，并按 stage 更新底部调试栏。"""
        if not self.is_attached:
            return
        for loading in self.query("#reader-loading").results(LoadingState):
            loading.hide()
        if stage:
            self.update_debug_status(stage)

    def update_debug_status(self, stage: str) -> None:
        """在 --debug 模式下向底部状态栏写入章节与阶段 stage 诊断。"""
        if not self.is_attached:
            return
        bar = next(iter(self.query("#debug-status").results(Static)), None)
        if bar is None:
            return
        debug_mode = bool(getattr(self.app, "debug_mode", False))
        bar.display = debug_mode
        if debug_mode:
            bar.update(f"{self.chapter.title} · {stage} · {self.reading_time_status()}")

    @property
    def render_workspace(self) -> SessionRenderWorkspace:
        """返回绑定本次阅读生命周期的会话渲染工作区，首次访问时按需初始化并清理遗留临时目录。"""
        if self._render_workspace is None:
            self._render_workspace = SessionRenderWorkspace(
                self.provider.cache_root.parent / "render",
                worker_factory=self._render_worker_factory,
            )
        return self._render_workspace

    async def _close_render_workspace(self) -> None:
        """幂等停止预热任务并销毁当前阅读会话的渲染工作区与自有连接池。"""
        self.workers.cancel_group(self, "render-warmup")
        workspace = self._render_workspace
        if workspace is not None:
            await workspace.close()
        if self._owns_provider:
            await self.provider.aclose()

    def on_mount(self) -> None:
        """进入后初始化会话渲染工作区并异步预热长驻渲染子进程，同时加载当前章节。"""
        self._host_app = self.app
        self.reading_clock.focus(self.app.app_focus)
        workspace = self.render_workspace
        self.run_worker(workspace.warm_up(), group="render-warmup", exclusive=True)
        self.start_load()
        self.set_interval(self._tick_interval, self.tick_reading_time)

    def adjacent_chapter(self, offset: int) -> Chapter | None:
        """返回当前章节偏移 offset 处的相邻章节，越界或缺失时返回 None。"""
        try:
            index = self.chapters.index(self.chapter) + offset
        except ValueError:
            return None
        return self.chapters[index] if 0 <= index < len(self.chapters) else None

    def cancel_prefetch(self) -> None:
        """立即停止挂起的下一章预取定时器并取消后台预取及预渲染任务。"""
        if self.prefetch_timer is not None:
            self.prefetch_timer.stop()
            self.prefetch_timer = None
        if self._render_workspace is not None:
            self._render_workspace.cancel_background()
        self.workers.cancel_group(self, "prefetch")

    def schedule_next_prefetch(self, *, version: int | None = None) -> None:
        """当前章首帧就绪后按防抖窗口安排下一章预取；version 用于过滤过期回调。"""
        self.cancel_prefetch()
        if self.closing or self.transitioning:
            return
        if version is not None and version != self.load_version:
            return
        next_chapter = self.adjacent_chapter(1)
        if next_chapter is None:
            return
        target_version = self.load_version
        delay = (
            self.PREFETCH_DELAY_SECONDS if self._prefetch_delay is None else self._prefetch_delay
        )
        self.prefetch_timer = self.set_timer(
            delay,
            partial(self.start_next_prefetch, next_chapter, target_version),
        )

    def start_next_prefetch(self, chapter: Chapter, version: int) -> None:
        """防抖窗口到期后启动 chapter 的后台预缓存，version 过期则跳过。"""
        self.prefetch_timer = None
        if self.closing or self.transitioning or version != self.load_version:
            return
        self.run_worker(
            self.prefetch_next_chapter(chapter, version), group="prefetch", exclusive=True
        )

    async def prefetch_next_chapter(self, chapter: Chapter, version: int) -> None:
        """静默预缓存下一章 chapter 的原始正文、样式与插图，书页空闲时继续低优先级预渲染临时 PDF 与首屏位图。"""
        if self.closing or self.transitioning or version != self.load_version:
            return
        if not await self.provider.prefetch_chapter(self.book, chapter):
            return
        await self._prerender_cached_chapter(chapter, version)

    async def _prerender_cached_chapter(self, chapter: Chapter, version: int) -> None:
        """基于已落盘的原始缓存低优先级预渲染 chapter 至会话缓存，任何前台活跃或异常静默让路。"""
        if self.closing or self.transitioning or version != self.load_version:
            return
        graphic = self.graphic_screen
        if graphic is None or self._render_workspace is None:
            return
        await graphic.wait_until_settled()
        if (
            self.closing
            or self.transitioning
            or version != self.load_version
            or self.graphic_screen is not graphic
        ):
            return
        viewport = graphic.prerender_viewport()
        if viewport is None:
            return
        try:
            bundle = self.provider.load_cached_chapter_bundle(self.book, chapter)
            if bundle is None:
                return
            document, stylesheet, images = bundle
            prepared = prepare_document(document.source, document.format)
        except (ContentError, ValueError, OSError) as error:
            warning(
                "render.prerender.failed",
                book_id=self.book.book_id,
                chapter_uid=chapter.uid,
                exception=type(error).__name__,
            )
            return
        if (
            self.closing
            or self.transitioning
            or version != self.load_version
            or self.graphic_screen is not graphic
            or not graphic.is_idle_for_prerender()
        ):
            return
        width, height, font_size, line_height, letter_spacing_scale, foreground = viewport
        await self._render_workspace.prerender_chapter(
            prepared,
            book_id=self.book.book_id,
            chapter_uid=chapter.uid,
            stylesheet=stylesheet,
            images=images,
            width=width,
            height=height,
            font_size=font_size,
            line_height=line_height,
            letter_spacing_scale=letter_spacing_scale,
            foreground=foreground,
        )

    def start_load(
        self, *, force_refresh: bool = False, loading_message: str | None = None
    ) -> None:
        """按 force_refresh 与可选 loading_message 启动当前章节加载，取消旧请求及挂起预取；强刷时失效当前章会话渲染缓存。"""
        self.cancel_prefetch()
        if force_refresh and self._render_workspace is not None:
            self._render_workspace.invalidate_chapter(self.book.book_id, self.chapter.uid)
        self.reading_clock.pause("加载")
        self.load_version += 1
        if self.load_version > 1 or self.load_notice is None:
            from time import monotonic_ns

            self.load_notice = (
                self.load_notice[0] if self.load_notice else f"chapter-{uuid4().hex}",
                monotonic_ns(),
            )
        self.loading = True
        self.show_loading(
            loading_message or ("正在刷新章节…" if force_refresh else "正在加载章节…")
        )
        self.run_worker(
            self.load_chapter(self.load_version, force_refresh=force_refresh),
            group="chapter",
            exclusive=True,
        )

    def action_reload(self) -> None:
        """主动强制联网重试当前章节，取消旧请求并使旧结果失效。"""
        self.start_load(force_refresh=True)

    async def load_chapter(self, version: int, *, force_refresh: bool = False) -> None:
        """按 version 读取并验证正文/续读位置，force_refresh 强制联网绕过缓存，只为仍有效的任务打开图形页。"""
        prefer_cache = not force_refresh
        try:
            plan = self.resume_plan
            point = None
            if plan is not None:
                document, point, plan = await load_resume(
                    self.provider, self.book, self.chapters, plan, prefer_cache=prefer_cache
                )
            else:
                document = await self.provider.get_chapter(
                    self.book, self.chapter, prefer_cache=prefer_cache
                )
            if version != self.load_version or self.closing or self.transitioning:
                return
            if document.from_cache:
                self.notify("正在使用本地缓存阅读。", severity="warning")
            self._absorb_reading_time()
            self.document = document
            self.chapter = document.chapter
            self.resume_plan = plan
            info(
                "chapter.loaded",
                book_id=document.book.book_id,
                chapter_uid=document.chapter.uid,
                format=document.format,
                from_cache=document.from_cache,
            )
            if self.recovery_point is not None:
                point = self.recovery_point
                try:
                    normalized = prepare_document(
                        document.source, document.format
                    ).normalize_anchor(point.anchor)
                except PositionError as error:
                    failure(
                        "chapter.resume_locate",
                        error,
                        book_id=document.book.book_id,
                        chapter_uid=document.chapter.uid,
                    )
                    self.notify(
                        "正文已变化，旧位置已保留，从目标章节开头显示。", severity="warning"
                    )
                    point = None
                else:
                    point = replace(point, anchor=normalized)
            capabilities = terminal_capabilities()
            if not capabilities.graphics:
                raise ContentError(
                    "图像协议不可用，请退出后运行 weread doctor 检查终端；不提供文字回退。"
                )
            self.graphic_screen = GraphicsScreen(
                self.provider,
                document,
                capabilities,
                session=GraphicsSessionOptions(
                    progress=self.progress,
                    resume=point,
                    from_start=point is None,
                    landing=self.chapter_target.landing,
                    chapters=self.chapters,
                    sync=self.sync,
                    record_start=self.record_start,
                    reading_clock=self.reading_clock,
                    load_notice=self.load_notice,
                    prefer_cache=prefer_cache,
                ),
                callbacks=GraphicsCallbacks(
                    reading_changed=self.reading_changed,
                    reading_time_status=self.reading_time_status,
                    retry_sync=self.retry_sync,
                    session_expired=self.session_expired,
                    catalogue_closed=self.apply_cloud_resume,
                    reading_ready=partial(self.schedule_next_prefetch, version=version),
                ),
                render=GraphicsRenderOptions(workspace=self.render_workspace),
            )
            (
                self.graphic_screen.font_scale,
                self.graphic_screen.line_height,
                self.graphic_screen.letter_spacing_scale,
            ) = self.recovery_settings
            self.record_start = False
            self.recovery_point = None
            self.app.push_screen(
                self.graphic_screen, partial(self.graphics_closed, screen=self.graphic_screen)
            )
        except (ContentError, ProviderError, PositionError) as error:
            if version == self.load_version and not self.closing:
                failure(
                    "chapter.load", error, book_id=self.book.book_id, chapter_uid=self.chapter.uid
                )
                if isinstance(error, WebSessionExpired):
                    self.session_expired()
                self.hide_loading("章节加载失败")
                report(self, "chapter", version, str(error), finished=True, level="error")
        finally:
            if version == self.load_version:
                self.loading = False

    def session_expired(self) -> None:
        """当前阅读任务请求应用收口旧会话并重新扫码。"""
        if not self.closing:
            self.post_message(SessionExpired(self))

    def graphics_closed(
        self, reason: ChapterTarget | Chapter | str | None, *, screen: GraphicsScreen | None = None
    ) -> None:
        """reason 为选中章节、云端定位失败信息或正常关闭；分别切章、回退或返回书架。"""
        if self.closing or (screen is not None and screen is not self.graphic_screen):
            return
        self.reading_clock.pause("加载")
        if isinstance(reason, ChapterTarget):
            if self.graphic_screen is not None:
                self.recovery_settings = (
                    self.graphic_screen.font_scale,
                    self.graphic_screen.line_height,
                    self.graphic_screen.letter_spacing_scale,
                )
            self.chapter_selected(reason.chapter, target=reason)
            return
        if isinstance(reason, Chapter):
            if self.graphic_screen is not None:
                self.recovery_settings = (
                    self.graphic_screen.font_scale,
                    self.graphic_screen.line_height,
                    self.graphic_screen.letter_spacing_scale,
                )
            self.chapter_selected(reason)
            return
        if reason == "force-refresh":
            self.cancel_prefetch()
            graphic = self.graphic_screen
            if graphic is not None:
                self.recovery_settings = (
                    graphic.font_scale,
                    graphic.line_height,
                    graphic.letter_spacing_scale,
                )
                anchor = graphic.recovery_anchor()
                if anchor is not None:
                    stamp = graphic.saved_progress.updated_at if graphic.saved_progress else None
                    self.recovery_point = ResumePoint(anchor, stamp, "local", "")
            self.resume_plan = None
            self.record_start = False
            self.flush_reading_time()
            self.graphic_screen = None
            self.start_load(force_refresh=True)
            return
        if reason == "sync-cloud":
            self.close_time_interval()
            self.graphic_screen = None
            self.start_load(loading_message="正在切换章节…")
            return
        if reason is None:
            self.cancel_prefetch()
            self.show_loading("正在返回书架…")
            self.run_worker(self.leave_book(), group="leave")
            return
        fallback = self.resume_plan.local_fallback(reason) if self.resume_plan else None
        self.close_time_interval()
        self.graphic_screen = None
        if fallback is not None:
            self.resume_plan = fallback
            self.start_load(loading_message="正在切换章节…")
        else:
            self.resume_plan = None
            self.hide_loading("定位失败")
            report(self, "chapter", self.load_version, reason, finished=True, level="error")

    def action_catalogue(self) -> None:
        """错误期间可选其他章节；加载或切章过渡未结束时不叠加会被异步结果覆盖的弹窗。"""
        if self.loading or self.transitioning:
            self.notify("正在读取章节，请稍候。")
            return
        self.app.push_screen(
            CatalogueScreen(self.chapters, self.chapter.uid), self.chapter_selected
        )

    def chapter_selected(
        self, chapter: Chapter | None, *, target: ChapterTarget | None = None
    ) -> None:
        """chapter 为明确选择；target 携带连续翻章落点，默认章首，直接加载新章不等待云端结算。"""
        if chapter is not None and self.close_task is None and not self.closing:
            self.cancel_prefetch()
            self.reading_clock.pause("加载")
            self.flush_reading_time()
            chosen = target or ChapterTarget(chapter)
            info(
                "reader.chapter_change",
                book_id=self.book.book_id,
                chapter_uid=chosen.chapter.uid,
                landing=chosen.landing,
            )
            self.chapter_target = chosen
            self.pending_cloud_resume = None
            self.recovery_point = None
            self.chapter = chosen.chapter
            self.record_start = True
            self.document = None
            self.graphic_screen = None
            self.resume_plan = None
            self.start_load(loading_message="正在切换章节…")

    def change_chapter(self, offset: int) -> None:
        """按 offset 更新目标章节，快速输入通过独占任务和版本保留最后目标。"""
        index = self.chapters.index(self.chapter) + offset
        if 0 <= index < len(self.chapters):
            self.chapter_selected(self.chapters[index])
        else:
            self.notify("已到章节边界。")

    def action_previous_chapter(self) -> None:
        """加载上一章。"""
        self.change_chapter(-1)

    def action_next_chapter(self) -> None:
        """加载下一章。"""
        self.change_chapter(1)

    def action_help(self) -> None:
        """打开居中模块化帮助弹窗并将图形阅读模块置顶。"""
        self.app.push_screen(HelpScreen(current_module="graphics"))

    def reading_changed(self) -> None:
        """真实阅读已落盘；清除挂起的云端恢复目标，不触发翻页自动联网回传。"""
        self.pending_cloud_resume = None

    def _is_offline_reading(self) -> bool:
        """判断当前是否处于断网降级离线阅读状态；离线期间不触发在线时长上报。"""
        if self.document is not None:
            return self.document.from_cache
        return self.provider.using_cache

    def _has_uploadable_online_time(self, *, has_position: bool) -> bool:
        """判断当前是否存在可上报的在线整数有效时长（非离线降级、满 1 秒且存在本书位置）。"""
        return (
            not self._is_offline_reading()
            and int(self.time_ledger.online_seconds) >= 1
            and has_position
        )

    def _resolve_host_app(self) -> App[object] | None:
        """返回当前或此前挂载的宿主应用引用，使离书后的后台回传仍能安全投递通知。"""
        if self._host_app is not None:
            return self._host_app
        if self.is_attached:
            self._host_app = self.app
        return self._host_app

    def _exit_sync_queue(self) -> BookExitSyncQueue | None:
        """返回宿主应用提供的应用级离书串行队列；独立单元测试宿主无此队列时返回 None。"""
        host = self._resolve_host_app()
        queue = getattr(host, "exit_sync_queue", None)
        return queue if isinstance(queue, BookExitSyncQueue) else None

    def _is_sync_active(self) -> bool:
        """核实当前同步未被登出或会话失效强行中止；正常离书后在途同步仍允许平稳收口。"""
        return not self.sync_aborted

    def _can_rollback_reading_time(self) -> bool:
        """仅当阅读页仍处于活跃阅读期时允许将发送前失败的在线秒数滚回内存账本。"""
        return not self.sync_aborted and not self.closing and not self.transitioning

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

    def _emit_sync_notice(
        self,
        text: str,
        level: Literal["information", "warning", "error"],
        *,
        auth_expired: bool = False,
    ) -> None:
        """向当前或此前挂载的宿主应用投递一条带 text、level 与凭据失效标记 auth_expired 的后台 SyncNotice。"""
        host = self._resolve_host_app()
        if host is None or not host.is_running:
            return
        host.post_message(
            SyncNotice(
                self.book.account_id,
                self.book.book_id,
                text,
                level,
                False,
                auth_expired=auth_expired,
            )
        )

    def _post_sync_notice(self, outcome: SyncOutcome) -> None:
        """将单次同步不可变结果 outcome 以 SyncNotice 转发给应用统一去重通知。"""
        self._emit_sync_notice(
            outcome.status,
            outcome.notice_level,
            auth_expired=outcome.authentication_expired or outcome.key_expired,
        )

    def _has_pending_position(self) -> bool:
        """判断本书在持久存储中是否存在待同步位置或未核实写入意图。"""
        if self.progress is None:
            return False
        account_id, book_id = self.book.account_id, self.book.book_id
        return (
            self.progress.pending_position(account_id, book_id) is not None
            or self.progress.pending_position(account_id, book_id, attempt=True) is not None
        )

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
        """响应按 s 手动合并回传最新进度与已累计在线整数秒；有同步在途时提示并排队跟进一次。"""
        if self.sync is None or self.progress is None or self.closing or self.transitioning:
            return
        if self.syncing:
            self.manual_notice_requested = True
            self.manual_followup_requested = True
            report(self, "sync", self.sync_notice_version, "正在同步…")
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
            report(
                self,
                "sync",
                self.sync_notice_version,
                status_text,
                finished=True,
                level="information",
            )
            return
        self._resolve_host_app()
        self.app.run_worker(
            self.synchronize(manual=True, include_online_time=has_time),
            group="sync",
            exit_on_error=False,
        )

    async def synchronize(
        self,
        *,
        manual: bool = False,
        time_interval: str | None = None,
        allow_rollback: bool = False,
        include_online_time: bool = False,
    ) -> None:
        """同步状态传回图形页；manual 允许明确重试，time_interval 指定已冻结区间，allow_rollback 控制滚回，include_online_time 在占位后按需冻结在线整数秒。"""
        if self.sync is None or self.syncing or self.sync_aborted or self.closing:
            return
        self._resolve_host_app()
        self.syncing = True
        self.sync_task = asyncio.current_task()
        self.sync_notice_version += 1
        if manual:
            report(self, "sync", self.sync_notice_version, "正在同步…")
        current_manual = manual
        current_interval = time_interval
        current_allow_rollback = allow_rollback
        try:
            if current_interval is None and include_online_time:
                saved, frozen_id = self._close_time_interval_checked(local_only=False)
                if not saved:
                    if current_manual or self.manual_notice_requested:
                        report(
                            self,
                            "sync",
                            self.sync_notice_version,
                            "本地阅读记录保存或读取失败；同步未完成",
                            finished=True,
                            level="error",
                        )
                    return
                current_interval = frozen_id
                current_allow_rollback = frozen_id is not None
            while True:
                version, graphic = self.load_version, self.graphic_screen
                started = (
                    self.progress.pending_position(self.book.account_id, self.book.book_id)
                    if self.progress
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
                self.refresh_reading_time_summary()
                if outcome.authentication_expired:
                    self.account.web_status = "已失效"
                if outcome.key_expired:
                    self.account.key_status = "已失效"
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
                    report(
                        self,
                        "sync",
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
                    and version == self.load_version
                    and graphic is not None
                    and graphic is self.graphic_screen
                    and graphic.is_attached
                    and not graphic.closing
                ):
                    # 目录遮挡期间保留恢复目标，不依赖下轮同步会重置的 remote。
                    self.pending_cloud_resume = ResumePlan(remote, None, "采用较新云端阅读位置。")
                    self.apply_cloud_resume()
                return
        except asyncio.CancelledError:
            self.refresh_reading_time_summary()
            raise
        except sqlite3.Error as error:
            self._time_summary = None
            if self.is_attached:
                self.time_storage_failed(error)
                if current_manual or self.manual_notice_requested:
                    report(
                        self,
                        "sync",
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

    def apply_cloud_resume(self) -> None:
        """仅在原书页重新可见时消费待恢复目标；目录取消会调用此方法。"""
        graphic = self.graphic_screen
        if (
            self.pending_cloud_resume is None
            or self.closing
            or graphic is None
            or not graphic.is_attached
            or graphic.closing
            or self.app.screen is not graphic
        ):
            return
        self.resume_plan = self.pending_cloud_resume
        self.pending_cloud_resume = None
        self.recovery_point = None
        self.recovery_settings = (
            graphic.font_scale,
            graphic.line_height,
            graphic.letter_spacing_scale,
        )
        graphic.dismiss("sync-cloud")

    async def settle_before_transition(self, *, local_only: bool = True) -> None:
        """登出、会话失效或无应用级离书队列时仅做本地冻结并取消旧同步，不再阻塞等待网络结算。"""
        del local_only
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
        """将未能上传且仍停留在 current 状态的 interval_id 兜底转为 local；notify_error 控制是否界面报错。"""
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
                self._refresh_debug_bar()
        except sqlite3.Error as error:
            self._time_summary = None
            if notify_error and self.is_attached:
                self.time_storage_failed(error)
            else:
                failure("reading_time.storage", error)

    def _enqueue_exit_sync(
        self,
        queue: BookExitSyncQueue,
        *,
        saved: bool,
        interval_id: str | None,
        inflight: asyncio.Task[object] | None,
    ) -> None:
        """将本次离书状态移交应用级同书串行队列 queue，不阻塞当前界面返回。

        saved 表示本地冻结检查点是否落盘成功，interval_id 为冻结出的在线整数秒区间标识，
        inflight 为离书前已在途的阅读同步任务。
        """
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
        owned_provider = self.provider if self._owns_provider else None
        if owned_provider is not None:
            # 自有连接池交由离书队列清理回调统一关闭，避免弹出屏幕时提前中断后台回传。
            self._owns_provider = False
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
                self.refresh_reading_time_summary()
                if outcome.authentication_expired:
                    self.account.web_status = "已失效"
                if outcome.key_expired:
                    self.account.key_status = "已失效"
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

    async def close_reader(self, *, local_only: bool = False, close_workspace: bool = True) -> None:
        """冻结当前正文一次；local_only 用于主动登出及会话失效，close_workspace 控制是否同步等待渲染工作区销毁。"""
        if self.closing:
            if local_only:
                self.sync_aborted = True
            if close_workspace:
                await self._close_render_workspace()
            return
        if local_only and self.close_task is not None and not self.close_task.done():
            self.close_task.cancel()
            await asyncio.gather(self.close_task, return_exceptions=True)
            self.close_task = None
        if self.close_task is None:
            self.close_task = asyncio.create_task(self.finish_close(local_only=local_only))
        await asyncio.shield(self.close_task)
        if close_workspace:
            await self._close_render_workspace()

    async def finish_close(self, *, local_only: bool) -> None:
        """local_only 决定是否仅本地结算；存在应用级队列时本地冻结并立即移交后台串行收口。"""
        self.cancel_prefetch()
        self.workers.cancel_group(self, "chapter")
        self.workers.cancel_group(self, "render-warmup")
        self.transitioning = True
        self.pending_cloud_resume = None
        queue = None if local_only else self._exit_sync_queue()
        if queue is not None:
            self.reading_clock.pause("离书")
            saved, interval_id = self._close_time_interval_checked(local_only=False)
            inflight = (
                self.sync_task if self.sync_task is not None and not self.sync_task.done() else None
            )
            self.closing = True
            self.flush_reading_time(local_only=True)
            self.load_version += 1
            self._enqueue_exit_sync(queue, saved=saved, interval_id=interval_id, inflight=inflight)
            return
        await self.settle_before_transition(local_only=True)
        self.closing = True
        self.flush_reading_time(local_only=True)
        self.load_version += 1

    async def leave_book(self) -> None:
        """冻结本地状态、销毁会话渲染工作区并移交后台离书回传，零阻塞返回书架。"""
        await self.close_reader(close_workspace=True)
        if self in self.app.screen_stack:
            self.app.pop_screen()

    async def action_back(self) -> None:
        """退出加载页时先展示返回加载态并有界补发，再返回书架。"""
        self.show_loading("正在返回书架…")
        await self.leave_book()

    async def on_unmount(self) -> None:
        """使取消后仍返回的旧任务无法打开新页面，并彻底销毁会话渲染工作区与渲染子进程。"""
        self.cancel_prefetch()
        self.workers.cancel_group(self, "chapter")
        self.reading_clock.pause("离书")
        self.flush_reading_time(local_only=True)
        self.closing = True
        self.pending_cloud_resume = None
        report(self, "chapter", self.load_version, "", cancelled=True)
        report(self, "sync", self.sync_notice_version, "", cancelled=True)
        self.load_version += 1
        await self._close_render_workspace()

    @property
    def time_interval(self) -> str:
        """返回当前在线或离线桶的活跃时长区间标识。"""
        return self.time_ledger.active_interval_id(offline=self._is_offline_reading())

    def _current_time_anchor(self) -> str:
        """同步并序列化当前图形页阅读锚点，未挂载时沿用最近一次缓存锚点。"""
        graphic = self.graphic_screen
        anchor = graphic.reading_anchor if graphic is not None else None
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

    def _update_time_summary_from_records(self, records: Sequence[TimeInterval]) -> None:
        """从已读取的本书时长记录 records 汇总并缓存本地保留与待确认秒数。"""
        local = sum(item.seconds for item in records if item.status == "local")
        unknown = sum(item.seconds for item in records if item.status == "unknown")
        self._time_summary = (local, unknown)

    def _refresh_debug_bar(self) -> None:
        """若当前图形页已挂载且未关闭，同步刷新其底部调试栏展示。"""
        graphic = self.graphic_screen
        if isinstance(graphic, GraphicsScreen) and graphic.is_attached and not graphic.closing:
            graphic.update_status()

    def refresh_reading_time_summary(self) -> bool:
        """从本地存储刷新本书本地保留与待确认时长内存缓存，遇锁冲突标记暂不可读。"""
        if self.progress is None:
            self._time_summary = (0.0, 0.0)
            self._refresh_debug_bar()
            return True
        try:
            records = self.progress.time_intervals(self.book.account_id, self.book.book_id)
        except sqlite3.Error as error:
            failure("reading_time.status", error)
            self._time_summary = None
            self._refresh_debug_bar()
            return False
        self._update_time_summary_from_records(records)
        self._refresh_debug_bar()
        return True

    def time_storage_failed(self, error: sqlite3.Error) -> None:
        """记录 error 的安全诊断并明确提示存储失败，不声称时长已经保存。"""
        self._time_summary = None
        self._refresh_debug_bar()
        failure("reading_time.storage", error)
        self.notify(
            "本地阅读记录保存或读取失败；未保存时长仅暂存本进程，退出前请重试。", severity="error"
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

    def rollback_reading_time(self, seconds: float) -> None:
        """发送前失败时将未发出的在线整数秒无损滚回当前在线桶，设置 60 秒自动重试退避并刷新检查点。"""
        self.time_ledger.rollback_online(seconds)
        self.auto_time_sync_retry_at = (
            self.reading_clock.now() + self.AUTO_TIME_SYNC_BACKOFF_SECONDS
        )
        self.flush_reading_time()

    def tick_reading_time(self) -> None:
        """每秒刷新调试信息，每五秒持久化真实阅读余量，仅在线纯累计满 60 秒且不在退避期时触发自动上报。"""
        self._absorb_reading_time()
        if self.reading_clock.last - self.time_saved_at >= 5:
            self.flush_reading_time()
        if (
            self.document is not None
            and not self._is_offline_reading()
            and self.time_ledger.online_seconds >= 60
            and self.reading_clock.last >= self.auto_time_sync_retry_at
            and self.sync is not None
            and not self.syncing
            and not self.closing
            and not self.transitioning
        ):
            self._resolve_host_app()
            self.app.run_worker(
                self.settle_current_time(),
                group="time-sync",
                exit_on_error=False,
            )
        self._refresh_debug_bar()

    def reading_time_status(self) -> str:
        """直接读取内存缓存汇总，返回本次本书累计、本地保留、待确认秒数及暂停原因。"""
        if self._time_summary is None:
            return f"有效 {int(self.reading_clock.total)}秒 · 本地记录暂不可读 · {self.reading_clock.reason}"
        local, unknown = self._time_summary
        return f"有效 {int(self.reading_clock.total)}秒 · 本地保留 {int(local)}秒 · 待确认 {int(unknown)}秒 · {self.reading_clock.reason}"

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

    async def settle_current_time(self) -> None:
        """冻结在线整数秒并单次结算，发送前失败时无损滚回当前在线桶。"""
        if self.sync is None or self.syncing or self.transitioning or self.closing:
            return
        interval_id = self.close_time_interval(local_only=False)
        if interval_id is not None:
            await self.synchronize(time_interval=interval_id, allow_rollback=True)
