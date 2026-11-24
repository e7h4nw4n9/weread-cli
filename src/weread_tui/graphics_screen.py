"""以整页图像显示 XHTML/CSS 排版结果。"""

import asyncio
from functools import partial
import sqlite3

from textual import events
from textual.app import ComposeResult
from textual.containers import Vertical
from textual.screen import Screen
from textual.widgets import Footer, Header, Static
from textual.worker import WorkType
from textual_image.widget import Image

from weread_tui.chapter_protocol import ContentError
from weread_tui.graphics_render import RenderError, RenderSession
from weread_tui.positions import ContentAnchor, PositionError
from weread_tui.source_positions import prepare_document
from weread_tui.resources import ImageResources
from weread_tui.models import Chapter, ChapterDocument
from weread_tui.catalogue import CatalogueScreen
from weread_tui.navigation import GRAPHICS_BINDINGS, key_help
from weread_tui.provider import ProviderError, WereadProvider
from weread_tui.progress import ProgressStore
from weread_tui.reading_resume import ResumePoint
from weread_tui.terminal import TerminalCapabilities, refresh_terminal_capabilities


class GraphicsScreen(Screen[Chapter | str | None]):
    """分页与栅格化在子进程执行，界面只读取已完成的页面图片。"""

    BINDINGS = [*GRAPHICS_BINDINGS]
    DEFAULT_CSS = """
    GraphicsScreen #graphics-status { height: auto; padding: 0 1; }
    GraphicsScreen #graphics-page { height: 1fr; width: 100%; align: center middle; }
    GraphicsScreen Image { width: auto; height: auto; max-width: 100%; max-height: 100%; }
    """

    def __init__(self, provider: WereadProvider, document: ChapterDocument, capabilities: TerminalCapabilities,
                 progress: ProgressStore | None = None, resume: ResumePoint | None = None, *, from_start: bool = False,
                 chapters: list[Chapter] | None = None) -> None:
        """provider/document 提供正文，capabilities 描述终端，progress/resume 控制保存及续读，from_start 指定章首跳转，chapters 提供目录导航。"""
        super().__init__()
        self.provider = provider
        self.document = document
        self.chapters = chapters if chapters is not None else [document.chapter]
        self.capabilities = capabilities
        self.session = RenderSession(provider.cache_root.parent / "render")
        self.pending: RenderSession | None = None
        self.prepared = prepare_document(document.source, document.format)
        self.resources: ImageResources | None = None
        self.stylesheet: str | None = None
        self.font_size = 20
        self.line_height = 1.6
        self.rendered_settings = (20, 1.6)
        self.picture = Image(id="page-image")
        self.target_page = 0
        self.current_page = 0
        self.reading_anchor: ContentAnchor | None = None
        self.progress = progress
        self.resume_position = resume
        self.saved_progress = progress.load(document.book.account_id, document.book.book_id, document.chapter.uid) if progress and not from_start else None
        self.position_notice = resume.notice if resume else ""
        if resume is not None and resume.source == "cloud":
            self.reading_anchor = resume.anchor
        elif self.saved_progress is not None:
            anchor = resume.anchor if resume else self.saved_progress.anchor
            try:
                self.prepared.source_offset(anchor)
            except PositionError as error:
                self.position_notice += f"无法准确恢复本地位置：{error}旧记录已保留。"
            else:
                self.reading_anchor = anchor
                if not self.position_notice:
                    self.position_notice = "已恢复本地阅读位置。"
        self.render_version = 0
        self.rendering = True
        self.closing = False
        self.ready = False

    def compose(self) -> ComposeResult:
        """生成页图像区域及加载状态。"""
        yield Header()
        yield Static("正在进行图形排版…", id="graphics-status", markup=False)
        with Vertical(id="graphics-page"):
            yield self.picture
        yield Footer()

    def on_mount(self) -> None:
        """等待首次布局完成，再测量可用阅读区域。"""
        self.ready = True
        self.set_interval(0.5, self.check_terminal_size)
        self.call_after_refresh(self.start_render)

    def on_resize(self, event: events.Resize) -> None:
        """收到 event 后清理旧图，等待新布局完成再排版。"""
        if self.ready and not self.closing:
            capabilities = refresh_terminal_capabilities(event.size, event.pixel_size)
            if capabilities is not None:
                self.capabilities = capabilities
            self.picture.image = None
            self.start_render()

    def check_terminal_size(self) -> None:
        """检测跨屏等未改变字符网格的像素变化，只在单元格尺寸变化时重排。"""
        if self.closing:
            return
        capabilities = refresh_terminal_capabilities()
        if capabilities is not None and capabilities != self.capabilities:
            self.capabilities = capabilities
            self.picture.image = None
            self.start_render()

    def start_render(self) -> None:
        """在后台生成当前章节的 PDF 和首张图片。"""
        if self.closing:
            return
        self.render_version += 1
        self.rendering = True
        work: WorkType[None] = partial(self.render_chapter, self.reading_anchor, self.render_version)
        self.run_worker(work, group="graphics", exclusive=True)

    async def render_chapter(self, anchor: ContentAnchor | None, version: int) -> None:
        """按 anchor 重排；version 隔离过期结果，短暂等待合并连续输入。"""
        await asyncio.sleep(0.12)
        if version != self.render_version or self.closing:
            return
        area = self.query_one("#graphics-page").content_size
        font_size, line_height = self.font_size, self.line_height
        pending = RenderSession(self.provider.cache_root.parent / "render")
        self.pending = pending
        try:
            if self.resources is None:
                self.resources = await self.provider.get_images(self.document)
                if self.resources.missing:
                    self.notify(f"{len(self.resources.missing)} 张图片不可用，图形页使用可用资源。")
            if self.stylesheet is None:
                try:
                    self.stylesheet = await self.provider.get_stylesheet(self.document)
                except ContentError:
                    self.stylesheet = ""
                    self.notify("原书样式暂不可用，采用默认排版。")
            await pending.paginate(
                self.prepared, stylesheet=self.stylesheet, images=self.resources.paths,
                width=area.width * self.capabilities.cell_width,
                height=area.height * self.capabilities.cell_height,
                font_size=font_size, line_height=line_height,
            )
            if version != self.render_version or self.closing:
                return
            assert pending.page_map is not None
            try:
                index = pending.page_map.locate(anchor) if anchor is not None else 0
            except PositionError as error:
                if self.resume_position is not None and self.resume_position.source == "cloud" and not self.session.page_count:
                    self.dismiss(f"云端字符无法在书页准确定位：{error}")
                    return
                if self.session.page_count or self.saved_progress is None:
                    raise
                self.position_notice = f"无法准确恢复本地位置：{error}旧记录已保留，从章首显示。"
                index, anchor = 0, None
            path = await pending.page(index)
            if version != self.render_version or self.closing:
                return
            previous = self.session
            first_display = not previous.page_count
            self.session = pending
            self.picture.image = path
            self.current_page = self.target_page = index
            # 连续重排沿用同一个字符，只有主动翻页才重新选取锚点。
            self.reading_anchor = anchor if anchor is not None else pending.page_map.first_anchor(index)
            self.rendered_settings = (font_size, line_height)
            self.update_status()
            if first_display:
                if self.resume_position is not None and self.resume_position.source == "cloud":
                    # 未知阅读时间用 0 标记，不用本次抓取或恢复时间冒充。
                    self.save_position(updated_at=self.resume_position.updated_at or 0.0)
                elif self.saved_progress is None and self.resume_position is None:
                    self.save_position()
            await previous.close()
        except (ContentError, ProviderError, RenderError, PositionError) as error:
            if version != self.render_version or self.closing:
                return
            self.font_size, self.line_height = self.rendered_settings
            self.query_one("#graphics-status", Static).update(f"图形排版未完成：{error}")
        finally:
            if pending is not self.session:
                await pending.close()
            if self.pending is pending:
                self.pending = None
            if version == self.render_version:
                self.rendering = False

    def update_status(self) -> None:
        """显示实际书页及本次排版参数。"""
        font_size, line_height = self.rendered_settings
        self.query_one("#graphics-status", Static).update(
            f"{self.document.chapter.title} · 第 {self.current_page + 1}/{self.session.page_count} 页"
            f" · 字号 {font_size} · 行距 {line_height:.1f}"
            f" {self.position_notice}"
            + (" 部分数据来自本地缓存。" if self.provider.using_cache else "")
        )

    def save_position(self, *, updated_at: float | None = None) -> None:
        """提交实际翻页位置；updated_at 用于原样保留已验证云端记录的阅读时间。"""
        if self.progress is not None and self.reading_anchor is not None:
            try:
                self.saved_progress = self.progress.save(self.document, self.reading_anchor, updated_at=updated_at)
            except sqlite3.Error as error:
                self.notify(f"本地阅读位置保存失败：{error}", severity="error")

    def reflow(self) -> None:
        """沿用当前阅读锚点连续重排，不复用旧页码或重新选取页首。"""
        page_map = self.session.page_map
        if page_map is None:
            return
        anchor = self.reading_anchor
        if anchor is None:
            self.notify("当前页没有可定位的正文，无法保留位置。")
            return
        self.query_one("#graphics-status", Static).update(
            f"正在重排 · 目标字号 {self.font_size} · 行距 {self.line_height:.1f}"
        )
        self.start_render()

    def action_font(self, offset: int) -> None:
        """按 offset 调整字号，范围为 16 至 28 像素。"""
        if self.session.page_map is None:
            self.notify("正在完成首次排版，请稍候。")
            return
        target = min(28, max(16, self.font_size + offset))
        if target == self.font_size:
            self.notify("字号范围为 16–28，已达到边界。")
            return
        self.font_size = target
        self.reflow()

    def action_spacing(self, offset: float) -> None:
        """按 offset 调整行高倍数，范围为 1.2 至 2.0。"""
        if self.session.page_map is None:
            self.notify("正在完成首次排版，请稍候。")
            return
        target = round(min(2.0, max(1.2, self.line_height + offset)), 1)
        if target == self.line_height:
            self.notify("行距范围为 1.2–2.0，已达到边界。")
            return
        self.line_height = target
        self.reflow()

    async def show_page(self, index: int, version: int) -> None:
        """显示 index 页；version 过期后不更新界面或报错。"""
        session = self.session
        try:
            path = await session.page(index)
            if version != self.render_version or self.closing:
                return
            changed = index != self.current_page
            self.picture.image = path
            self.current_page = index
            assert session.page_map is not None
            self.reading_anchor = session.page_map.first_anchor(index)
            if changed:
                self.position_notice = ""
                self.save_position()
            self.update_status()
            for neighbour in (index - 1, index + 1):
                if 0 <= neighbour < session.page_count:
                    await session.page(neighbour)
                    if version != self.render_version or self.closing:
                        return
            session.keep_near(index)
        except RenderError as error:
            if version != self.render_version or self.closing:
                return
            self.target_page = self.current_page
            self.query_one("#graphics-status", Static).update(f"书页生成失败：{error}")

    def move_page(self, offset: int) -> None:
        """按 offset 调整目标页，快速按键只保留最新目标。"""
        if self.rendering:
            self.notify("正在重排，请稍候。")
            return
        target = self.target_page + offset
        if not self.session.page_count:
            self.notify("正在排版，请稍候。")
            return
        if 0 <= target < self.session.page_count:
            self.target_page = target
            self.render_version += 1
            work: WorkType[None] = partial(self.show_page, target, self.render_version)
            self.run_worker(work, group="graphics", exclusive=True)

    def action_next_page(self) -> None:
        """显示下一页。"""
        self.move_page(1)

    def action_previous_page(self) -> None:
        """显示上一页。"""
        self.move_page(-1)

    def action_catalogue(self) -> None:
        """目录初始定位当前章；首次排版未完成时不叠加弹窗，避免云端定位失败与弹窗冲突。"""
        if self.rendering and not self.session.page_count:
            self.notify("正在完成首次排版；请稍候，或用 [ / ] 切章，Esc 返回。")
            return
        self.app.push_screen(CatalogueScreen(self.chapters, self.document.chapter.uid), self.chapter_selected)

    def chapter_selected(self, chapter: Chapter | None) -> None:
        """chapter 为明确选择的目标，取消时保持图像、锚点和时间不变。"""
        if chapter is not None:
            self.dismiss(chapter)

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

    def action_help(self) -> None:
        """显示与实际图形键位一致的帮助。"""
        self.notify(key_help(GRAPHICS_BINDINGS), timeout=8)

    def action_back(self) -> None:
        """关闭书页，由调用者返回书架。"""
        self.dismiss(None)

    async def on_unmount(self) -> None:
        """清理终端图像、原生子进程及当前会话的临时文件。"""
        self.closing = True
        self.render_version += 1
        self.workers.cancel_group(self, "graphics")
        self.picture.image = None
        if self.pending is not None:
            await self.pending.close()
        await self.session.close()
