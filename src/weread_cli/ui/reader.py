"""图形阅读的加载与续读控制；同步与有效阅读时长状态机委托 ReadingSessionCoordinator。"""

import sqlite3
from collections.abc import Callable, Coroutine
from dataclasses import replace
from functools import partial
from time import monotonic_ns
from typing import ClassVar
from uuid import uuid4

from textual.app import App, ComposeResult
from textual.binding import BindingType
from textual.screen import Screen
from textual.timer import Timer
from textual.widgets import Static

from weread_cli.account.account import AccountService
from weread_cli.core.config import ReaderConfig
from weread_cli.core.diagnostics import failure, info, warning
from weread_cli.core.models import Book, Chapter, ChapterDocument
from weread_cli.core.positions import ContentAnchor, PositionError
from weread_cli.reading.navigation import ChapterTarget
from weread_cli.reading.reading_clock import ReadingClock
from weread_cli.reading.reading_resume import ResumePlan, ResumePoint, load_resume
from weread_cli.reading.session_coordinator import (
    ReadingSessionCoordinator,
    SessionCallbacks,
    SyncNoticeEvent,
    SyncTaskEvent,
)
from weread_cli.reading.source_positions import prepare_document
from weread_cli.rendering.graphics_render import RenderWorkerFactory
from weread_cli.rendering.session_render_cache import SessionRenderWorkspace
from weread_cli.storage.progress import ProgressStore
from weread_cli.sync.exit_queue import BookExitSyncQueue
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
from weread_cli.ui.keybindings import LOADING_BINDINGS
from weread_cli.ui.loading import LoadingState
from weread_cli.ui.session_recovery import SessionExpired
from weread_cli.ui.sync_notice import SyncNotice
from weread_cli.ui.task_messages import MessageHost, report
from weread_cli.weread.chapter_protocol import ContentError
from weread_cli.weread.provider import ProviderError, WereadProvider
from weread_cli.weread.web_reader import WebSessionExpired


class ReaderScreen(Screen[None]):
    """加载页只显示进度或错误，正文一律交给图形书页，同步与时长记账委托协调器。"""

    BINDINGS: ClassVar[list[BindingType]] = [*LOADING_BINDINGS]
    PREFETCH_DELAY_SECONDS = 0.8
    TICK_INTERVAL_SECONDS = 1.0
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
        reader_config: ReaderConfig | None = None,
    ) -> None:
        """初始化阅读加载宿主与无界面会话协调器；可选参数支持渲染、防抖、时钟与本地整体排版配置注入。"""
        super().__init__()
        self.provider, self.account, self.book = provider, account, book
        self._render_worker_factory = render_worker_factory
        self._prefetch_delay = prefetch_delay
        self._tick_interval = tick_interval
        self.reader_config = reader_config if reader_config is not None else ReaderConfig()
        self.chapter_target = ChapterTarget(chapter)
        self.chapter = chapter
        self.chapters = chapters if chapters is not None else [chapter]
        self.progress = progress
        self.resume_plan = resume_plan
        self.recovery_point: ResumePoint | None = None
        self.recovery_settings, self.has_book_layout_override = self._resolve_initial_layout()
        self.load_notice = load_notice
        self.load_version = 0
        self.prefetch_timer: Timer | None = None
        self.loading = False
        self._host_app: App[object] | None = None
        self.record_start = resume_plan is None
        self.graphic_screen: GraphicsScreen | None = None
        self._render_workspace: SessionRenderWorkspace | None = None
        self.coordinator = ReadingSessionCoordinator(
            provider,
            account,
            book,
            progress,
            clock=clock,
            recover_time=recover_time,
            owns_provider=owns_provider,
            callbacks=SessionCallbacks(
                on_sync_task=self._handle_sync_task,
                on_sync_notice=self._handle_sync_notice,
                on_storage_error=self._handle_storage_error,
                on_cloud_takeover=self.apply_cloud_resume,
                on_status_changed=self._refresh_debug_bar,
                get_current_anchor=self._current_graphic_anchor,
                is_attached=lambda: self.is_attached,
                schedule_task=self._schedule_sync_worker,
            ),
        )

    def _resolve_initial_layout(self) -> tuple[tuple[float, float, float], bool]:
        """按 单书排版覆写 > 本地整体配置 解析本书初始排版三元组及是否存在单书覆写。"""
        if self.progress is not None and self.book.account_id:
            try:
                saved = self.progress.book_layout(self.book.account_id, self.book.book_id)
            except sqlite3.Error as error:
                failure("progress.book_layout.load", error, book_id=self.book.book_id)
                saved = None
            if saved is not None:
                return (saved.font_scale, saved.line_height, saved.letter_spacing_scale), True
        return (
            self.reader_config.font_scale,
            self.reader_config.line_height,
            self.reader_config.letter_spacing_scale,
        ), False

    def _snapshot_graphic_layout(self, graphic: GraphicsScreen) -> None:
        """从活跃图形书页同步当前排版三元组与单书覆写状态，供切章与重载复用。"""
        self.recovery_settings = (
            graphic.font_scale,
            graphic.line_height,
            graphic.letter_spacing_scale,
        )
        self.has_book_layout_override = graphic.has_book_layout_override

    @property
    def document(self) -> ChapterDocument | None:
        """返回协调器当前持有的活跃章节正文。"""
        return self.coordinator.document

    @document.setter
    def document(self, value: ChapterDocument | None) -> None:
        """通过协调器统一切换当前活跃正文，确保在线与离线时长记账口径一致。"""
        self.coordinator.set_document(value)

    @property
    def closing(self) -> bool:
        """返回阅读会话是否已进入关闭收口态。"""
        return self.coordinator.closing

    @property
    def transitioning(self) -> bool:
        """返回阅读会话是否处于离书或切换过渡态。"""
        return self.coordinator.transitioning

    @property
    def sync(self) -> PositionSync | None:
        """返回当前书籍的位置与时长同步器。"""
        return self.coordinator.sync

    @property
    def reading_clock(self) -> ReadingClock:
        """返回当前书籍的有效阅读单调计时器。"""
        return self.coordinator.reading_clock

    @reading_clock.setter
    def reading_clock(self, value: ReadingClock) -> None:
        """替换有效阅读计时器并同步检查点时间基准。"""
        self.coordinator.reading_clock = value
        self.coordinator.time_saved_at = value.last

    @property
    def time_interval(self) -> str:
        """返回当前在线或离线桶的活跃时长区间标识。"""
        return self.coordinator.time_interval

    @property
    def pending_cloud_resume(self) -> ResumePlan | None:
        """返回目录遮挡期间暂存的云端接管目标。"""
        return self.coordinator.pending_cloud_resume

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
        """幂等停止预热任务并销毁当前阅读会话的渲染工作区与未移交的自有连接池。"""
        self.workers.cancel_group(self, "render-warmup")
        workspace = self._render_workspace
        if workspace is not None:
            await workspace.close()
        owned_provider = self.coordinator.take_owned_provider()
        if owned_provider is not None:
            await owned_provider.aclose()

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

    def _current_graphic_anchor(self) -> ContentAnchor | None:
        """返回当前图形书页的阅读锚点，未挂载时返回 None。"""
        graphic = self.graphic_screen
        return graphic.reading_anchor if graphic is not None else None

    def _refresh_debug_bar(self) -> None:
        """若当前图形页已挂载且未关闭，同步刷新其底部调试栏展示。"""
        graphic = self.graphic_screen
        if isinstance(graphic, GraphicsScreen) and graphic.is_attached and not graphic.closing:
            graphic.update_status()

    def _handle_sync_task(self, event: SyncTaskEvent) -> None:
        """将协调器的同步任务浮层事件转发到统一 TaskNotice 通道。"""
        report(
            self,
            "sync",
            event.version,
            event.text,
            finished=event.finished,
            level=event.level,
            cancelled=event.cancelled,
        )

    def _handle_sync_notice(self, event: SyncNoticeEvent) -> None:
        """将协调器的后台同步结果转发给宿主应用的 SyncNotice 统一去重通知。"""
        host = self._resolve_host_app()
        if host is None or not host.is_running:
            return
        host.post_message(
            SyncNotice(
                event.account_id,
                event.book_id,
                event.text,
                event.level,
                event.manual,
                auth_expired=event.auth_expired,
            )
        )

    def _handle_storage_error(self, message: str) -> None:
        """向用户提示本地阅读记录存储异常。"""
        self.notify(message, severity="error")

    def _schedule_sync_worker(self, coro: Coroutine[object, object, None], group: str) -> None:
        """在应用级调度同步后台 worker，避免弹出阅读页时意外打断在途回传。"""
        self._resolve_host_app()
        self.app.run_worker(coro, group=group, exit_on_error=False)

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
        (
            width,
            height,
            font_size,
            line_height,
            letter_spacing_scale,
            foreground,
            background,
        ) = viewport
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
            background=background,
            margin_y=self.reader_config.margin_y,
            margin_x=self.reader_config.margin_x,
            font_family=self.reader_config.font_family,
        )

    def start_load(
        self, *, force_refresh: bool = False, loading_message: str | None = None
    ) -> None:
        """按 force_refresh 与可选 loading_message 启动当前章节加载，取消旧请求及挂起预取；强刷时失效当前章会话渲染缓存。"""
        self.cancel_prefetch()
        if force_refresh and self._render_workspace is not None:
            self._render_workspace.invalidate_chapter(self.book.book_id, self.chapter.uid)
        self.coordinator.begin_load()
        self.load_version += 1
        if self.load_version > 1 or self.load_notice is None:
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
            self.coordinator.set_document(document)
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
                    sync=self.coordinator.sync,
                    record_start=self.record_start,
                    reading_clock=self.coordinator.reading_clock,
                    load_notice=self.load_notice,
                    prefer_cache=prefer_cache,
                    reader_config=self.reader_config,
                    has_book_layout_override=self.has_book_layout_override,
                ),
                callbacks=GraphicsCallbacks(
                    reading_changed=self.coordinator.reading_changed,
                    reading_time_status=self.coordinator.reading_time_status,
                    retry_sync=self.coordinator.retry_sync,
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
            self.graphic_screen.rendered_settings = self.recovery_settings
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
                self._snapshot_graphic_layout(self.graphic_screen)
            self.chapter_selected(reason.chapter, target=reason)
            return
        if isinstance(reason, Chapter):
            if self.graphic_screen is not None:
                self._snapshot_graphic_layout(self.graphic_screen)
            self.chapter_selected(reason)
            return
        if reason == "force-refresh":
            self.cancel_prefetch()
            graphic = self.graphic_screen
            if graphic is not None:
                self._snapshot_graphic_layout(graphic)
                anchor = graphic.recovery_anchor()
                if anchor is not None:
                    stamp = graphic.saved_progress.updated_at if graphic.saved_progress else None
                    self.recovery_point = ResumePoint(anchor, stamp, "local", "")
            self.resume_plan = None
            self.record_start = False
            self.coordinator.flush_reading_time()
            self.graphic_screen = None
            self.start_load(force_refresh=True)
            return
        if reason == "sync-cloud":
            self.coordinator.close_time_interval()
            self.graphic_screen = None
            self.start_load(loading_message="正在切换章节…")
            return
        if reason is None:
            self.cancel_prefetch()
            self.show_loading("正在返回书架…")
            self.run_worker(self.leave_book(), group="leave")
            return
        fallback = self.resume_plan.local_fallback(reason) if self.resume_plan else None
        self.coordinator.close_time_interval()
        self.graphic_screen = None
        if fallback is not None:
            self.resume_plan = fallback
            self.start_load(loading_message="正在切换章节…")
        else:
            self.coordinator.set_document(None)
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
        if chapter is not None and self.coordinator.close_task is None and not self.closing:
            self.cancel_prefetch()
            self.coordinator.begin_chapter_change()
            chosen = target or ChapterTarget(chapter)
            info(
                "reader.chapter_change",
                book_id=self.book.book_id,
                chapter_uid=chosen.chapter.uid,
                landing=chosen.landing,
            )
            self.chapter_target = chosen
            self.recovery_point = None
            self.chapter = chosen.chapter
            self.record_start = True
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

    def retry_sync(self) -> None:
        """委托协调器执行按 s 手动合并回传。"""
        self.coordinator.retry_sync()

    async def synchronize(
        self,
        *,
        manual: bool = False,
        time_interval: str | None = None,
        allow_rollback: bool = False,
        include_online_time: bool = False,
    ) -> None:
        """委托协调器执行单次同步结算。"""
        await self.coordinator.synchronize(
            manual=manual,
            time_interval=time_interval,
            allow_rollback=allow_rollback,
            include_online_time=include_online_time,
        )

    def apply_cloud_resume(self) -> None:
        """仅在原书页重新可见时消费待恢复目标；目录取消会调用此方法。"""
        graphic = self.graphic_screen
        if (
            self.coordinator.pending_cloud_resume is None
            or self.closing
            or graphic is None
            or not graphic.is_attached
            or graphic.closing
            or self.app.screen is not graphic
        ):
            return
        self.resume_plan = self.coordinator.consume_cloud_resume()
        self.recovery_point = None
        self._snapshot_graphic_layout(graphic)
        graphic.dismiss("sync-cloud")

    async def close_reader(self, *, local_only: bool = False, close_workspace: bool = True) -> None:
        """冻结当前正文一次；local_only 用于主动登出及会话失效，close_workspace 控制是否同步等待渲染工作区销毁。"""
        already_closing = self.coordinator.closing
        if not already_closing:
            self.cancel_prefetch()
            self.workers.cancel_group(self, "chapter")
            self.workers.cancel_group(self, "render-warmup")
        await self.coordinator.close(
            local_only=local_only,
            exit_queue=None if local_only else self._exit_sync_queue(),
        )
        if not already_closing:
            self.load_version += 1
        if close_workspace:
            await self._close_render_workspace()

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
        self.coordinator.finalize_unmount()
        report(self, "chapter", self.load_version, "", cancelled=True)
        self.load_version += 1
        await self._close_render_workspace()

    def flush_reading_time(self, *, local_only: bool = False) -> bool:
        """委托协调器保存当前在线与离线活跃桶检查点。"""
        return self.coordinator.flush_reading_time(local_only=local_only)

    def tick_reading_time(self) -> None:
        """委托协调器推进单调计时、周期落盘与满 60 秒自动上报。"""
        self.coordinator.tick()

    def reading_time_status(self) -> str:
        """委托协调器返回内存缓存汇总的阅读时长状态文案。"""
        return self.coordinator.reading_time_status()
