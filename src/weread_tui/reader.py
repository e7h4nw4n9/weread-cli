"""图形阅读的加载与续读控制；不再渲染独立文字阅读界面。"""

from textual.app import ComposeResult
from textual.screen import Screen
from textual.widgets import Footer, Header, Static

from weread_tui.account import AccountService
from weread_tui.chapter_protocol import ContentError
from weread_tui.graphics_screen import GraphicsScreen
from weread_tui.catalogue import CatalogueScreen
from weread_tui.navigation import LOADING_BINDINGS, key_help
from weread_tui.models import Book, Chapter, ChapterDocument
from weread_tui.positions import PositionError
from weread_tui.provider import ProviderError, WereadProvider
from weread_tui.reading_resume import ResumePlan, load_resume
from weread_tui.terminal import terminal_capabilities
from weread_tui.progress import ProgressStore
from weread_tui.web_reader import WebSessionExpired


class ReaderScreen(Screen[None]):
    """加载页只显示进度或错误，正文一律交给图形书页。"""

    BINDINGS = [*LOADING_BINDINGS]
    DEFAULT_CSS = """
    ReaderScreen #reading-status { height: auto; padding: 1; }
    """

    def __init__(self, provider: WereadProvider, account: AccountService, book: Book,
                 chapter: Chapter, chapters: list[Chapter] | None = None,
                 progress: ProgressStore | None = None, resume_plan: ResumePlan | None = None) -> None:
        """provider/account 提供账号，book/chapter/chapters 指定内容，progress/resume_plan 控制续读。"""
        super().__init__()
        self.provider, self.account, self.book = provider, account, book
        self.chapter = chapter
        self.chapters = chapters if chapters is not None else [chapter]
        self.progress = progress
        self.resume_plan = resume_plan
        self.document: ChapterDocument | None = None
        self.load_version = 0
        self.closing = False
        self.loading = False

    def compose(self) -> ComposeResult:
        """只显示加载状态，不提供文字正文或 g 模式切换。"""
        yield Header()
        yield Static("正在加载图形阅读…", id="reading-status", markup=False)
        yield Footer()

    def on_mount(self) -> None:
        """进入后加载当前章节。"""
        self.action_reload()

    def action_reload(self) -> None:
        """重试当前章节，取消旧请求并使旧结果失效。"""
        self.load_version += 1
        self.loading = True
        self.query_one("#reading-status", Static).update(f"正在读取《{self.book.title}》· {self.chapter.title}…")
        self.run_worker(self.load_chapter(self.load_version), group="chapter", exclusive=True)

    async def load_chapter(self, version: int) -> None:
        """按 version 读取并验证正文/续读位置，只为仍有效的任务打开图形页。"""
        try:
            plan = self.resume_plan
            point = None
            if plan is not None:
                document, point, plan = await load_resume(self.provider, self.book, self.chapters, plan)
            else:
                document = await self.provider.get_chapter(self.book, self.chapter)
            if version != self.load_version or self.closing:
                return
            self.document = document
            self.chapter = document.chapter
            self.resume_plan = plan
            capabilities = terminal_capabilities()
            if not capabilities.graphics:
                raise ContentError("图像协议不可用，请退出后运行 weread doctor 检查终端；不提供文字回退。")
            self.app.push_screen(GraphicsScreen(self.provider, document, capabilities, progress=self.progress,
                                                resume=point, from_start=point is None, chapters=self.chapters), self.graphics_closed)
        except (ContentError, ProviderError, PositionError) as error:
            if version == self.load_version and not self.closing:
                if isinstance(error, WebSessionExpired):
                    self.account.web_status = "已失效"
                self.query_one("#reading-status", Static).update(f"《{self.book.title}》· {self.chapter.title}\n图形阅读未完成：{error}；r 重试，Esc 返回书架。")
        finally:
            if version == self.load_version:
                self.loading = False

    def graphics_closed(self, reason: Chapter | str | None) -> None:
        """reason 为选中章节、云端定位失败信息或正常关闭；分别切章、回退或返回书架。"""
        if isinstance(reason, Chapter):
            self.chapter_selected(reason)
            return
        if reason is None:
            self.action_back()
            return
        fallback = self.resume_plan.local_fallback(reason) if self.resume_plan else None
        if fallback is not None:
            self.resume_plan = fallback
            self.action_reload()
        else:
            self.resume_plan = None
            self.query_one("#reading-status", Static).update(reason + " 未自动恢复云端位置；r 从章首重试，Esc 返回书架。")

    def action_catalogue(self) -> None:
        """错误期间可选其他章节；加载未结束时不叠加会被异步结果覆盖的弹窗。"""
        if self.loading:
            self.notify("正在读取章节；请稍候，或用 [ / ] 切章，Esc 返回。")
            return
        self.app.push_screen(CatalogueScreen(self.chapters, self.chapter.uid), self.chapter_selected)

    def chapter_selected(self, chapter: Chapter | None) -> None:
        """chapter 明确选择后从章首加载；取消不影响正在进行的任务。"""
        if chapter is not None:
            self.chapter = chapter
            self.document = None
            self.resume_plan = None
            self.action_reload()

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
        """显示加载状态下真正支持的键位。"""
        self.notify(key_help(LOADING_BINDINGS), timeout=8)

    def action_back(self) -> None:
        """退出加载页；绑定的 HTTP 请求随卸载取消。"""
        self.app.pop_screen()

    def on_unmount(self) -> None:
        """使取消后仍返回的旧任务无法打开新页面。"""
        self.closing = True
        self.load_version += 1
