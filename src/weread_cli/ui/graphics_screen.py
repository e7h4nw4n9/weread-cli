"""以整页图像显示 XHTML/CSS 排版结果。"""

import asyncio
import math
import sqlite3
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass, field, replace
from functools import partial
from time import monotonic
from typing import ClassVar, Literal

from textual import events
from textual.app import ComposeResult
from textual.await_complete import AwaitComplete
from textual.binding import BindingType
from textual.containers import Container
from textual.geometry import Size
from textual.screen import Screen
from textual.widgets import Static
from textual.worker import WorkType
from textual_image.widget import AutoImage, Image, SixelImage

from weread_cli.core.annotations import Annotation
from weread_cli.core.config import ReaderConfig, has_sufficient_viewport
from weread_cli.core.diagnostics import debug, failure, info, warning
from weread_cli.core.models import Chapter, ChapterDocument
from weread_cli.core.positions import ContentAnchor, PositionError, VisibleLine
from weread_cli.reading.annotation_navigator import AnnotationNavigator
from weread_cli.reading.navigation import ChapterTarget, JumpOrigin
from weread_cli.reading.reading_clock import ReadingClock
from weread_cli.reading.reading_resume import ResumePoint
from weread_cli.reading.source_positions import prepare_document
from weread_cli.reading.text_selection import (
    SelectionSnapshot,
    TextSelectionSession,
    build_selection_snapshot,
)
from weread_cli.rendering import graphics_render
from weread_cli.rendering.graphics_render import (
    RenderError,
    RenderSession,
    RenderWorker,
    RenderWorkerFactory,
)
from weread_cli.rendering.page_layout import (
    PageLayoutGeometry,
    resolve_page_layout,
    row_to_page_for_columns,
    spread_pages_for_index,
)
from weread_cli.rendering.session_render_cache import SessionRenderWorkspace
from weread_cli.storage.progress import ProgressStore
from weread_cli.sync.position_sync import PositionSync
from weread_cli.terminal.clipboard import ClipboardWriter, copy_to_clipboard
from weread_cli.terminal.terminal import TerminalCapabilities, refresh_terminal_capabilities
from weread_cli.ui.annotation_modal import AnnotationModal
from weread_cli.ui.catalogue import CatalogueScreen
from weread_cli.ui.command_hint import CommandHint
from weread_cli.ui.continuous_pages import ContinuousPages
from weread_cli.ui.help_screen import HelpScreen
from weread_cli.ui.keybindings import GRAPHICS_BINDINGS
from weread_cli.ui.loading import LoadingState
from weread_cli.ui.selection_input import SelectionInputController
from weread_cli.ui.session_recovery import ReadingReady
from weread_cli.ui.task_messages import MessageHost, report
from weread_cli.weread.chapter_protocol import ContentError
from weread_cli.weread.provider import ProviderError, WereadProvider
from weread_cli.weread.resources import ImageResources
from weread_cli.weread.web_reader import WebSessionExpired

REFLOW_DEBOUNCE_SECONDS = 0.12
SIZE_POLL_INTERVAL_SECONDS = 0.5


@dataclass(frozen=True)
class GraphicsSessionOptions:
    """图形书页的进度保存、续读落点、目录导航、同步与阅读计时配置。"""

    progress: ProgressStore | None = None
    resume: ResumePoint | None = None
    from_start: bool = False
    landing: Literal["start", "end"] = "start"
    chapters: Sequence[Chapter] | None = None
    sync: PositionSync | None = None
    record_start: bool = False
    reading_clock: ReadingClock | None = None
    load_notice: tuple[str, int] | None = None
    prefer_cache: bool = True
    reader_config: ReaderConfig = field(default_factory=ReaderConfig)
    has_book_layout_override: bool = False


@dataclass(frozen=True)
class GraphicsCallbacks:
    """图形书页向阅读控制器回传事件与状态的只读回调集合。"""

    reading_changed: Callable[[], None] | None = None
    reading_time_status: Callable[[], str] | None = None
    retry_sync: Callable[[], None] | None = None
    session_expired: Callable[[], None] | None = None
    catalogue_closed: Callable[[], None] | None = None
    reading_ready: Callable[[], None] | None = None
    write_clipboard: ClipboardWriter | None = None


@dataclass(frozen=True)
class GraphicsRenderOptions:
    """图形书页的渲染执行器、会话工作区与重排/轮询时序配置。"""

    worker: RenderWorker | None = None
    workspace: SessionRenderWorkspace | None = None
    worker_factory: RenderWorkerFactory | None = None
    reflow_debounce: float = REFLOW_DEBOUNCE_SECONDS
    size_poll_interval: float = SIZE_POLL_INTERVAL_SECONDS


class GraphicsScreen(Screen[ChapterTarget | Chapter | str | None]):
    """分页与栅格化在子进程执行，界面只读取已完成的页面图片。"""

    BINDINGS: ClassVar[list[BindingType]] = [*GRAPHICS_BINDINGS]
    DEFAULT_CSS = """
    GraphicsScreen #graphics-status { height: auto; padding: 0 1; }
    GraphicsScreen #graphics-error { height: auto; }
    GraphicsScreen #graphics-mode-status { height: 1; padding: 0 1; text-align: right; }
    GraphicsScreen #graphics-body {
        width: 100%; height: 1fr;
        /* Textual 的 Widget.layers 取最外层声明，需包含 #page-canvas 内部层且保持 loading 置顶。 */
        layers: page pages cursor hints loading;
    }
    GraphicsScreen #graphics-page {
        layer: page; width: 100%; height: 100%;
    }
    GraphicsScreen #graphics-loading {
        layer: loading; position: absolute; width: 100%; height: 100%;
        background: $background;
    }
    GraphicsScreen #debug-status {
        dock: bottom; height: auto; padding: 0 1;
        background: $surface; color: $text-muted;
    }
    """

    REFLOW_DEBOUNCE_SECONDS = REFLOW_DEBOUNCE_SECONDS
    SIZE_POLL_INTERVAL_SECONDS = SIZE_POLL_INTERVAL_SECONDS

    def __init__(
        self,
        provider: WereadProvider,
        document: ChapterDocument,
        capabilities: TerminalCapabilities,
        *,
        session: GraphicsSessionOptions | None = None,
        callbacks: GraphicsCallbacks | None = None,
        render: GraphicsRenderOptions | None = None,
    ) -> None:
        """provider/document 提供正文，capabilities 描述终端，session/callbacks/render 分别收口会话选项、控制器回调与渲染配置。"""
        super().__init__()
        session_opts = session or GraphicsSessionOptions()
        callback_opts = callbacks or GraphicsCallbacks()
        render_opts = render or GraphicsRenderOptions()
        self._reflow_debounce = render_opts.reflow_debounce
        self._size_poll_interval = render_opts.size_poll_interval
        self.landing = session_opts.landing
        self.prefer_cache = session_opts.prefer_cache
        self.reading_ready = callback_opts.reading_ready
        self._reading_ready_notified = False
        self._last_ready_viewport: tuple[int, int, float, float, float, str, str] | None = None
        self.chapter_requested = False
        self.displayed_frame: tuple[int, int, int] | None = None
        self.session_expired = callback_opts.session_expired
        self.catalogue_closed = callback_opts.catalogue_closed
        self.load_notice = session_opts.load_notice
        self.render_notice_scope: tuple[str, int] | None = None
        self.provider = provider
        self.document = document
        self.chapters = (
            list(session_opts.chapters) if session_opts.chapters is not None else [document.chapter]
        )
        self.capabilities = capabilities
        self.render_workspace = render_opts.workspace
        if render_opts.worker is not None:
            self.render_worker: RenderWorker = render_opts.worker
            self._owns_render_worker = False
        elif render_opts.workspace is not None:
            self.render_worker = render_opts.workspace.worker
            self._owns_render_worker = False
        else:
            self.render_worker = (
                render_opts.worker_factory()
                if render_opts.worker_factory is not None
                else graphics_render.create_render_worker()
            )
            self._owns_render_worker = True
        self.session = RenderSession(
            provider.cache_root.parent / "render",
            worker=self.render_worker,
            workspace=self.render_workspace,
        )
        self.pending: RenderSession | None = None
        self._pipeline_busy = False
        self._settled_event = asyncio.Event()
        self.prepared = prepare_document(document.source, document.format)
        self.resources: ImageResources | None = None
        self.stylesheet: str | None = None
        self.stylesheet_failed = False
        self.reader_config = session_opts.reader_config
        self.has_book_layout_override = session_opts.has_book_layout_override
        self._pending_layout_sync: Literal["none", "save", "reset"] = "none"
        self.font_scale = self.reader_config.font_scale
        self.line_height = self.reader_config.line_height
        self.letter_spacing_scale = self.reader_config.letter_spacing_scale
        self.rendered_settings = (self.font_scale, self.line_height, self.letter_spacing_scale)
        self.pages = ContinuousPages()
        self._blank_picture = Image()
        self.visible_lines: list[VisibleLine] = []
        self.visible_characters = 0
        self.has_displayed_content = False
        self.pending_scroll_anchor: ContentAnchor | None = None
        self.write_clipboard: ClipboardWriter = callback_opts.write_clipboard or copy_to_clipboard
        self.selection = TextSelectionSession()
        self._selection_paint_pending = False
        self.selection_input = SelectionInputController(
            self.set_timer, on_prefix_change=self._update_command_hint
        )
        self.target_page = 0
        self.current_page = 0
        self.reading_anchor: ContentAnchor | None = None
        self.progress = session_opts.progress
        self.sync = session_opts.sync
        self.reading_changed, self.retry_sync = (
            callback_opts.reading_changed,
            callback_opts.retry_sync,
        )
        self.reading_clock = session_opts.reading_clock
        self.reading_time_status = callback_opts.reading_time_status
        self.record_start = session_opts.record_start
        if session_opts.sync is not None:
            session_opts.sync.attach(document)
        resume = session_opts.resume
        self.resume_position = resume
        self.saved_progress = (
            session_opts.progress.load(
                document.book.account_id, document.book.book_id, document.chapter.uid
            )
            if session_opts.progress and not session_opts.from_start
            else None
        )
        # 仅在内存中规范化已匹配的旧版原始字节哈希记录，避免 rolled_back 回退或保存去重误用旧版本，不改写 SQLite。
        if self.saved_progress is not None:
            with suppress(PositionError):
                normalized_saved = self.prepared.normalize_anchor(self.saved_progress.anchor)
                if normalized_saved != self.saved_progress.anchor:
                    self.saved_progress = replace(self.saved_progress, anchor=normalized_saved)
        self.position_notice = resume.notice if resume else ""
        if resume is not None and resume.source == "cloud":
            self.reading_anchor = resume.anchor
        elif resume is not None or self.saved_progress is not None:
            if resume is not None:
                anchor = resume.anchor
            else:
                assert self.saved_progress is not None
                anchor = self.saved_progress.anchor
            try:
                anchor = self.prepared.normalize_anchor(anchor)
            except PositionError as error:
                failure(
                    "render.locate",
                    error,
                    book_id=document.book.book_id,
                    chapter_uid=document.chapter.uid,
                )
                self.position_notice += f"无法准确恢复本地位置：{error}旧记录已保留。"
            else:
                self.reading_anchor = anchor
                if not self.position_notice and self.saved_progress is not None:
                    self.position_notice = "已恢复本地阅读位置。"
        self.render_version = 0
        self.rendering = True
        self.closing = False
        self.ready = False
        self._rendered_viewport: tuple[Size, int, int] | None = None
        self.annotations = AnnotationNavigator()
        self._pending_jump_display = False
        self._pending_return_anchor: ContentAnchor | None = None

    @property
    def selection_active(self) -> bool:
        """当前是否处于光标定位态或可视选区态。"""
        return self.selection.active

    @property
    def hint_active(self) -> bool:
        """当前是否处于注释选取模式。"""
        return self.annotations.hint_active

    @property
    def hint_targets(self) -> dict[str, Annotation]:
        """当前视口注释角标映射。"""
        return self.annotations.hint_targets

    @property
    def hint_buffer(self) -> str:
        """当前双字符注释角标输入前缀。"""
        return self.annotations.hint_buffer

    @property
    def jump_stack(self) -> tuple[JumpOrigin, ...]:
        """当前章内注释跳转栈快照。"""
        return self.annotations.jump_stack

    def compose(self) -> ComposeResult:
        """生成顶部章节页码、书页/居中加载叠层、底部模式状态栏及调试状态栏。"""
        yield MessageHost()
        yield Static(self.document.chapter.title, id="graphics-status", markup=False)
        error = Static("", id="graphics-error", markup=False)
        error.display = False
        yield error
        with Container(id="graphics-body"):
            # 保持 #graphics-page 参与布局以获取真实 content_size，由顶层 #graphics-loading 遮罩等待过程。
            yield self.pages
            yield LoadingState("正在加载书页…", id="graphics-loading")
        yield Static("", id="graphics-mode-status", markup=False)
        debug_bar = Static("", id="debug-status", markup=False)
        debug_visible = (
            bool(getattr(self.app, "debug_mode", False)) and self.reading_time_status is not None
        )
        debug_bar.display = debug_visible
        yield debug_bar
        yield CommandHint(id="command-hint", bottom_inset=1 if debug_visible else 0)

    def on_mount(self) -> None:
        """等待首次布局完成，再测量可用阅读区域并启动首代次排版。"""
        self.set_interval(self._size_poll_interval, self.check_terminal_size)
        self.call_after_refresh(self._begin_initial_render)

    def _begin_initial_render(self) -> None:
        """首次布局刷新完成后启用尺寸重排监听并立即启动首代次排版，避免挂载初始 Resize 重复触发。"""
        if not self._can_render():
            return
        self.ready = True
        self._rendered_viewport = (
            self.size,
            self.capabilities.cell_width,
            self.capabilities.cell_height,
        )
        self.start_render()

    def _cancel_background_prerender(self) -> None:
        """前台交互或关闭书页时立即通知工作区取消低优先级后台预渲染。"""
        if self.render_workspace is not None:
            self.render_workspace.cancel_background()

    def is_idle_for_prerender(self) -> bool:
        """判断当前图形书页是否处于稳定可读且无渲染/翻页占用的空闲态，允许低优先级预渲染下一章。"""
        if (
            not self._can_render()
            or self.rendering
            or self._pipeline_busy
            or not self.has_displayed_content
        ):
            return False
        if not self.session.has_pdf or self.pages.viewport_busy or self.pages.user_scroll_pending:
            return False
        if self.pages.displayed_row != self.pages.target_row or self.app.screen is not self:
            return False
        return not (self.render_workspace is not None and self.render_workspace.foreground_busy)

    def _resolve_page_layout(
        self, area: Size, *, font_size: float | None = None
    ) -> PageLayoutGeometry:
        """按当前阅读区网格 area、单元格尺寸、像素字号与本地配置解析单/双页几何布局。"""
        return resolve_page_layout(
            viewport_cols=area.width,
            viewport_rows=area.height,
            cell_width=self.capabilities.cell_width,
            cell_height=self.capabilities.cell_height,
            font_size=self.font_size if font_size is None else font_size,
            margin_x=self.reader_config.margin_x,
            line_width=self.reader_config.line_width,
            page_layout=self.reader_config.page_layout,
        )

    def prerender_viewport(self) -> tuple[int, int, float, float, float, str, str] | None:
        """当前书页空闲且单页像素视口有效时，返回下一章预渲染所需的 (单页宽, 单页高, 字号, 行距, 字间距倍率, 前景色, 背景色)。"""
        if not self.is_idle_for_prerender():
            return None
        area = self.query_one("#graphics-page").content_size
        layout = self._resolve_page_layout(area)
        if not has_sufficient_viewport(
            layout.page_width,
            layout.page_height,
            margin_x=self.reader_config.margin_x,
            margin_y=self.reader_config.margin_y,
        ):
            return None
        return (
            layout.page_width,
            layout.page_height,
            self.font_size,
            self.line_height,
            self.letter_spacing_scale,
            self.capabilities.foreground,
            self.capabilities.background,
        )

    async def wait_until_settled(self) -> None:
        """若当前书页已完成首帧展示并正在归档临时 PDF，则等待本次归档收口后再判断空闲态。"""
        if self._pipeline_busy and not self.rendering and not self.closing:
            await self._settled_event.wait()

    def dismiss(self, result: ChapterTarget | Chapter | str | None = None) -> AwaitComplete:
        """回传 result 并主动关闭书页前立即标记 closing 并取消后台预渲染，避免卸载期竞态。"""
        self._cancel_background_prerender()
        if self.is_active:
            self.closing = True
            self._settled_event.set()
        return super().dismiss(result)

    def _can_render(self) -> bool:
        """返回当前书页与核心排版节点是否均仍存活且未进入关闭卸载阶段。"""
        if self.closing or not self.is_attached or not self.is_mounted or not self.app.is_running:
            return False
        return (
            self in self.app.screen_stack
            and bool(self.query("#graphics-page"))
            and bool(self.query("#graphics-loading"))
        )

    def on_resize(self, event: events.Resize) -> None:
        """收到 event 后先同步右下角命令提示位置，再核对视口是否实质变化并按需重排。"""
        for hint in self.query("#command-hint").results(CommandHint):
            hint.reposition()
        if not self.ready or not self._can_render():
            return
        capabilities = refresh_terminal_capabilities(event.size, event.pixel_size)
        next_capabilities = capabilities if capabilities is not None else self.capabilities
        viewport = (event.size, next_capabilities.cell_width, next_capabilities.cell_height)
        if viewport == self._rendered_viewport:
            return
        self.capabilities = next_capabilities
        self._rendered_viewport = viewport
        self.pages.release_images()
        self.start_render()

    def check_terminal_size(self) -> None:
        """检测跨屏等未改变字符网格的像素变化，只在单元格尺寸变化时重排。"""
        if not self._can_render():
            return
        capabilities = refresh_terminal_capabilities()
        if capabilities is not None and capabilities != self.capabilities:
            self.capabilities = capabilities
            if self.ready:
                self._rendered_viewport = (
                    self.size,
                    self.capabilities.cell_width,
                    self.capabilities.cell_height,
                )
            self.pages.release_images()
            self.start_render()

    def start_render(self) -> None:
        """在后台生成当前章节的 PDF 和首张图片。"""
        if not self._can_render():
            return
        self._cancel_background_prerender()
        self.exit_selection_mode(refresh_status=True)
        self.exit_hint_mode()
        if self.pages.user_scroll_pending and self.pending_scroll_anchor is None:
            lines = self.pages.lines_at(self.pages.target_row)
            if lines:
                self.pending_scroll_anchor = self.reading_anchor = lines[0].anchor
        self.displayed_frame = None
        if self.reading_clock is not None:
            self.reading_clock.pause("重排")
        self.render_version += 1
        self._pipeline_busy = True
        self._settled_event.clear()
        self.render_notice_scope = self.load_notice if not self.has_displayed_content else None
        self.pages.request_layout(self.render_version)
        self.rendering = True
        label = "正在重新排版…" if self.has_displayed_content else "正在加载书页…"
        for loading in self.query("#graphics-loading").results(LoadingState):
            loading.show(label)
        work: WorkType[None] = partial(
            self.render_chapter, self.reading_anchor, self.render_version
        )
        self.run_worker(work, group="graphics", exclusive=True)

    async def _prepare_chapter_assets(self, version: int) -> bool:
        """并发准备当前章的正文插图与原书样式，保持单边失败降级语义；过期或关闭时返回 False。"""
        images_task: asyncio.Task[ImageResources] | None = (
            asyncio.create_task(self.provider.get_images(self.document))
            if self.resources is None
            else None
        )
        stylesheet_task: asyncio.Task[str] | None = (
            asyncio.create_task(
                self.provider.get_stylesheet(self.document, prefer_cache=self.prefer_cache)
            )
            if self.stylesheet is None
            else None
        )
        tasks: list[asyncio.Task[object]] = [
            task for task in (images_task, stylesheet_task) if task is not None
        ]
        if not tasks:
            return version == self.render_version and self._can_render()
        try:
            await asyncio.gather(*tasks, return_exceptions=True)
        except BaseException:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        for task in tasks:
            if task.cancelled():
                raise asyncio.CancelledError()
            error = task.exception()
            if isinstance(error, BaseException) and not isinstance(error, Exception):
                raise error
        if version != self.render_version or not self._can_render():
            return False
        for task in tasks:
            error = task.exception()
            if isinstance(error, WebSessionExpired):
                raise error
        if images_task is not None:
            image_error = images_task.exception()
            if image_error is not None:
                raise image_error
            self.resources = images_task.result()
            if self.resources.missing:
                warning(
                    "render.images",
                    book_id=self.document.book.book_id,
                    chapter_uid=self.document.chapter.uid,
                    missing_count=len(self.resources.missing),
                    total_count=len(self.resources.paths) + len(self.resources.missing),
                )
                report(
                    self,
                    "render",
                    version,
                    f"{len(self.resources.missing)} 张图片不可用，继续排版…",
                    level="warning",
                )
        if stylesheet_task is not None:
            style_error = stylesheet_task.exception()
            if style_error is None:
                self.stylesheet = stylesheet_task.result()
            elif isinstance(style_error, ContentError):
                failure("render.stylesheet", style_error)
                self.stylesheet = ""
                self.stylesheet_failed = True
                report(self, "render", version, "原书样式暂不可用，采用默认排版…", level="warning")
            else:
                raise style_error
        return True

    async def render_chapter(self, anchor: ContentAnchor | None, version: int) -> None:
        """按 anchor 排版；首次进入章节免除防抖，重排时通过 version 与 120ms 防抖合并连续输入。"""
        pending: RenderSession | None = None
        previous: RenderSession | None = None
        try:
            if self.has_displayed_content or version > 1:
                await asyncio.sleep(self._reflow_debounce)
            if version != self.render_version or not self._can_render():
                return
            started = monotonic()
            area = self.query_one("#graphics-page").content_size
            font_scale, line_height, letter_spacing_scale = (
                self.font_scale,
                self.line_height,
                self.letter_spacing_scale,
            )
            font_size = self.font_size
            layout = self._resolve_page_layout(area, font_size=font_size)
            pending = RenderSession(
                self.provider.cache_root.parent / "render",
                worker=self.render_worker,
                workspace=self.render_workspace,
            )
            self.pending = pending
            if not await self._prepare_chapter_assets(version):
                return
            assert self.resources is not None and self.stylesheet is not None
            await pending.paginate(
                self.prepared,
                stylesheet=self.stylesheet,
                images=self.resources.paths,
                width=layout.page_width,
                height=layout.page_height,
                font_size=font_size,
                line_height=line_height,
                letter_spacing_scale=letter_spacing_scale,
                foreground=self.capabilities.foreground,
                background=self.capabilities.background,
                margin_y=self.reader_config.margin_y,
                margin_x=self.reader_config.margin_x,
                font_family=self.reader_config.font_family,
                target_anchor=anchor,
                landing=self.landing,
                cell_height=self.capabilities.cell_height,
                columns=layout.columns,
                book_id=self.document.book.book_id,
                chapter_uid=self.document.chapter.uid,
            )
            if version != self.render_version or not self._can_render():
                return
            assert pending.page_map is not None
            try:
                index = (
                    pending.page_map.locate(anchor)
                    if anchor is not None
                    else (pending.page_count - 1 if self.landing == "end" else 0)
                )
            except PositionError as error:
                if (
                    self.resume_position is not None
                    and self.resume_position.source == "cloud"
                    and not self.session.page_count
                ):
                    failure("render.locate", error)
                    self.dismiss(f"云端字符无法在书页准确定位：{error}")
                    return
                if self.session.page_count or self.saved_progress is None:
                    raise
                failure("render.locate", error)
                self.position_notice = f"无法准确恢复本地位置：{error}旧记录已保留，从章首显示。"
                index, anchor = 0, None
            # 单页与双页均按包含目标锚点的整页/整对开对齐，避免窗口缩放或非页首进度恢复时跨页错位。
            row = layout.page_to_row(index, page_rows=area.height)
            max_row = max(0, layout.spread_count(pending.page_count) - 1) * area.height
            row = max(0, min(row, max_row))
            paths = await self.pages.load_visible(pending, row, area.height, columns=layout.columns)
            if version != self.render_version or not self._can_render():
                return
            previous = self.session
            self.session = pending
            self.current_page = self.target_page = row_to_page_for_columns(
                row, area.height, pending.page_count, layout.columns
            )
            self.reading_anchor = (
                anchor if anchor is not None else pending.page_map.first_anchor(index)
            )
            resident = await self.pages.install(
                pending,
                area.height,
                self.capabilities.cell_height,
                version,
                row,
                paths,
                layout=layout,
                start_neighbors=False,
            )
            if version == self.render_version and self._can_render():
                for loading in self.query("#graphics-loading").results(LoadingState):
                    loading.hide()
                self.post_message(ReadingReady(self))
                current_viewport = (
                    layout.page_width,
                    layout.page_height,
                    font_size,
                    line_height,
                    letter_spacing_scale,
                    self.capabilities.foreground,
                    self.capabilities.background,
                )
                if self.reading_ready is not None and (
                    not self._reading_ready_notified
                    or current_viewport != self._last_ready_viewport
                ):
                    self._reading_ready_notified = True
                    self._last_ready_viewport = current_viewport
                    self.reading_ready()
                self.rendered_settings = font_scale, line_height, letter_spacing_scale
                self._commit_pending_layout_sync(font_scale, line_height, letter_spacing_scale)
                for error_bar in self.query("#graphics-error").results(Static):
                    error_bar.display = False
                self.update_status()
                has_warning = bool(self.resources.missing) or self.stylesheet_failed
                info(
                    "render.completed",
                    book_id=self.document.book.book_id,
                    chapter_uid=self.document.chapter.uid,
                    page_count=pending.page_count,
                    columns=layout.columns,
                    page_width=layout.page_width,
                    font_scale=font_scale,
                    line_height=line_height,
                    letter_spacing_scale=letter_spacing_scale,
                    cache_hit=pending.cache_hit,
                    elapsed_ms=round((monotonic() - started) * 1000),
                )
                if has_warning:
                    report(
                        self,
                        "render",
                        version,
                        "部分图片或原书样式不可用。",
                        finished=True,
                        level="warning",
                    )
                # 首帧已完整上屏：立刻释放旧会话并恢复交互；先归档完整临时 PDF 再补齐邻页，
                # 避免邻页任务被快速翻页取消时连带销毁尚未归档的内存文档。
                if previous is not None:
                    await previous.close()
                    previous = None
                if version != self.render_version or not self._can_render():
                    return
                if self.pending is pending:
                    self.pending = None
                self.rendering = False
                self.pages.activate()
                view_version = self.pages.view_version
                await self._archive_session_pdf(pending, version)
                if (
                    version == self.render_version
                    and self._can_render()
                    and pending is self.session
                    and view_version == self.pages.view_version
                ):
                    await self.pages.warm_neighbors(pending, resident, version, view_version)
        except WebSessionExpired as error:
            if version == self.render_version and self._can_render():
                for loading in self.query("#graphics-loading").results(LoadingState):
                    loading.hide()
                failure("render.session", error)
                report(self, "render", version, str(error), finished=True, level="error")
                if self.session_expired is not None:
                    self.session_expired()
        except (ContentError, ProviderError, RenderError, PositionError) as error:
            if version != self.render_version or not self._can_render():
                return
            for loading in self.query("#graphics-loading").results(LoadingState):
                loading.hide()
            failure("render", error)
            self._pending_layout_sync = "none"
            self.font_scale, self.line_height, self.letter_spacing_scale = self.rendered_settings
            report(self, "render", version, str(error), finished=True, level="error")
        finally:
            if previous is not None:
                await previous.close()
            if pending is not None and pending is not self.session:
                await pending.close()
            if self.pending is pending:
                self.pending = None
            if version == self.render_version:
                self._pipeline_busy = False
                self._settled_event.set()
                if self._can_render() and self.rendering:
                    self.rendering = False
                    self.pages.activate()

    async def _archive_session_pdf(self, session: RenderSession, version: int) -> None:
        """首帧上屏后在后台将当前已排版文档归档为会话临时 chapter.pdf，保障后续翻页稳定可用。"""
        if (
            not self._can_render()
            or version != self.render_version
            or session is not self.session
            or session.has_pdf
        ):
            return
        try:
            await session.export_pdf()
        except RenderError as error:
            if version == self.render_version and self._can_render() and session is self.session:
                failure("render.export_pdf", error)

    def update_status(self) -> None:
        """顶部显示当前章节与页码，底部模式栏显示交互模式与导航提示，--debug 模式下将阅读时长写入调试底栏。"""
        if self.closing or not self.is_attached or not self.is_mounted:
            return
        status = next(iter(self.query("#graphics-status").results(Static)), None)
        mode_bar = next(iter(self.query("#graphics-mode-status").results(Static)), None)
        debug_bar = next(iter(self.query("#debug-status").results(Static)), None)
        if status is None or mode_bar is None or debug_bar is None:
            return
        count = self.session.page_count
        if count:
            shown_pages = spread_pages_for_index(self.current_page, count, self.pages.page_columns)
            if len(shown_pages) > 1:
                page_label = f"第 {shown_pages[0] + 1}-{shown_pages[-1] + 1}/{count} 页"
            else:
                page_label = f"第 {self.current_page + 1}/{count} 页"
            text = f"{self.document.chapter.title} · {page_label}"
        else:
            text = self.document.chapter.title
        status.update(text)
        mode_text = self.selection.status_text() or self.annotations.status_text()
        mode_bar.update(mode_text)
        show_debug = (
            bool(getattr(self.app, "debug_mode", False)) and self.reading_time_status is not None
        )
        debug_bar.display = show_debug
        if show_debug and self.reading_time_status is not None:
            debug_bar.update(self.reading_time_status())

    def save_position(self, *, updated_at: float | None = None, reading_event: bool = True) -> None:
        """提交实际翻页位置；updated_at 保留云端原时间，reading_event 区分实际阅读与自动恢复。"""
        if self.progress is not None and self.reading_anchor is not None:
            try:
                if self.sync is not None and reading_event and updated_at is None:
                    self.saved_progress = self.sync.record(self.document, self.reading_anchor)
                    if self.reading_changed is not None:
                        self.reading_changed()
                else:
                    self.saved_progress = self.progress.save(
                        self.document, self.reading_anchor, updated_at=updated_at
                    )
            except sqlite3.Error as error:
                failure(
                    "progress.storage",
                    error,
                    book_id=self.document.book.book_id,
                    chapter_uid=self.document.chapter.uid,
                )
                self.notify(f"本地阅读位置保存失败：{error}", severity="error")

    def _layout_matches_default(
        self, font_scale: float, line_height: float, letter_spacing_scale: float
    ) -> bool:
        """判断给定排版三元组是否与当前本地整体配置完全一致。"""
        return (
            math.isclose(font_scale, self.reader_config.font_scale, abs_tol=1e-6)
            and math.isclose(line_height, self.reader_config.line_height, abs_tol=1e-6)
            and math.isclose(
                letter_spacing_scale, self.reader_config.letter_spacing_scale, abs_tol=1e-6
            )
        )

    def _save_book_layout_override(
        self, font_scale: float, line_height: float, letter_spacing_scale: float
    ) -> bool:
        """持久化当前账号下本书的单书排版覆写；遇 SQLite 错误降级提示不阻断阅读。"""
        if self.progress is None or not self.document.book.account_id:
            self.has_book_layout_override = True
            return True
        try:
            self.progress.save_book_layout(
                self.document.book.account_id,
                self.document.book.book_id,
                font_scale=font_scale,
                line_height=line_height,
                letter_spacing_scale=letter_spacing_scale,
            )
        except sqlite3.Error as error:
            failure("progress.book_layout.save", error, book_id=self.document.book.book_id)
            self.notify("本书排版保存失败，已仅在本次阅读生效。", severity="warning")
            return False
        self.has_book_layout_override = True
        return True

    def _clear_book_layout_override(self, *, notify_error: str) -> tuple[bool, bool]:
        """清除当前账号下本书的单书排版覆写，返回 (操作是否成功, 是否实际删掉记录)。"""
        if self.progress is None or not self.document.book.account_id:
            had_override = self.has_book_layout_override
            self.has_book_layout_override = False
            return True, had_override
        try:
            deleted = self.progress.delete_book_layout(
                self.document.book.account_id, self.document.book.book_id
            )
        except sqlite3.Error as error:
            failure("progress.book_layout.delete", error, book_id=self.document.book.book_id)
            self.notify(notify_error, severity="warning")
            return False, False
        self.has_book_layout_override = False
        return True, deleted

    def _commit_pending_layout_sync(
        self, font_scale: float, line_height: float, letter_spacing_scale: float
    ) -> None:
        """重排成功渲染后按挂起意图写入或清除单书排版覆写。"""
        mode = self._pending_layout_sync
        if mode == "none":
            return
        self._pending_layout_sync = "none"
        if mode == "save":
            if self._layout_matches_default(font_scale, line_height, letter_spacing_scale):
                self._clear_book_layout_override(
                    notify_error="本书排版状态更新失败，已仅在本次阅读生效。"
                )
            else:
                self._save_book_layout_override(font_scale, line_height, letter_spacing_scale)
            return
        ok, _ = self._clear_book_layout_override(
            notify_error="还原记录清除失败，已仅在本次阅读生效。"
        )
        if ok:
            self.notify("已还原为默认排版配置。")

    def reflow(self, *, layout_sync: Literal["none", "save", "reset"] = "none") -> bool:
        """沿用当前阅读锚点连续重排；layout_sync 非 none 时登记渲染成功后的持久化意图。"""
        page_map = self.session.page_map
        if page_map is None:
            return False
        anchor = self.reading_anchor
        if anchor is None:
            self.notify("当前页没有可定位的正文，无法保留位置。")
            return False
        if layout_sync != "none":
            self._pending_layout_sync = layout_sync
        if self.reading_clock is not None:
            self.reading_clock.activity()
        info(
            "reader.reflow",
            book_id=self.document.book.book_id,
            chapter_uid=self.document.chapter.uid,
            font_scale=self.font_scale,
            line_height=self.line_height,
            letter_spacing_scale=self.letter_spacing_scale,
        )
        self.start_render()
        return True

    @property
    def font_size(self) -> float:
        """按终端网格及本机视觉验收确认的0.9校准系数计算像素字号。"""
        return 1.8 * self.capabilities.cell_width * self.font_scale

    def action_font(self, offset: float) -> None:
        """按 offset 调整相对于终端网格的字号倍率。"""
        if self.session.page_map is None:
            self.notify("正在完成首次排版，请稍候。")
            return
        target = round(self.font_scale + offset, 1)
        if target <= 0:
            self.notify("字号倍率必须大于零。")
            return
        previous = self.font_scale
        self.font_scale = target
        if not self.reflow(layout_sync="save"):
            self.font_scale = previous

    def action_spacing(self, offset: float) -> None:
        """按 offset 调整正数行高倍数。"""
        if self.session.page_map is None:
            self.notify("正在完成首次排版，请稍候。")
            return
        target = round(self.line_height + offset, 1)
        if target <= 0:
            self.notify("行距必须大于零。")
            return
        previous = self.line_height
        self.line_height = target
        if not self.reflow(layout_sync="save"):
            self.line_height = previous

    def action_letter_spacing(self, offset: float) -> None:
        """按 offset 调整非负阅读字间距倍率。"""
        if self.session.page_map is None:
            self.notify("正在完成首次排版，请稍候。")
            return
        target = round(self.letter_spacing_scale + offset, 1)
        if target < 0:
            self.notify("字间距倍率不能小于零。")
            return
        previous = self.letter_spacing_scale
        self.letter_spacing_scale = target
        if not self.reflow(layout_sync="save"):
            self.letter_spacing_scale = previous

    def action_reset_layout(self) -> None:
        """按 Shift+R 清除本书排版覆写并还原为本地整体配置，不改写阅读更新时间。"""
        if self.session.page_map is None:
            self.notify("正在完成首次排版，请稍候。")
            return
        default_settings = (
            self.reader_config.font_scale,
            self.reader_config.line_height,
            self.reader_config.letter_spacing_scale,
        )
        if self._layout_matches_default(
            self.font_scale, self.line_height, self.letter_spacing_scale
        ) and self._layout_matches_default(*self.rendered_settings):
            if not self.has_book_layout_override:
                self._pending_layout_sync = "none"
                self.notify("当前已是默认排版配置。")
                return
            ok, _ = self._clear_book_layout_override(notify_error="还原记录清除失败，请稍后重试。")
            if not ok:
                return
            self._pending_layout_sync = "none"
            self.notify("已还原为默认排版配置。")
            return
        previous = (self.font_scale, self.line_height, self.letter_spacing_scale)
        self.font_scale, self.line_height, self.letter_spacing_scale = default_settings
        if not self.reflow(layout_sync="reset"):
            self.font_scale, self.line_height, self.letter_spacing_scale = previous

    @property
    def picture(self) -> AutoImage | SixelImage:
        """当前视口首个布局页的图像；加载或关闭后返回空图像。"""
        return self.pages.images.get(self.current_page, self._blank_picture)

    def on_continuous_pages_frame_changed(self, message: ContinuousPages.FrameChanged) -> None:
        """message 来自实际显示帧；只为用户改变的可见内容更新时间。"""
        try:
            if (
                self.closing
                or message.generation != self.pages.requested_generation
                or message.version != self.pages.view_version
            ):
                return
            debug(
                "reader.frame",
                book_id=self.document.book.book_id,
                chapter_uid=self.document.chapter.uid,
                page=message.page,
                row=message.row,
                remember=message.remember,
                rolled_back=message.rolled_back,
            )
            visible = self.pages.visible_pages(
                message.row, self.pages.page_rows, self.session.page_count
            )
            if visible and all(
                (picture := self.pages.images.get(index)) is not None and picture.image is not None
                for index in visible
            ):
                self.displayed_frame = (message.generation, message.version, message.row)
            self.current_page = message.page
            self.visible_lines = message.lines
            self.visible_characters = sum(line.nonblank_characters for line in message.lines)
            if self.reading_clock is not None:
                self.reading_clock.frame(
                    self.visible_characters,
                    bool(message.readable_images),
                    activity=message.remember,
                )
            anchor = message.lines[0].anchor if message.lines else None
            if anchor is None and message.readable_images and self.session.page_map is not None:
                image = message.readable_images[0]
                anchor = ContentAnchor(image.run_id, image.start, self.session.page_map.revision)
            if message.remember:
                # 滚轮与键盘滚动均退出选区及注释选取模式。
                self._pending_jump_display = False
                self._pending_return_anchor = None
                if self.selection_active:
                    self.exit_selection_mode(refresh_status=False)
                if self.hint_active:
                    self.exit_hint_mode(refresh_status=False)
            if message.rolled_back:
                self.pending_scroll_anchor = None
                self._pending_jump_display = False
                self._pending_return_anchor = None
                self.reading_anchor = self.saved_progress.anchor if self.saved_progress else anchor
            elif message.remember and not self.rendering and anchor is not None:
                self.reading_anchor = anchor
                self.position_notice = ""
                if self.saved_progress is None or self.saved_progress.anchor != anchor:
                    self.save_position()
                if message.row == self.pages.target_row:
                    self.pages.user_scroll_pending = False
                    self.pending_scroll_anchor = None
            elif (
                not message.remember
                and self._pending_jump_display
                and not self.rendering
                and (message.lines or message.readable_images)
            ):
                # 注释跳转或返回只更新重排基准锚点，不覆写持久化阅读进度或触发云端同步。
                if self._pending_return_anchor is not None:
                    self.reading_anchor = self._pending_return_anchor
                elif anchor is not None:
                    self.reading_anchor = anchor
                self._pending_jump_display = False
                self._pending_return_anchor = None
            elif (
                not message.remember
                and self.pending_scroll_anchor is not None
                and self.session.page_map is not None
                and self.session.page_map.line_for(self.pending_scroll_anchor) in message.lines
            ):
                # 用户刚滚动就重排：实际显示新图后才提交请求的字符，而非记录重排时间。
                if (
                    self.saved_progress is None
                    or self.saved_progress.anchor != self.pending_scroll_anchor
                ):
                    self.save_position()
                self.pages.user_scroll_pending = False
                self.pending_scroll_anchor = None
            if not self.has_displayed_content and (message.lines or message.readable_images):
                self.has_displayed_content = True
                self._record_last_opened()
                if self.reading_anchor is None:
                    self.reading_anchor = anchor
                if self.resume_position is not None and self.resume_position.source == "cloud":
                    self.save_position(updated_at=self.resume_position.updated_at or 0.0)
                elif self.saved_progress is None and self.resume_position is None:
                    self.save_position(reading_event=self.record_start)
            if not self.rendering:
                self.update_status()
        finally:
            if message.processed is not None:
                message.processed.set()

    def _record_last_opened(self) -> None:
        """首帧有效内容显示成功后写入本机最近打开记录；锁冲突仅记日志不阻断阅读。"""
        if self.progress is None:
            return
        try:
            self.progress.record_last_opened(
                self.document.book.account_id,
                self.document.book.book_id,
            )
        except sqlite3.Error as error:
            failure("progress.last_opened", error, book_id=self.document.book.book_id)

    def move_page(self, offset: int) -> None:
        """按 offset 翻页（双页模式按整对开翻动）；只有边界画面已显示且没有待显示目标时才切章。"""
        if self.chapter_requested:
            return
        if self.rendering or not self.pages.page_rows:
            self.notify("正在排版，请稍候。")
            return
        self._cancel_background_prerender()
        if self.selection_active:
            self.exit_selection_mode(refresh_status=False)
        columns = self.pages.page_columns
        total_spreads = self.pages.spread_count(self.session.page_count)
        target_spread = self.pages.target_row // self.pages.page_rows + offset
        if 0 <= target_spread < total_spreads:
            self.target_page = min(target_spread * columns, self.session.page_count - 1)
            self.pages.move(target_spread * self.pages.page_rows - self.pages.target_row)
        else:
            boundary = 0 if offset < 0 else max(0, total_spreads - 1) * self.pages.page_rows
            frame = (self.pages.requested_generation, self.pages.view_version, boundary)
            if (
                self.pages.target_row == self.pages.displayed_row == boundary
                and self.displayed_frame == frame
            ):
                index = self.chapters.index(self.document.chapter) + offset
                if 0 <= index < len(self.chapters):
                    # 先封锁本页输入，避免卸载前的连按重复请求切章。
                    self.chapter_requested = True
                    self.dismiss(
                        ChapterTarget(self.chapters[index], "end" if offset < 0 else "start")
                    )
                else:
                    self.notify("已到章节边界。")

    def action_next_page(self) -> None:
        """跳到下一布局页或下一对开。"""
        self.move_page(1)

    def action_previous_page(self) -> None:
        """跳到上一布局页或上一对开。"""
        self.move_page(-1)

    def action_line_down(self) -> None:
        """向下滚动一个终端行，按最终布局保存可见内容；双页模式下按整对开翻页。"""
        if not self.rendering:
            if self.pages.page_columns == 2:
                self.move_page(1)
                return
            self.pages.move(1)

    def action_line_up(self) -> None:
        """向上滚动一个终端行；双页模式下按整对开翻页。"""
        if not self.rendering:
            if self.pages.page_columns == 2:
                self.move_page(-1)
                return
            self.pages.move(-1)

    def action_catalogue(self) -> None:
        """目录初始定位当前章；首次排版未完成时不叠加弹窗，避免云端定位失败与弹窗冲突。"""
        if self.rendering and not self.session.page_count:
            self.notify("正在完成首次排版，请稍候。")
            return
        self.app.push_screen(
            CatalogueScreen(
                self.chapters,
                self.document.chapter.uid,
                activity=self.reading_clock.activity if self.reading_clock else None,
            ),
            self.chapter_selected,
        )

    def chapter_selected(self, chapter: Chapter | None) -> None:
        """chapter 为明确选择的目标；取消时通知控制器处理等待中的云端恢复。"""
        if chapter is not None:
            self.dismiss(chapter)
        elif self.catalogue_closed is not None:
            self.catalogue_closed()

    def change_chapter(self, offset: int) -> None:
        """按 offset 请求相邻章节，边界不关闭当前书页。"""
        index = self.chapters.index(self.document.chapter) + offset
        if 0 <= index < len(self.chapters):
            self.dismiss(self.chapters[index])
        else:
            self.notify("已到章节边界。")

    def action_previous_chapter(self) -> None:
        """请求上一章。"""
        self.change_chapter(-1)

    def action_next_chapter(self) -> None:
        """请求下一章。"""
        self.change_chapter(1)

    def action_sync(self) -> None:
        """请求控制器重试同步，不在图形页直接发送网络请求。"""
        if self.retry_sync is not None:
            self.retry_sync()
        else:
            self.notify("当前未启用云端同步。")

    def action_refresh_chapter(self) -> None:
        """请求控制器强制联网重新获取当前章节并保留阅读锚点。"""
        if self.chapter_requested:
            return
        self.chapter_requested = True
        self.dismiss("force-refresh")

    def action_help(self) -> None:
        """打开居中模块化帮助弹窗并将图形阅读模块置顶。"""
        self.app.push_screen(
            HelpScreen(
                current_module="graphics",
                activity=self.reading_clock.activity if self.reading_clock else None,
            ),
            self._modal_closed,
        )

    def _modal_closed(self, _: None) -> None:
        """模态弹窗关闭后通知控制器处理等待中的云端恢复。"""
        if self.catalogue_closed is not None:
            self.catalogue_closed()

    def recovery_anchor(self) -> ContentAnchor | None:
        """返回会话恢复或强制刷新应保留的阅读锚点；优先保留精确锚点，缺失时再回退至当前可见首行或首图。"""
        if self.reading_anchor is not None:
            return self.reading_anchor
        if self.has_displayed_content and self.pages.session is not None:
            return self._current_visible_anchor()
        return None

    def _current_visible_anchor(self) -> ContentAnchor | None:
        """返回当前显示视口顶部的精确阅读锚点，优先取首行正文，纯图页回退为首图锚点。"""
        if self.session.page_map is None or not self.pages.page_rows:
            return self.reading_anchor
        lines = self.pages.lines_at(self.pages.displayed_row)
        if lines:
            return lines[0].anchor
        images = self.pages.readable_images_at(self.pages.displayed_row)
        if images:
            return ContentAnchor(images[0].run_id, images[0].start, self.session.page_map.revision)
        return self.reading_anchor

    def _is_page_ready_for_overlay(self) -> bool:
        """判断当前书页是否已完成排版与首帧绘制，可安全叠加交互覆层。"""
        return not (
            self.rendering
            or self.session.page_map is None
            or not self.pages.page_rows
            or self.pages.displayed_row != self.pages.target_row
            or self.displayed_frame is None
        )

    def _build_selection_snapshot(self) -> SelectionSnapshot | None:
        """按当前可见屏切片构建不可变选区快照；单页模式下严格限定于当前 1 个布局页。"""
        if self.session.page_map is None:
            return None
        slices = self.pages.viewport_slices(self.pages.displayed_row)
        if self.pages.page_columns == 1:
            slices = [item for item in slices if item[0] == self.current_page]
        return build_selection_snapshot(self.prepared, self.session.page_map, slices)

    def _update_command_hint(self, text: str) -> None:
        """同步右下角按需命令前缀提示浮层的展示文本与显隐状态。"""
        if not self.is_mounted:
            return
        for hint in self.query("#command-hint").results(CommandHint):
            hint.set_prefix(text)

    def _paint_selection(self) -> None:
        """按当前选区状态在统一覆层上绘制反色块状光标、连续流式选区高亮与混合相对行号。"""
        if not self.selection.active or self.selection.snapshot is None:
            self.pages.selection_overlay.clear()
            return
        cursor = self.selection.cursor_glyph
        self.pages.show_selection(
            pages=self.selection.snapshot.pages,
            cursor=cursor,
            selected_glyphs=self.selection.selected_glyphs(),
            lines=self.selection.snapshot.lines,
            current_line_index=cursor.line_index if cursor is not None else None,
            font_size=self.font_size,
            foreground=self.capabilities.foreground,
            background=self.capabilities.background,
        )

    def _schedule_selection_paint(self) -> None:
        """在当前事件循环末尾合批连按移动事件，避免一帧内重复合成选区覆层位图。"""
        if not self.is_mounted:
            self._paint_selection()
            self.update_status()
            return
        if self._selection_paint_pending:
            return
        self._selection_paint_pending = True
        self.call_later(self._flush_selection_paint)

    def _flush_selection_paint(self) -> None:
        """执行合批后的选区覆层重绘与状态栏刷新；已退出或关闭时静默丢弃。"""
        if not self._selection_paint_pending:
            return
        self._selection_paint_pending = False
        if self.closing or not self.selection.active:
            return
        self._paint_selection()
        self.update_status()

    def exit_selection_mode(self, *, refresh_status: bool = True) -> None:
        """退出光标定位或可视选区模式、清空挂起前缀并彻底释放覆层位图。"""
        self._selection_paint_pending = False
        self.selection_input.reset()
        was_active = self.selection.exit()
        self.pages.selection_overlay.clear()
        if was_active and refresh_status:
            self.update_status()

    def _enter_selection(self, *, visual: bool) -> None:
        """进入光标定位态（visual=False）或从首字直接进入可视选区态（visual=True）。"""
        if not self._is_page_ready_for_overlay():
            self.notify("正在加载书页，请稍候。")
            return
        snapshot = self._build_selection_snapshot()
        if snapshot is None or not snapshot.glyphs:
            self.notify("当前页面没有可复制的正文。")
            return
        if self.hint_active:
            self.exit_hint_mode(refresh_status=False)
        self._selection_paint_pending = False
        if visual:
            self.selection.enter_visual(snapshot)
        else:
            self.selection.enter_cursor(snapshot)
        self._paint_selection()
        if self.reading_clock is not None:
            self.reading_clock.activity()
        self.update_status()

    def action_enter_cursor_mode(self) -> None:
        """按 v 进入光标定位态，默认落于当前可见屏首字（双页对开下为左页首字）。"""
        self._enter_selection(visual=False)

    def action_enter_visual_mode(self) -> None:
        """按 Ctrl+v 从当前可见屏首字直接进入可视选区态。"""
        self._enter_selection(visual=True)

    def _copy_text_and_exit(self, text: str) -> None:
        """将提取的纯文本 text 写入系统剪贴板；成功后提示已复制并退出回普通阅读态。"""
        result = self.write_clipboard(text)
        if result.ok:
            self._selection_paint_pending = False
            self.exit_selection_mode(refresh_status=True)
            self.notify("已复制至剪贴板")
        else:
            self.notify(result.error or "写入剪贴板失败。", severity="error")

    def _handle_selection_key(self, key: str, character: str | None = None) -> None:
        """处理光标定位态与可视选区态的全部 Vim 前缀、移动、三层 Esc 与复制按键。"""
        outcome = self.selection_input.handle_key(self.selection, key, character)
        if outcome.exited:
            self.exit_selection_mode(refresh_status=True)
            return
        if outcome.copy_text is not None:
            self._copy_text_and_exit(outcome.copy_text)
            return
        if self.reading_clock is not None:
            self.reading_clock.activity()
        if outcome.changed:
            self._schedule_selection_paint()

    def _paint_active_hints(self, targets: Sequence[tuple[str, Annotation]]) -> None:
        """进入选取模式时一次性在当前可见页按当前正文显示字号绘制全部注释角标。"""
        self.pages.show_hints(
            list(targets),
            font_size=self.font_size,
            foreground=self.capabilities.foreground,
            background=self.capabilities.background,
        )

    def exit_hint_mode(self, *, refresh_status: bool = True) -> None:
        """退出注释选取模式并释放角标覆盖层，refresh_status 控制是否立即更新顶部状态行。"""
        was_active = self.annotations.exit_hint_mode()
        self.pages.hint_overlay.clear()
        if was_active and refresh_status:
            self.update_status()

    def action_select_annotation(self) -> None:
        """按 c 进入注释选取模式，在当前视口内为有效可交互注释绘制角标。"""
        if not self._is_page_ready_for_overlay():
            self.notify("正在加载书页，请稍候。")
            return
        exited_selection = self.selection_active
        if exited_selection:
            self.exit_selection_mode(refresh_status=False)
        if self.hint_active:
            return
        assert self.session.page_map is not None
        visible = self.pages.annotations_at(self.pages.displayed_row)
        visible_page_indices = set(
            self.pages.visible_pages(
                self.pages.displayed_row, self.pages.page_rows, self.session.page_count
            )
        )
        has_cross_chapter = bool(
            visible_page_indices.intersection(self.session.page_map.cross_chapter_pages)
        )
        debug(
            "annotations.select",
            book_id=self.document.book.book_id,
            chapter_uid=self.document.chapter.uid,
            page=self.current_page,
            visible_count=len(visible),
            popup_count=sum(1 for item in visible if item.kind == "popup"),
            jump_count=sum(1 for item in visible if item.kind == "jump"),
            has_cross_chapter=has_cross_chapter,
        )
        result = self.annotations.enter_hint_mode(visible, has_cross_chapter=has_cross_chapter)
        if not result.entered:
            if exited_selection:
                self.update_status()
            if result.notice:
                self.notify(result.notice)
            return
        self._paint_active_hints(result.targets)
        if self.reading_clock is not None:
            self.reading_clock.activity()
        self.update_status()

    def _dispatch_jump(
        self, target_row: int, *, return_anchor: ContentAnchor | None = None
    ) -> None:
        """跳转到 target_row 并同步状态栏，return_anchor 保留返回时的重排基准锚点。"""
        self._cancel_background_prerender()
        if self.selection_active:
            self.exit_selection_mode(refresh_status=False)
        self.displayed_frame = None
        self._pending_jump_display = True
        self._pending_return_anchor = return_anchor
        self.pages.jump_to_row(target_row)
        self.update_status()

    def _activate_annotation(self, annotation: Annotation) -> None:
        """按 annotation 类型触发弹窗查看或章内锚点跳转。"""
        if self.reading_clock is not None:
            self.reading_clock.activity()
        if annotation.kind == "popup":
            popup_annotations = [
                item
                for item in self.pages.annotations_at(self.pages.displayed_row)
                if item.kind == "popup"
            ]
            try:
                current_index = popup_annotations.index(annotation)
                popup_texts = [item.text for item in popup_annotations]
            except ValueError:
                current_index = 0
                popup_texts = [annotation.text]
            self.app.push_screen(
                AnnotationModal(
                    annotation.text,
                    items=popup_texts,
                    index=current_index,
                    activity=self.reading_clock.activity if self.reading_clock else None,
                ),
                self._modal_closed,
            )
            return
        result = self.annotations.activate_jump(
            annotation,
            origin_anchor=self._current_visible_anchor(),
            displayed_row=self.pages.displayed_row,
            generation=self.pages.generation,
            page_rows=self.pages.page_rows,
            cell_height=self.capabilities.cell_height,
            columns=self.pages.page_columns,
        )
        if result.target_row is None:
            if result.notice:
                self.notify(result.notice)
            return
        self._dispatch_jump(result.target_row)

    def action_jump_back(self) -> None:
        """从章内注释跳转栈逐级返回原位置，支持重排后按精确锚点恢复且不覆写阅读进度。"""
        if self.rendering or self.session.page_map is None or not self.pages.page_rows:
            self.notify("正在排版，请稍候。")
            return
        had_stack = bool(self.annotations.jump_stack)
        result = self.annotations.jump_back(
            current_generation=self.pages.generation,
            page_map=self.session.page_map,
            page_rows=self.pages.page_rows,
            cell_height=self.capabilities.cell_height,
            columns=self.pages.page_columns,
        )
        if had_stack and self.reading_clock is not None:
            self.reading_clock.activity()
        if result.error is not None:
            failure(
                "annotation.jump_back",
                result.error,
                book_id=self.document.book.book_id,
                chapter_uid=self.document.chapter.uid,
            )
        if result.target_row is None:
            if result.notice:
                self.notify(result.notice)
            if had_stack:
                self.update_status()
            return
        self._dispatch_jump(result.target_row, return_anchor=result.return_anchor)

    def on_key(self, event: events.Key) -> None:
        """光标定位/可视选区态与注释选取模式激活时全权拦截按键，防止误触发翻页、切章或退出。"""
        if self.selection_active:
            event.stop()
            event.prevent_default()
            self._handle_selection_key(event.key, event.character)
            return
        result = self.annotations.handle_key(event.key, event.character)
        if not result.handled:
            return
        event.stop()
        event.prevent_default()
        if result.exited:
            self.pages.hint_overlay.clear()
            self.update_status()
            if result.selected is not None:
                self._activate_annotation(result.selected)
        elif result.buffer_changed:
            # 双字母模式首按仅更新顶部状态行前缀回显，避免删图重传造成整页闪烁。
            self.update_status()

    def action_back(self) -> None:
        """关闭书页，由调用者返回书架。"""
        self.dismiss(None)

    async def on_unmount(self) -> None:
        """清理终端图像、原生子进程及当前会话的临时文件。"""
        self._cancel_background_prerender()
        self.exit_selection_mode(refresh_status=False)
        self.pages.hint_overlay.clear()
        self.annotations.reset()
        if self.reading_clock is not None:
            self.reading_clock.pause("加载")
        self.closing = True
        self._pipeline_busy = False
        self._settled_event.set()
        report(self, "render", self.render_version, "", cancelled=True)
        self.render_version += 1
        self.workers.cancel_group(self, "graphics")
        self.pages.close()
        if self.pending is not None:
            await self.pending.close()
        await self.session.close()
        if self._owns_render_worker:
            await self.render_worker.close()
