"""书架首页：选书后直接进入阅读，目录数据交给阅读页。"""

import asyncio
import sqlite3
from typing import ClassVar
from uuid import uuid4

from textual.app import ComposeResult
from textual.binding import BindingType
from textual.containers import Horizontal
from textual.message import Message
from textual.screen import Screen
from textual.widgets import Label, ListItem, ListView, Static

from weread_cli.account.account import AccountService
from weread_cli.core.diagnostics import failure, info, warning
from weread_cli.reading.reading_resume import ResumePlan, select_resume
from weread_cli.rendering.graphics_render import RenderWorkerFactory
from weread_cli.storage.progress import ProgressStore
from weread_cli.sync.exit_queue import BookExitSyncQueue
from weread_cli.sync.position_sync import PositionSync
from weread_cli.ui.help_screen import HelpScreen
from weread_cli.ui.loading import LoadingState
from weread_cli.ui.navigation import LIBRARY_BINDINGS, NavigationList
from weread_cli.ui.reader import ReaderScreen
from weread_cli.ui.search import SearchBar, matches_query
from weread_cli.ui.sync_notice import SyncNotice
from weread_cli.ui.task_messages import MessageHost, report
from weread_cli.weread.provider import (
    AuthenticationExpired,
    Book,
    Chapter,
    ProviderError,
    WereadProvider,
)


class LibraryScreen(Screen[None]):
    """异步加载书籍与目录，选书后直接打开保存的位置或首章。"""

    class KeyRequired(Message):
        """首页收到明确密钥拒绝，通知应用提供补充入口。"""

    BINDINGS: ClassVar[list[BindingType]] = [*LIBRARY_BINDINGS]
    CATALOGUE_LOADING_WIDTH = 28
    CATALOGUE_LOADING_HEIGHT = 7

    DEFAULT_CSS = """
    LibraryScreen { layers: base overlay; }
    LibraryScreen #library-status {
        dock: bottom; height: auto; padding: 0 1;
        background: $surface; color: $text-muted;
    }
    LibraryScreen #library-state {
        width: 100%; height: 1fr; content-align: center middle;
    }
    LibraryScreen #library-loading.catalogue-loading {
        layer: overlay; overlay: screen;
        padding: 0 1;
        background: $surface; border: round $accent;
    }
    LibraryScreen #books {
        height: 1fr; width: 100%; border: none;
        background: transparent; background-tint: transparent;
    }
    LibraryScreen #books > ListItem {
        background: transparent; color: $foreground; text-style: none;
    }
    LibraryScreen #books > ListItem.-highlight { text-style: bold underline; }
    LibraryScreen .book-row { height: auto; }
    LibraryScreen .book-pin { width: 3; height: 1; }
    LibraryScreen .book-title { width: 1fr; padding: 0; }
    """

    def __init__(
        self,
        account: AccountService,
        progress: ProgressStore | None = None,
        *,
        home: bool = False,
        debug_mode: bool = False,
        render_worker_factory: RenderWorkerFactory | None = None,
    ) -> None:
        """account 提供账号边界，progress 为隔离的位置存储，home 表示书架是首页，debug_mode 控制诊断信息，render_worker_factory 可选注入渲染执行器工厂。"""
        super().__init__()
        self.account = account
        self.home = home
        self.debug_mode = debug_mode
        self.progress = progress
        self._render_worker_factory = render_worker_factory
        self.provider = WereadProvider(
            account.credentials, account.transport, cache_reads=progress is not None
        )
        self.all_books: list[Book] = []
        self.books: list[Book] = []
        self.search_query = ""
        self._filter_lock = asyncio.Lock()
        self.source_books: list[Book] = []
        self.chapters: list[Chapter] = []
        self.selected_book: Book | None = None
        self.notice_version = 0
        self.loading_books = False
        self._refresh_on_resume = False
        self._rendered_books: list[tuple[str, str, bool]] = []

    def compose(self) -> ComposeResult:
        """生成顶部隐藏搜索框、单栏书籍列表、居中加载态与底部调试状态栏。"""
        yield MessageHost()
        yield LoadingState("正在加载书架…", id="library-loading")
        yield SearchBar(placeholder="搜索书名…", id="library-search")
        state = Static("", id="library-state", markup=False)
        state.display = False
        yield state
        books = NavigationList(id="books")
        books.display = False
        yield books
        status = Static("", id="library-status", markup=False)
        status.display = self.debug_mode
        yield status

    def on_mount(self) -> None:
        """启动当前账号的书架读取。"""
        if "待验证" in (self.account.web_status, self.account.key_status):
            self.notify("网络或服务暂不可用，保留已有账号与缓存入口。", severity="warning")
        self.action_refresh()
        self.set_interval(30, self.retry_pending_books)

    def on_resize(self) -> None:
        """窗口缩放时同步居中目录加载浮卡。"""
        self.center_catalogue_loading()

    def center_catalogue_loading(self) -> None:
        """按当前窗口尺寸计算目录加载浮卡的居中偏移。"""
        loading = self.query_one("#library-loading", LoadingState)
        if loading.has_class("catalogue-loading"):
            x = max(0, (self.size.width - self.CATALOGUE_LOADING_WIDTH) // 2)
            y = max(0, (self.size.height - self.CATALOGUE_LOADING_HEIGHT) // 2)
            loading.styles.offset = (x, y)

    def show_catalogue_loading(self) -> None:
        """在保留书架交互的前提下居中显示目录加载提示。"""
        loading = self.query_one("#library-loading", LoadingState)
        loading.add_class("catalogue-loading")
        loading.styles.width = self.CATALOGUE_LOADING_WIDTH
        loading.styles.height = self.CATALOGUE_LOADING_HEIGHT
        self.center_catalogue_loading()
        loading.show("正在加载目录…")

    def hide_catalogue_loading(self) -> None:
        """隐藏目录加载浮卡并复位尺寸与偏移。"""
        loading = self.query_one("#library-loading", LoadingState)
        loading.hide()
        loading.remove_class("catalogue-loading")
        loading.styles.width = None
        loading.styles.height = None
        loading.styles.offset = (0, 0)

    def action_refresh(self) -> None:
        """刷新前取消旧目录请求并清空会话目录缓存，避免返回陈旧目录或已清空书籍被旧响应填回。"""
        self.notice_version += 1
        self.workers.cancel_group(self, "catalogue")
        self.provider.clear_session_cache()
        self.run_worker(self.load_books(), group="shelf", exclusive=True)

    async def load_books(self) -> None:
        """读取完整书架；加载期间居中展示 loading，排序挂载完成后一次性显示列表。"""
        shelf = self.query_one("#books", ListView)
        state = self.query_one("#library-state", Static)
        loading = self.query_one("#library-loading", LoadingState)
        version = self.notice_version
        self.loading_books = True
        shelf.display = False
        state.display = False
        loading.remove_class("catalogue-loading")
        loading.styles.width = None
        loading.styles.height = None
        loading.styles.offset = (0, 0)
        loading.show("正在加载书架…")
        self.all_books = []
        self.books = []
        self.chapters = []
        try:
            self.source_books = await self.provider.get_bookshelf()
            if version != self.notice_version or not self.is_attached or not self.app.is_running:
                return
            info(
                "library.loaded",
                count=sum(1 for book in self.source_books if book.kind == "book"),
                using_cache=self.provider.using_cache,
            )
            await self.render_books()
            if version != self.notice_version or not self.is_attached or not self.app.is_running:
                return
            loading.hide()
            shelf.display = bool(self.books)
            state.display = not self.books
            if self.books:
                shelf.focus()
            self.retry_pending_books()
        except ProviderError as error:
            if version != self.notice_version:
                return
            if self.is_attached and self.app.is_running:
                loading.hide()
                state.update(str(error))
                state.display = not self.books
                shelf.display = bool(self.books)
            self.show_error(error)
            if not isinstance(error, AuthenticationExpired):
                self.retry_pending_books()
        finally:
            if version == self.notice_version:
                self.loading_books = False

    async def render_books(self) -> None:
        """置顶优先，组内取当前账号本地/云端较新阅读时间；排序后按当前关键字过滤渲染。"""
        if not self.is_attached or not self.app.is_running:
            return
        try:
            times = (
                self.progress.reading_times(self.provider.account_id)
                if self.progress is not None
                else {}
            )
        except sqlite3.Error as error:
            failure("library.order", error)
            self.notify(
                "本地阅读时间暂不可读；暂按云端阅读时间排序，请稍后重试。", severity="warning"
            )
            times = {}
        self.all_books = sorted(
            (book for book in self.source_books if book.kind == "book"),
            key=lambda book: (
                not book.pinned,
                -max(book.read_updated_at, times.get(book.book_id, 0)),
            ),
        )
        await self.apply_book_filter()
        if not self.is_attached or not self.app.is_running:
            return
        self.show_status()

    async def apply_book_filter(self) -> None:
        """按当前搜索关键字忽略大小写过滤书架并保持原排序，仅在展示内容变化时批量重建列表。"""
        async with self._filter_lock:
            if not self.is_attached or not self.app.is_running:
                return
            shelf = self.query_one("#books", ListView)
            selected = (
                self.books[shelf.index]
                if shelf.index is not None and shelf.index < len(self.books)
                else None
            )
            self.books = [
                book for book in self.all_books if matches_query(book.title, self.search_query)
            ]
            signature = [(book.book_id, book.title, book.pinned) for book in self.books]
            if signature != self._rendered_books:
                items = [
                    ListItem(
                        Horizontal(
                            Static("📌" if book.pinned else "", classes="book-pin"),
                            Label(book.title, classes="book-title", markup=False),
                            classes="book-row",
                        )
                    )
                    for book in self.books
                ]
                await shelf.clear()
                if not self.is_attached or not self.app.is_running:
                    return
                if items:
                    await shelf.extend(items)
                    if not self.is_attached or not self.app.is_running:
                        return
                    shelf.index = next(
                        (
                            index
                            for index, book in enumerate(self.books)
                            if selected is not None and book.book_id == selected.book_id
                        ),
                        0,
                    )
                self._rendered_books = signature
            state = self.query_one("#library-state", Static)
            if not self.all_books:
                state.update("暂无支持阅读的电子书。")
            elif not self.books:
                state.update("未找到匹配的书籍。")
            else:
                state.update("")
            if not self.loading_books:
                state.display = not self.books
                shelf.display = bool(self.books)

    def on_screen_resume(self) -> None:
        """仅在阅读页关闭返回书架后重新排序与补传；关闭帮助弹窗不触发书架刷新闪烁。"""
        if self.home and "已失效" in (self.account.web_status, self.account.key_status):
            self.post_message(self.KeyRequired())
            return
        if not self._refresh_on_resume:
            return
        self._refresh_on_resume = False
        if self.all_books and not self.loading_books:
            self.retry_pending_books()
            self.run_worker(self.render_books(), group="shelf", exclusive=True)

    async def on_search_bar_changed(self, event: SearchBar.Changed) -> None:
        """按 event.query 实时过滤书架，不触发网络请求或加载态闪烁。"""
        if event.query == self.search_query:
            return
        self.search_query = event.query
        if not self.loading_books:
            await self.apply_book_filter()

    def on_search_bar_submitted(self) -> None:
        """搜索框确认后，若存在匹配书籍则将焦点切回书籍列表。"""
        if self.books:
            self.query_one("#books", ListView).focus()

    def action_search(self) -> None:
        """非加载状态下展开并聚焦书架顶部搜索框。"""
        if not self.loading_books:
            self.query_one("#library-search", SearchBar).open()

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        """event 指定当前选中的书架行。"""
        if event.list_view.id == "books":
            self.notice_version += 1
            self.workers.cancel_group(self, "pending-sync")
            self.run_worker(
                self.load_chapters(self.books[event.index]), group="catalogue", exclusive=True
            )

    def _exit_sync_queue(self) -> BookExitSyncQueue | None:
        """返回宿主应用提供的应用级离书串行队列；独立测试宿主无此队列时返回 None。"""
        queue = getattr(self.app, "exit_sync_queue", None)
        return queue if isinstance(queue, BookExitSyncQueue) else None

    async def load_chapters(self, book: Book) -> None:
        """并发获取 book 目录与续读决策后直接阅读；同书在途离书任务先有界衔接，后一次选书取消前次请求。"""
        self.chapters = []
        self.selected_book = None
        version = self.notice_version
        self.load_notice = (f"book-{uuid4().hex}", version)
        self.show_catalogue_loading()
        self.show_status()
        try:
            queue = self._exit_sync_queue()
            resume_result: ResumePlan | BaseException | None = None
            if (
                self.progress is not None
                and book.kind == "book"
                and book.account_id == self.provider.account_id
            ):
                progress = self.progress

                async def _select_after_exit_sync() -> ResumePlan | None:
                    """先有界等待本书在途离书回传完成，再拉取云端进度与续读决策。"""
                    if queue is not None:
                        await queue.wait_for_book(book.account_id, book.book_id)
                    return await select_resume(self.provider, progress, book)

                chapters_result, resume_result = await asyncio.gather(
                    self.provider.get_chapters(book),
                    _select_after_exit_sync(),
                    return_exceptions=True,
                )
                if isinstance(chapters_result, BaseException):
                    raise chapters_result
                self.chapters = chapters_result
            else:
                self.chapters = await self.provider.get_chapters(book)
            self.selected_book = book
            if not self.chapters:
                report(
                    self,
                    "open",
                    version,
                    f"《{book.title}》暂无可读章节。",
                    finished=True,
                    level="warning",
                )
                return
            if self.progress is not None:
                if isinstance(resume_result, AuthenticationExpired):
                    raise resume_result
                if isinstance(resume_result, ProviderError):
                    warning(
                        "library.resume",
                        book_id=book.book_id,
                        exception=type(resume_result).__name__,
                        fallback="start",
                    )
                    self.notify("云端进度暂不可用，且没有本地位置；从首章开始。")
                    plan: ResumePlan | None = None
                elif isinstance(resume_result, BaseException):
                    raise resume_result
                else:
                    plan = resume_result
                if self.selected_book != book:
                    return
                if plan is not None:
                    saved_chapter = next(
                        (
                            chapter
                            for chapter in self.chapters
                            if chapter.uid == plan.position.chapter_uid
                        ),
                        None,
                    )
                    if saved_chapter is None:
                        fallback = plan.local_fallback("云端章节已不在目录中。")
                        if fallback is not None:
                            plan = fallback
                            saved_chapter = next(
                                (
                                    chapter
                                    for chapter in self.chapters
                                    if chapter.uid == plan.position.chapter_uid
                                ),
                                None,
                            )
                    if saved_chapter is None:
                        self.notify("保存的章节已不在目录中；旧记录保留，从首章开始。")
                    else:
                        info(
                            "library.open_book",
                            book_id=book.book_id,
                            chapter_uid=saved_chapter.uid,
                            chapters=len(self.chapters),
                        )
                        self._refresh_on_resume = True
                        still_exiting = queue is not None and queue.is_active(
                            book.account_id, book.book_id
                        )
                        self.app.push_screen(
                            ReaderScreen(
                                self.provider,
                                self.account,
                                book,
                                saved_chapter,
                                self.chapters,
                                progress=self.progress,
                                resume_plan=plan,
                                load_notice=self.load_notice,
                                recover_time=not still_exiting,
                                render_worker_factory=self._render_worker_factory,
                            )
                        )
                        return
            info(
                "library.open_book",
                book_id=book.book_id,
                chapter_uid=self.chapters[0].uid,
                chapters=len(self.chapters),
            )
            self._refresh_on_resume = True
            still_exiting = queue is not None and queue.is_active(book.account_id, book.book_id)
            self.app.push_screen(
                ReaderScreen(
                    self.provider,
                    self.account,
                    book,
                    self.chapters[0],
                    self.chapters,
                    progress=self.progress,
                    load_notice=self.load_notice,
                    recover_time=not still_exiting,
                    render_worker_factory=self._render_worker_factory,
                )
            )
        except sqlite3.Error as error:
            failure("library.open", error)
            report(
                self,
                "open",
                version,
                "本地阅读记录暂不可读，未打开书籍；请稍后重试。",
                finished=True,
                level="error",
            )
        except ProviderError as error:
            self.show_error(error, task="open")
        finally:
            if version == self.notice_version and self.is_attached:
                self.hide_catalogue_loading()

    def on_unmount(self) -> None:
        """离开书架时移除未完成任务，完成结果仍按原计时消失。"""
        report(self, "shelf", self.notice_version, "", cancelled=True)
        report(self, "open", self.notice_version, "", cancelled=True)

    def on_screen_suspend(self) -> None:
        """进入阅读或登录界面时取消书架补传，未确认请求由持久日志接管。"""
        self.workers.cancel_group(self, "pending-sync")

    def retry_pending_books(self) -> None:
        """仅在书架可见时补传已有队列，进入阅读前取消，避免同书并发发送。"""
        if (
            self.progress is not None
            and self.app.screen is self
            and not any(
                worker.group == "pending-sync" and not worker.is_finished for worker in self.workers
            )
        ):
            self.run_worker(self.sync_pending_books(), group="pending-sync")

    async def sync_pending_books(self) -> None:
        """按当前账号补传 source_books 中的待同步位置，未知结果只读回核实。"""
        if self.progress is None:
            return
        try:
            books = {book.book_id: book for book in self.source_books}
            queue = self._exit_sync_queue()
            for book_id in self.progress.pending_books(self.provider.account_id):
                if self.app.screen is not self:
                    return
                if queue is not None and queue.is_active(self.provider.account_id, book_id):
                    continue
                book = books.get(book_id, Book(self.provider.account_id, book_id, "待同步书籍"))
                sync = PositionSync(self.provider, self.progress, book)
                outcome = await sync.sync()
                if outcome.authentication_expired:
                    self.account.web_status = "已失效"
                if outcome.key_expired:
                    self.account.key_status = "已失效"
                if outcome.authentication_expired or outcome.key_expired:
                    self.post_message(self.KeyRequired())
                    return
                self.app.post_message(
                    SyncNotice(
                        book.account_id, book.book_id, outcome.status, outcome.notice_level, False
                    )
                )
                self.show_status()
        except sqlite3.Error as error:
            failure("library.sync", error)
            self.notify(
                "本地同步记录暂不可读或写入失败；本次同步已停止，请稍后重试。", severity="warning"
            )

    def show_status(self) -> None:
        """在调试模式更新底部账号与缓存诊断信息。"""
        if not self.is_attached:
            return
        status = next(iter(self.query("#library-status").results(Static)), None)
        if status is None:
            return
        summary = f"网页会话：{self.account.web_status} · 官方 API Key：{self.account.key_status}"
        if "待验证" in (self.account.web_status, self.account.key_status):
            summary += " 离线或服务暂不可用，保留本地缓存入口。"
        if self.account.store.warning:
            summary += " " + self.account.store.warning
        if self.provider.upgrade_available:
            summary += " 官方接口有版本更新提示，当前数据仍可使用。"
        if self.provider.using_cache:
            summary += " 部分阅读数据来自本地缓存。"
        status.display = self.debug_mode
        if self.debug_mode:
            status.update(summary)

    def show_error(self, error: ProviderError, *, task: str = "shelf") -> None:
        """显示 error；仅在明确鉴权失败时更新密钥状态。"""
        failure(f"library.{task}", error)
        if isinstance(error, AuthenticationExpired):
            self.account.key_status = "已失效" if self.account.credentials.api_key else "未提供"
            if self.home:
                self.post_message(self.KeyRequired())
        self.show_status()
        report(self, task, self.notice_version, str(error), finished=True, level="error")

    async def action_back(self) -> None:
        """搜索框展开时先清空过滤并关闭搜索框；否则按首页退出或子页返回。"""
        search = self.query_one("#library-search", SearchBar)
        if search.active:
            had_query = search.close(emit=False)
            if had_query or self.search_query:
                self.search_query = ""
                if not self.loading_books:
                    await self.apply_book_filter()
            if not self.loading_books and self.books:
                self.query_one("#books", ListView).focus()
            return
        if self.home:
            if self._exit_sync_queue() is not None:
                await self.app.action_quit()
            else:
                await self.provider.aclose()
                self.app.exit()
        else:
            self.app.pop_screen()

    def action_help(self) -> None:
        """打开居中模块化帮助弹窗并将书架模块置顶。"""
        self.app.push_screen(HelpScreen(current_module="library"))
