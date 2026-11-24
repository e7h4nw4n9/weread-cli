"""书架首页：选书后直接进入阅读，目录数据交给阅读页。"""

from textual.app import ComposeResult
from textual.binding import Binding
from textual.message import Message
from textual.screen import Screen
from textual.widgets import Footer, Header, Label, ListItem, ListView, Static

from weread_tui.account import AccountService
from weread_tui.provider import AuthenticationExpired, Book, Chapter, ProviderError, WereadProvider
from weread_tui.reader import ReaderScreen
from weread_tui.progress import ProgressStore
from weread_tui.reading_resume import select_resume


class NavigationList(ListView):
    """为书籍列表增加 Vim 风格移动键。"""

    BINDINGS = [Binding("j", "cursor_down", show=False), Binding("k", "cursor_up", show=False)]


class LibraryScreen(Screen[None]):
    """异步加载书籍与目录，选书后直接打开保存的位置或首章。"""

    class KeyRequired(Message):
        """首页收到明确密钥拒绝，通知应用提供补充入口。"""

    BINDINGS = [
        Binding("escape,q", "back", "退出"),
        Binding("r", "refresh", "刷新书架"),
        Binding("question_mark", "help", "帮助"),
    ]
    DEFAULT_CSS = """
    LibraryScreen #library-status { height: auto; padding: 1; }
    LibraryScreen #books {
        height: 1fr; width: 100%; border: solid $accent;
        background: transparent; background-tint: transparent;
    }
    LibraryScreen #books > ListItem {
        background: transparent; color: $foreground; text-style: none;
    }
    LibraryScreen #books > ListItem.-highlight { text-style: bold underline; }
    LibraryScreen Label { padding: 0 1; }
    """

    def __init__(self, account: AccountService, progress: ProgressStore | None = None, *, home: bool = False) -> None:
        """account 提供账号边界，progress 为隔离的位置存储，home 表示书架是首页。"""
        super().__init__()
        self.account = account
        self.home = home
        self.progress = progress
        self.provider = WereadProvider(account.credentials, account.transport, cache_reads=progress is not None)
        self.books: list[Book] = []
        self.source_books: list[Book] = []
        self.chapters: list[Chapter] = []
        self.selected_book: Book | None = None

    def compose(self) -> ComposeResult:
        """生成单栏书籍列表，不在首页显示目录。"""
        yield Header()
        yield Static("正在读取书架…", id="library-status", markup=False)
        yield NavigationList(id="books")
        yield Footer()

    def on_mount(self) -> None:
        """启动当前账号的书架读取。"""
        self.action_refresh()
        self.query_one("#books", ListView).focus()

    def action_refresh(self) -> None:
        """刷新前取消旧目录请求，避免已清空的书籍被旧响应填回。"""
        self.workers.cancel_group(self, "catalogue")
        self.run_worker(self.load_books(), group="shelf", exclusive=True)

    async def load_books(self) -> None:
        """读取并展示书架，包括明确标记为暂不支持的非电子书条目。"""
        shelf = self.query_one("#books", ListView)
        await shelf.clear()
        self.books = []
        self.chapters = []
        self.show_status("正在读取书架…")
        try:
            self.source_books = await self.provider.get_bookshelf()
            await self.render_books()
        except ProviderError as error:
            self.show_error(error)

    async def render_books(self) -> None:
        """置顶优先，组内取当前账号本地/云端较新阅读时间；稳定排序并保留高亮书籍。"""
        shelf = self.query_one("#books", ListView)
        selected = self.books[shelf.index] if shelf.index is not None and shelf.index < len(self.books) else None
        times = self.progress.reading_times(self.provider.account_id) if self.progress is not None else {}
        self.books = sorted(self.source_books, key=lambda book: (
            not book.pinned, -max(book.read_updated_at, times.get(book.book_id, 0))
        ))
        await shelf.clear()
        for book in self.books:
            pinned = "📌 " if book.pinned else ""
            suffix = "" if book.kind == "book" else "（暂不支持阅读）"
            await shelf.append(ListItem(Label(f"{pinned}{book.title} — {book.author}{suffix}", markup=False)))
        if self.books:
            shelf.index = next((index for index, book in enumerate(self.books) if book == selected), 0)
        self.show_status(f"书架共 {len(self.books)} 个条目；Enter 直接阅读，r 刷新书架。")

    def on_screen_resume(self) -> None:
        """阅读页关闭后重新排序，保留当前高亮书籍和目录；初次进入仍由加载任务负责。"""
        if self.books:
            self.run_worker(self.render_books(), group="shelf", exclusive=True)

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        """event 指定当前选中的书架行。"""
        if event.list_view.id == "books":
            self.run_worker(self.load_chapters(self.books[event.index]), group="catalogue", exclusive=True)

    async def load_chapters(self, book: Book) -> None:
        """获取 book 目录后直接阅读；后一次选书取消前次请求，不在首页渲染章节。"""
        self.chapters = []
        self.selected_book = None
        self.show_status(f"正在读取《{book.title}》目录…")
        try:
            self.chapters = await self.provider.get_chapters(book)
            self.selected_book = book
            if not self.chapters:
                self.show_status(f"《{book.title}》暂无可读章节。")
                return
            if self.progress is not None:
                try:
                    plan = await select_resume(self.provider, self.progress, book)
                except AuthenticationExpired:
                    raise
                except ProviderError:
                    self.notify("云端进度暂不可用，且没有本地位置；从首章开始。")
                    plan = None
                if self.selected_book != book:
                    return
                if plan is not None:
                    saved_chapter = next((chapter for chapter in self.chapters if chapter.uid == plan.position.chapter_uid), None)
                    if saved_chapter is None:
                        fallback = plan.local_fallback("云端章节已不在目录中。")
                        if fallback is not None:
                            plan = fallback
                            saved_chapter = next((chapter for chapter in self.chapters if chapter.uid == plan.position.chapter_uid), None)
                    if saved_chapter is None:
                        self.notify("保存的章节已不在目录中；旧记录保留，从首章开始。")
                    else:
                        self.app.push_screen(ReaderScreen(self.provider, self.account, book, saved_chapter, self.chapters,
                                                         progress=self.progress, resume=True, resume_plan=plan))
                        return
            self.app.push_screen(ReaderScreen(self.provider, self.account, book, self.chapters[0], self.chapters,
                                             progress=self.progress))
        except ProviderError as error:
            self.show_error(error)

    def show_status(self, message: str) -> None:
        """显示 message，升级提示不阻断当前业务数据。"""
        message = f"网页会话：{self.account.web_status} · 官方 API Key：{self.account.key_status}\n" + message
        if "待验证" in (self.account.web_status, self.account.key_status):
            message += " 离线或服务暂不可用，保留本地缓存入口。"
        if self.account.store.warning:
            message += " " + self.account.store.warning
        if self.provider.upgrade_available:
            message += " 官方接口有版本更新提示，当前数据仍可使用。"
        if self.provider.using_cache:
            message += " 部分阅读数据来自本地缓存。"
        self.query_one("#library-status", Static).update(message)

    def show_error(self, error: ProviderError) -> None:
        """显示 error；仅在明确鉴权失败时更新密钥状态。"""
        if isinstance(error, AuthenticationExpired):
            self.account.key_status = "已失效" if self.account.credentials.api_key else "未提供"
            if self.home:
                self.post_message(self.KeyRequired())
        self.show_status(str(error))

    def action_back(self) -> None:
        """书架为首页时退出；嵌入其他页面时返回，后台请求随界面移除取消。"""
        if self.home:
            self.app.exit()
        else:
            self.app.pop_screen()

    def action_help(self) -> None:
        """显示当前界面的导航键位。"""
        self.notify("j/k 或方向键移动，Enter 直接阅读，r 刷新，Esc 或 q 退出书架。")
