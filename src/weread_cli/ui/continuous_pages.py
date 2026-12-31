"""连续书页视口：只挂载可见页及其邻页，空白画布保留整章滚动范围。"""

import asyncio
from collections.abc import Sequence
from functools import partial
from pathlib import Path

from textual import events
from textual.app import ComposeResult
from textual.containers import Vertical, VerticalScroll
from textual.message import Message
from textual.worker import WorkType
from textual_image._terminal import get_cell_size
from textual_image.widget import AutoImage, Image, SixelImage

from weread_cli.core.annotations import Annotation
from weread_cli.core.diagnostics import failure, warning
from weread_cli.core.positions import PageSpan, VisibleLine
from weread_cli.reading.text_selection import SelectionGlyph, SelectionLine
from weread_cli.rendering.graphics_render import RenderError, RenderSession
from weread_cli.rendering.page_layout import (
    LayoutColumns,
    PageLayoutGeometry,
    row_to_page_for_columns,
    spread_count_for_columns,
    visible_pages_for_columns,
)
from weread_cli.rendering.terminal_image import prepare_sixel
from weread_cli.terminal.terminal import terminal_capabilities
from weread_cli.ui.annotation_overlay import AnnotationOverlay
from weread_cli.ui.selection_overlay import (
    SELECTION_HIGHLIGHT_ALPHA,
    PageSelectionRender,
    SelectionOverlay,
)


class ContinuousPages(VerticalScroll, inherit_bindings=False):
    """布局单位是终端行；PNG 与原生行坐标都采用实际 CSS 像素。"""

    DEFAULT_CSS = """
    ContinuousPages { height: 1fr; width: 100%; overflow-y: scroll; scrollbar-size-vertical: 0; }
    ContinuousPages #page-canvas { width: 100%; layers: pages cursor hints; }
    ContinuousPages .book-page { layer: pages; }
    ContinuousPages .selection-layer { layer: cursor; }
    ContinuousPages .annotation-hint-layer { layer: hints; }
    ContinuousPages Image { position: absolute; }
    """

    class FrameChanged(Message):
        """已显示的一帧；remember 只对用户滚动为真，重排/恢复不刷新阅读时间。"""

        def __init__(
            self,
            generation: int,
            version: int,
            page: int,
            row: int,
            lines: list[VisibleLine],
            remember: bool,
            rolled_back: bool = False,
            processed: asyncio.Event | None = None,
            readable_images: list[PageSpan] | None = None,
        ) -> None:
            """generation/version 隔离布局与视口，page/row 标识画面，lines/readable_images 为可读内容，processed 确认首帧处理。"""
            super().__init__()
            self.generation, self.version, self.page, self.row = generation, version, page, row
            self.lines, self.remember, self.rolled_back = lines, remember, rolled_back
            self.processed = processed
            self.readable_images = readable_images or []

    def __init__(self) -> None:
        """初始化空视口，不提前分配整章图像。"""
        super().__init__(id="graphics-page")
        self.images: dict[int, AutoImage | SixelImage] = {}
        self.selection_overlay = SelectionOverlay()
        self.hint_overlay = AnnotationOverlay()
        self.session: RenderSession | None = None
        self.page_geometry = PageLayoutGeometry(1, 0, 0, 0, 0, 0)
        self.page_rows = 0
        self.cell_height = 0
        self.target_row = 0
        self.displayed_row = 0
        self.generation = 0
        self.requested_generation = 0
        self.view_version = 0
        self.tracking = False
        self.user_scroll_pending = False
        self.user_scrolling = False
        self.viewport_busy = False

    def compose(self) -> ComposeResult:
        """固定高度画布代表整章，实际图像以绝对位置按需挂载。"""
        yield Vertical(*self.selection_overlay.slots, *self.hint_overlay.slots, id="page-canvas")

    def request_layout(self, generation: int) -> None:
        """generation 标记新排版；取消旧视口请求，但保留旧书页供失败时继续阅读。"""
        self.requested_generation = generation
        self.view_version += 1
        self.tracking = False
        self.disabled = True
        self.workers.cancel_group(self, "viewport")

    def activate(self) -> None:
        """排版完成或失败后使用实际保留的布局恢复操作。"""
        retry_scroll = self.requested_generation != self.generation and self.user_scroll_pending
        self.requested_generation = self.generation
        self.tracking = True
        self.disabled = False
        if self.session is not None:
            if retry_scroll:
                self.view_version += 1
                work: WorkType[None] = partial(self.show_row, self.target_row, self.view_version)
                self.run_worker(work, group="viewport", exclusive=True)
            else:
                self.frame(self.scroll_offset.y, False)

    @property
    def page_columns(self) -> LayoutColumns:
        """当前生效的每屏栏数（1 为单栏，2 为双页对开）。"""
        return self.page_geometry.columns

    @property
    def page_cols(self) -> int:
        """当前单张逻辑书页占用的终端列数。"""
        return (
            self.page_geometry.page_cols
            if self.page_geometry.page_cols > 0
            else self.content_size.width
        )

    def spread_count(self, count: int) -> int:
        """返回逻辑总页数 count 在当前布局下的对开总数。"""
        return spread_count_for_columns(count, self.page_columns)

    def page_offset(self, index: int) -> tuple[int, int]:
        """返回逻辑页 index 在虚拟画布中的 (列偏移, 行偏移)。"""
        return self.page_geometry.page_offset(index, self.page_rows)

    def visible_pages(
        self, row: int, page_rows: int, count: int, *, columns: int | None = None
    ) -> range:
        """按 row/page_rows/count 与可选栏数 columns 返回真正与视口相交的逻辑页，不预先栅格化整章。"""
        active_columns = self.page_columns if columns is None else columns
        return visible_pages_for_columns(
            row, page_rows, self.content_size.height, count, active_columns
        )

    async def load_visible(
        self,
        session: RenderSession,
        row: int,
        page_rows: int,
        *,
        columns: int | None = None,
    ) -> dict[int, Path]:
        """先验证 session 中 row 处可见页全部可用，失败时不替换原布局。"""
        return {
            index: await session.page(index)
            for index in self.visible_pages(row, page_rows, session.page_count, columns=columns)
        }

    async def mount_window(self, row: int, paths: dict[int, Path]) -> range:
        """按 row 和已生成的 paths 更新可见/邻页窗口，离开窗口即释放协议图像。"""
        assert self.session is not None
        visible = self.visible_pages(row, self.page_rows, self.session.page_count)
        resident = range(
            max(0, visible.start - self.page_columns),
            min(self.session.page_count, visible.stop + self.page_columns),
        )
        canvas = self.query_one("#page-canvas", Vertical)
        for index in list(self.images):
            if index not in resident:
                image = self.images.pop(index)
                image.image = None
                image.remove()
        mounted: list[AutoImage | SixelImage] = []
        width_cols = self.page_cols
        for index in resident:
            path = paths.get(index, self.session.page_path(index))
            if Image is SixelImage and path.is_file():
                cell = get_cell_size()
                path = prepare_sixel(
                    path,
                    (width_cols * cell.width, self.page_rows * cell.height),
                    terminal_capabilities().background,
                )
            if index not in self.images:
                image = Image(path if path.is_file() else None, classes="book-page")
                image.styles.width = width_cols
                image.styles.height = self.page_rows
                image.styles.offset = self.page_offset(index)
                self.images[index] = image
                mounted.append(image)
            elif path.is_file() and self.images[index].image != path:
                self.images[index].image = path
        if mounted:
            # 书页始终挂载在光标与角标覆盖层之前，确保图层顺序与 DOM 顺序一致。
            await canvas.mount(*mounted, before=self.selection_overlay.slots[0])
        return resident

    def viewport_slices(self, row: int) -> list[tuple[int, float, float]]:
        """按终端行 row 返回视口覆盖的各布局页及对应的像素区间 (page, top, bottom)。"""
        if self.session is None or not self.page_rows:
            return []
        slices: list[tuple[int, float, float]] = []
        for page in self.visible_pages(row, self.page_rows, self.session.page_count):
            spread = page // self.page_columns
            top = (row - spread * self.page_rows) * self.cell_height
            bottom = top + self.content_size.height * self.cell_height
            slices.append((page, max(0.0, float(top)), float(bottom)))
        return slices

    def lines_at(self, row: int) -> list[VisibleLine]:
        """按 row 返回当前排版中实际可见的行，既用于显示统计也用于保留尚未完成的滚动目标。"""
        assert self.session is not None and self.session.page_map is not None
        lines: list[VisibleLine] = []
        for page, top, bottom in self.viewport_slices(row):
            lines.extend(self.session.page_map.visible_lines(page, top, bottom))
        return lines

    def readable_images_at(self, row: int) -> list[PageSpan]:
        """按 row 提取当前实际视口内的成功图片，邻页缓存和占位均不计入。"""
        assert self.session is not None and self.session.page_map is not None
        images: list[PageSpan] = []
        for page, top, bottom in self.viewport_slices(row):
            images.extend(self.session.page_map.readable_images(page, top, bottom))
        return images

    def annotations_at(self, row: int) -> list[Annotation]:
        """按 row 提取当前实际视口内的可交互注释，保持阅读顺序。"""
        if self.session is None or self.session.page_map is None or not self.page_rows:
            return []
        items: list[Annotation] = []
        for page, top, bottom in self.viewport_slices(row):
            items.extend(self.session.page_map.visible_annotations(page, top, bottom))
        return items

    def show_selection(
        self,
        *,
        pages: Sequence[int],
        cursor: SelectionGlyph | None,
        selected_glyphs: Sequence[SelectionGlyph],
        lines: Sequence[SelectionLine] = (),
        current_line_index: int | None = None,
        font_size: float = 16.0,
        foreground: str,
        background: str,
        highlight_color: str | None = None,
        highlight_alpha: int = SELECTION_HIGHLIGHT_ALPHA,
    ) -> None:
        """在可见页 pages 上绘制反色块状光标、连续流式选区高亮与左侧混合相对行号，不修改原缓存图像。"""
        if self.session is None or not self.page_rows or not pages:
            self.selection_overlay.clear()
            return
        selected_by_page: dict[int, list[SelectionGlyph]] = {}
        for glyph in selected_glyphs:
            selected_by_page.setdefault(glyph.page, []).append(glyph)
        lines_by_page: dict[int, list[SelectionLine]] = {}
        for line in lines:
            lines_by_page.setdefault(line.page, []).append(line)
        renders = [
            PageSelectionRender(
                page=page_index,
                path=self.session.page_path(page_index),
                cursor=cursor if cursor is not None and cursor.page == page_index else None,
                selected_glyphs=tuple(selected_by_page.get(page_index, ())),
                lines=tuple(lines_by_page.get(page_index, ())),
                current_line_index=current_line_index,
                font_size=round(font_size),
                offset=self.page_offset(page_index),
            )
            for page_index in pages
        ]
        self.selection_overlay.paint(
            renders,
            page_width_cols=self.page_cols,
            page_rows=self.page_rows,
            foreground=foreground,
            background=background,
            highlight_color=highlight_color,
            highlight_alpha=highlight_alpha,
        )

    def show_hints(
        self,
        hints: list[tuple[str, Annotation]],
        *,
        font_size: float,
        foreground: str,
        background: str,
    ) -> None:
        """按当前正文像素字号 font_size 与 foreground/background 在当前可见页上绘制 hints 角标。"""
        if self.session is None or not self.page_rows or not hints:
            self.hint_overlay.clear()
            return
        hints_by_page: dict[int, list[tuple[str, Annotation]]] = {}
        page_paths: dict[int, Path] = {}
        for label, annotation in hints:
            hints_by_page.setdefault(annotation.page, []).append((label, annotation))
            if annotation.page not in page_paths:
                page_paths[annotation.page] = self.session.page_path(annotation.page)
        self.hint_overlay.paint(
            hints_by_page,
            page_paths,
            page_rows=self.page_rows,
            font_size=round(font_size),
            foreground=foreground,
            background=background,
            page_width_cols=self.page_cols,
            page_offsets={page: self.page_offset(page) for page in hints_by_page},
        )

    def jump_to_row(self, row: int) -> None:
        """以 remember=False 跳转到指定终端行 row，用于注释跳转与返回而不覆盖阅读进度。"""
        if self.session is None or not self.page_rows:
            return
        max_row = max(0, (self.spread_count(self.session.page_count) - 1) * self.page_rows)
        clamped = max(0, min(row, max_row))
        self.selection_overlay.clear()
        self.hint_overlay.clear()
        self.user_scroll_pending = False
        self.view_version += 1
        self.scroll_to(y=clamped, animate=False, immediate=True, force=True)
        self.target_row = self.scroll_offset.y
        work: WorkType[None] = partial(self.show_row, self.target_row, self.view_version, False)
        self.run_worker(work, group="viewport", exclusive=True)

    def frame(
        self,
        row: int,
        remember: bool,
        *,
        rolled_back: bool = False,
        processed: asyncio.Event | None = None,
    ) -> None:
        """提交 row 已完成的画面；remember 标记用户滚动，processed 用于等待首帧位置落盘。"""
        visible = (
            self.visible_pages(row, self.page_rows, self.session.page_count)
            if self.session
            else range(0)
        )
        available = all(
            index in self.images and self.images[index].image is not None for index in visible
        )
        if available:
            self.displayed_row = row
        current_page = (
            row_to_page_for_columns(row, self.page_rows, self.session.page_count, self.page_columns)
            if self.session is not None
            else 0
        )
        self.post_message(
            self.FrameChanged(
                self.generation,
                self.view_version,
                current_page,
                row,
                self.lines_at(row) if available else [],
                remember,
                rolled_back,
                processed,
                self.readable_images_at(row) if available else [],
            )
        )

    async def install(
        self,
        session: RenderSession,
        page_rows: int,
        cell_height: int,
        generation: int,
        row: int,
        paths: dict[int, Path],
        *,
        layout: PageLayoutGeometry | None = None,
        start_neighbors: bool = True,
    ) -> range:
        """安装已验证的 session/paths；layout 指定单/双页槽位几何，page_rows/cell_height 决定比例，generation/row 指定布局与恢复点，start_neighbors 控制是否立即后台补齐邻页。"""
        self.release_images()
        active_layout = layout or PageLayoutGeometry(
            columns=1,
            page_cols=self.content_size.width,
            page_width=0,
            page_height=page_rows * cell_height,
            left_pad_cols=0,
            gutter_cols=0,
        )
        self.session, self.page_geometry = session, active_layout
        self.page_rows, self.cell_height = page_rows, cell_height
        self.generation, self.target_row = generation, row
        self.query_one("#page-canvas", Vertical).styles.height = (
            active_layout.spread_count(session.page_count) * page_rows
        )
        resident = await self.mount_window(row, paths)
        refreshed, processed = asyncio.Event(), asyncio.Event()

        def restore() -> None:
            """布局刷新后定位；只检查实际画布代次，不让更新中的排版抢先改写旧图位置。"""
            if self.generation == generation:
                self.scroll_to(y=row, animate=False, immediate=True, force=True)
                self.target_row = self.scroll_offset.y
                self.frame(self.target_row, False, processed=processed)
            else:
                processed.set()
            refreshed.set()

        self.call_after_refresh(restore)
        await refreshed.wait()
        # 首帧的位置及阅读事件处理完毕，才对外宣告排版完成。
        await processed.wait()
        if generation == self.requested_generation:
            session.keep_pages(set(resident))
            if start_neighbors:
                work: WorkType[None] = partial(
                    self.warm_neighbors, session, resident, generation, self.view_version
                )
                self.run_worker(work, group="viewport", exclusive=True)
        return resident

    async def warm_neighbors(
        self, session: RenderSession, resident: range, generation: int, version: int
    ) -> None:
        """后台补齐 resident 邻页；generation/version 隔离过期失败，不阻塞可见书页。"""
        self.viewport_busy = True
        try:
            await self.prefetch(session, resident, generation, version)
        except RenderError as error:
            if generation == self.requested_generation and version == self.view_version:
                failure("render.prefetch", error)
                self.notify(f"邻页暂未生成：{error}")
        finally:
            if version == self.view_version:
                self.viewport_busy = False

    async def prefetch(
        self, session: RenderSession, resident: range, generation: int, version: int
    ) -> None:
        """只为 resident 补齐邻页；generation/version 过期后不触碰新图或删除新缓存。"""
        for index in resident:
            if generation != self.requested_generation or version != self.view_version:
                return
            path = await session.page(index)
            if generation != self.requested_generation or version != self.view_version:
                return
            image = self.images.get(index)
            if image is not None and image.image != path:
                image.image = path
        if generation == self.requested_generation and version == self.view_version:
            session.keep_pages(set(resident))

    def watch_scroll_y(self, old_value: float, new_value: float) -> None:
        """接收实际 old_value/new_value 滚动变化，用户输入合并为最后一个目标。"""
        super().watch_scroll_y(old_value, new_value)
        if round(old_value) != round(new_value):
            self.target_row = self.scroll_offset.y
            if self.tracking and self.session is not None:
                if self.user_scrolling:
                    self.user_scroll_pending = True
                    self.view_version += 1
                    work: WorkType[None] = partial(
                        self.show_row, self.target_row, self.view_version
                    )
                    self.run_worker(work, group="viewport", exclusive=True)
                else:
                    # 布局钳制等程序滚动仅刷新可见统计，不伪造用户阅读时间。
                    self.frame(self.target_row, False)

    async def show_row(self, row: int, version: int, remember: bool = True) -> None:
        """显示 row；version 防止旧图片任务覆盖快速滚动或重排后的新位置。"""
        session, generation = self.session, self.generation
        assert session is not None
        self.viewport_busy = True
        try:
            paths = await self.load_visible(session, row, self.page_rows)
            if version != self.view_version or generation != self.requested_generation:
                return
            resident = await self.mount_window(row, paths)
            if version != self.view_version or generation != self.requested_generation:
                return
            refreshed = asyncio.Event()

            def publish() -> None:
                """布局刷新后再次核对任务，晚到的滚动消息不能保存错误位置。"""
                if version == self.view_version and generation == self.requested_generation:
                    self.frame(self.scroll_offset.y, remember)
                refreshed.set()

            self.call_after_refresh(publish)
            await refreshed.wait()
            await self.prefetch(session, resident, generation, version)
        except RenderError as error:
            if version == self.view_version and generation == self.requested_generation:
                failure("render.page", error, row=row)
                self.notify(f"书页生成失败：{error}", severity="error")
                self.user_scroll_pending = False
                self.scroll_to(y=self.displayed_row, animate=False, immediate=True, force=True)
                self.target_row = self.scroll_offset.y
                warning(
                    "render.page.rollback",
                    page=row_to_page_for_columns(
                        self.displayed_row,
                        self.page_rows,
                        session.page_count,
                        self.page_columns,
                    ),
                    row=self.displayed_row,
                )
                self.frame(self.target_row, False, rolled_back=True)
        finally:
            if version == self.view_version:
                self.viewport_busy = False

    def move(self, offset: int) -> None:
        """按 offset 终端行滚动，边界由真实虚拟画布尺寸约束。"""
        if self.session is not None:
            self.session.cancel_background()
        self.user_scrolling = True
        try:
            self.scroll_to(y=self.target_row + offset, animate=False, immediate=True, force=True)
        finally:
            self.user_scrolling = False

    def on_mouse_scroll_down(self, event: events.MouseScrollDown) -> None:
        """拦截阅读页鼠标滚轮与触控板向下滑动 event，同时阻止默认行为与冒泡。"""
        event.prevent_default()
        event.stop()

    def on_mouse_scroll_up(self, event: events.MouseScrollUp) -> None:
        """拦截阅读页鼠标滚轮与触控板向上滑动 event，同时阻止默认行为与冒泡。"""
        event.prevent_default()
        event.stop()

    def release_images(self) -> None:
        """清空所有协议图像并卸载旧窗口，不影响只保留元数据的整章 PDF。"""
        self.selection_overlay.clear(immediate=True)
        self.hint_overlay.clear(immediate=True)
        for image in self.images.values():
            image.image = None
            image.remove()
        self.images.clear()

    def on_unmount(self) -> None:
        """组件卸载时同步收口两套覆层的挂起清理回调与终端显存，防止离书后泄漏。"""
        self.selection_overlay.clear(immediate=True)
        self.hint_overlay.clear(immediate=True)

    def close(self) -> None:
        """退出时使所有旧视口请求失效并释放图像。"""
        self.requested_generation = -1
        self.view_version += 1
        self.tracking = False
        self.workers.cancel_group(self, "viewport")
        self.release_images()
