"""自动恢复登录、扫码及书架首页的启动流程。"""

import asyncio
import sqlite3
from collections.abc import Coroutine, Iterable
from typing import ClassVar
from uuid import uuid4

from keyring.errors import KeyringError
from textual import events
from textual.app import App, ComposeResult, SystemCommand
from textual.binding import BindingType
from textual.containers import CenterMiddle, Vertical
from textual.notifications import SeverityLevel
from textual.screen import Screen
from textual.widgets import Button, Static

from weread_cli.account.account import AccountService
from weread_cli.account.credentials import Credentials, CredentialStore
from weread_cli.core.config import AppConfig
from weread_cli.core.diagnostics import failure, info, warning
from weread_cli.reading.reading_resume import ResumePoint
from weread_cli.rendering.graphics_render import RenderWorkerFactory
from weread_cli.storage.progress import ProgressStore
from weread_cli.sync.exit_queue import BookExitSyncQueue
from weread_cli.terminal.terminal import refresh_terminal_capabilities
from weread_cli.ui.catalogue import CatalogueScreen
from weread_cli.ui.graphics_screen import GraphicsScreen
from weread_cli.ui.help_screen import HelpScreen
from weread_cli.ui.keybindings import APP_BINDINGS
from weread_cli.ui.library import LibraryScreen
from weread_cli.ui.loading import LoadingState
from weread_cli.ui.login import ApiKeyScreen, LoginScreen
from weread_cli.ui.navigation import VERTICAL_SCROLLBAR_WIDTH
from weread_cli.ui.reader import ReaderScreen
from weread_cli.ui.session_recovery import ReadingReady, ReadingRecovery, SessionExpired
from weread_cli.ui.sync_notice import SyncNotice
from weread_cli.ui.task_messages import MessageEntry, MessageHost, TaskNotice, report
from weread_cli.weread.chapter_protocol import ContentError
from weread_cli.weread.provider import ProviderError, WereadProvider


class WereadApp(App[None]):
    """启动后直接显示扫码或书架；凭据补充失败时保留明确的重试入口。"""

    TITLE = "微信读书终端阅读器"
    QUIT_SYNC_TIMEOUT_SECONDS = 5.0
    BINDINGS: ClassVar[list[BindingType]] = [*APP_BINDINGS]
    # 全局统一所有非阅读页与未来新增页面的竖直滚动条宽度；
    # App.CSS 优先级高于组件 DEFAULT_CSS，因此同级显式保底 ContinuousPages 为 0 列以保护阅读视口宽度。
    CSS = f"""
    * {{ scrollbar-size-vertical: {VERTICAL_SCROLLBAR_WIDTH}; }}
    ContinuousPages {{ scrollbar-size-vertical: 0; }}
    #app-center {{ width: 100%; height: 1fr; display: none; }}
    #app-prompt {{
        width: 80%; max-width: 64; height: auto;
        align: center middle; content-align: center middle;
    }}
    #account-status {{ width: 100%; height: auto; padding: 1 2; text-align: center; }}
    #login, #set-api-key {{ display: none; margin-top: 1; }}
    #debug-status {{
        dock: bottom; height: auto; padding: 0 1;
        background: $surface; color: $text-muted;
    }}
    """

    def __init__(
        self,
        account: AccountService | None = None,
        progress: ProgressStore | None = None,
        *,
        debug_mode: bool = False,
        render_worker_factory: RenderWorkerFactory | None = None,
        quit_sync_timeout: float = QUIT_SYNC_TIMEOUT_SECONDS,
        config: AppConfig | None = None,
        config_warnings: Iterable[str] = (),
    ) -> None:
        """account 提供账号边界；progress 按账号保存本地位置，正式入口提供实际数据库，debug_mode 仅控制诊断展示，render_worker_factory 可选注入渲染执行器工厂，quit_sync_timeout 控制退出收口总预算，config 与 config_warnings 注入只读用户配置及启动告警。"""
        super().__init__()
        self.theme = "textual-ansi"
        self.account = account if account is not None else AccountService(CredentialStore.system())
        self.progress = progress
        self.config = config if config is not None else AppConfig()
        self._config_warnings = tuple(config_warnings)
        self._render_worker_factory = render_worker_factory
        self._quit_sync_timeout = quit_sync_timeout
        self.recovery: ReadingRecovery | None = None
        self.stay_on_login_cancel = False
        self.recovery_loading = False
        self.account_warning = ""
        self.debug_mode = debug_mode
        self.account_notice_version = 0
        self.task_closed: set[tuple[str, int]] = set()
        self.task_entries: dict[str, MessageEntry] = {}
        self.task_tokens: dict[str, int] = {}
        self.task_expiry: dict[str, int] = {}
        self.sync_failures: dict[tuple[str, str], tuple[str, str]] = {}
        self.exit_sync_queue = BookExitSyncQueue(
            spawn=self._spawn_exit_sync,
            quit_timeout=self._quit_sync_timeout,
        )

    def _spawn_exit_sync(self, coro: Coroutine[object, object, None]) -> asyncio.Task[None]:
        """在应用级调度离书回传后台任务 coro，使其不被阅读页弹出取消且受应用 worker 跟踪。"""
        task: asyncio.Task[None] = asyncio.create_task(coro)
        if self.is_running and not task.done():

            async def _track() -> None:
                """屏蔽取消仅等待 task 收口，让 wait_for_complete 能观测离书后台任务。"""
                await asyncio.gather(asyncio.shield(task), return_exceptions=True)

            self.run_worker(_track(), group="exit-sync", exit_on_error=False)
        return task

    def _handle_exception(self, error: Exception) -> None:
        """先记录脱敏故障，再保留框架的失败退出行为。"""
        failure("ui", error)
        super()._handle_exception(error)

    async def on_task_notice(self, event: TaskNotice) -> None:
        """拒绝旧代次更新，并为终态启动独立的三秒计时。"""
        if (event.key, event.token) in self.task_closed or event.token < self.task_tokens.get(
            event.key, -1
        ):
            return
        entry = self.task_entries.get(event.key)
        if event.cancelled and entry is not None and entry.token == event.token and entry.finished:
            return
        self.task_tokens[event.key] = event.token
        expiry = self.task_expiry.get(event.key, 0) + 1
        self.task_expiry[event.key] = expiry
        if event.cancelled:
            self.task_closed.add((event.key, event.token))
            self.task_entries.pop(event.key, None)
        else:
            self.task_entries[event.key] = MessageEntry(
                event.token, event.text, event.level, event.finished
            )
        await self.refresh_task_messages()
        if event.finished and not event.cancelled:

            async def expire() -> None:
                """只移除仍属于本次终态的消息。"""
                if self.task_expiry.get(event.key) == expiry:
                    self.task_closed.add((event.key, event.token))
                    self.task_entries.pop(event.key, None)
                    await self.refresh_task_messages()

            self.set_timer(event.timeout, expire)

    async def refresh_task_messages(self) -> None:
        """同步所有已挂载屏幕的浮层，当前屏幕负责显示。"""
        if not self.is_running:
            return
        for screen in list(self.screen_stack):
            if not screen.is_attached:
                continue
            for host in screen.query(MessageHost):
                if host.is_attached:
                    await host.show_entries(self.task_entries)

    async def on_message_host_ready(self) -> None:
        """新页面挂载时继承尚未到期的消息。"""
        await self.refresh_task_messages()

    def notify(
        self,
        message: str,
        *,
        title: str = "",
        severity: SeverityLevel = "information",
        timeout: float | None = None,
        markup: bool = True,
    ) -> None:
        """普通提示也经统一浮层显示，不使用第二套底部通知。"""
        self.post_message(
            TaskNotice(
                uuid4().hex,
                0,
                f"{title}：{message}" if title else message,
                finished=True,
                level=severity,
                timeout=timeout if timeout is not None else 3,
            )
        )

    def on_sync_notice(self, message: SyncNotice) -> None:
        """按书籍去重后台故障；主动同步始终反馈，成功重置故障记录；停留在书架且凭据失效时触发书架修复流程。"""
        key = message.account, message.book
        fingerprint = message.level, message.text
        previous = self.sync_failures.get(key)
        if message.level == "information":
            self.sync_failures.pop(key, None)
        else:
            self.sync_failures[key] = fingerprint
        if message.manual or (message.level != "information" and previous != fingerprint):
            self.notify(message.text, severity=message.level)
        if (
            message.auth_expired
            and message.account == self.account.credentials.vid
            and "已失效" in (self.account.web_status, self.account.key_status)
            and isinstance(self.screen, LibraryScreen)
            and self.screen.home
            and not self.recovery_loading
        ):
            self.screen.post_message(self.screen.KeyRequired())

    def compose(self) -> ComposeResult:
        """启动期间居中显示恢复 loading；恢复失败时居中提供重试入口，--debug 停靠底部。"""
        yield MessageHost()
        yield LoadingState("正在恢复登录…", id="app-loading")
        with CenterMiddle(id="app-center"):
            with Vertical(id="app-prompt"):
                status = Static("", id="account-status", markup=False)
                status.display = False
                yield status
                yield Button("重新扫码", id="login")
                yield Button("补充 API Key", id="set-api-key")
        debug_bar = Static("", id="debug-status", markup=False)
        debug_bar.display = self.debug_mode
        yield debug_bar

    def on_mount(self) -> None:
        """在后台读取凭据并选择启动页面，同时一次性展示启动配置告警。"""
        for message in self._config_warnings:
            self.notify(message, severity="warning")
        self.run_worker(self.restore_account(), group="account", exclusive=True)

    def on_resize(self, event: events.Resize) -> None:
        """用 event 更新像素缓存，不在运行期间查询终端输入。"""
        refresh_terminal_capabilities(event.size, event.pixel_size)

    async def restore_account(self) -> None:
        """恢复后分别处理网页凭据、官方密钥及无法验证的离线状态。"""
        await self.account.restore()
        self.route_account(scan_if_missing=True)

    def update_account(self) -> None:
        """居中显示必要操作指引，--debug 模式下将两项账号状态写入底部状态栏。"""
        # Textual 关闭期先卸载默认屏幕节点再取消 worker，避免滞后回调查询已卸载控件抛出 NoMatches。
        if not self.is_running:
            return
        account = self.account
        if account.store.warning and account.store.warning != self.account_warning:
            self.account_warning = account.store.warning
            self.notify(account.store.warning, severity="warning")
        self.query_one("#app-loading", LoadingState).hide()
        self.query_one("#app-center").display = True
        status = self.query_one("#account-status", Static)
        required = (
            "需要扫码登录。"
            if account.web_status in ("未提供", "已失效")
            else "需要补充官方 API Key。"
        )
        status.update(required)
        status.display = True
        offline = (
            "网络或服务暂不可用，保留已有凭据。· "
            if "待验证" in (account.web_status, account.key_status)
            else ""
        )
        detail = f"{offline}网页会话：{account.web_status} · 官方 API Key：{account.key_status}"
        if account.store.warning:
            detail += f" · {account.store.warning}"
        debug_bar = self.query_one("#debug-status", Static)
        debug_bar.display = self.debug_mode
        if self.debug_mode:
            debug_bar.update(detail)

        self.set_account_busy(False)
        web_missing = account.web_status in ("未提供", "已失效")
        self.query_one("#login", Button).display = web_missing
        self.query_one("#set-api-key", Button).display = not web_missing

    def set_account_busy(self, busy: bool) -> None:
        """busy 为真时禁止再次扫码或补 Key，避免验证/保存期间发生并发账号修改。"""
        if not self.is_running:
            return
        self.query_one("#login", Button).disabled = busy
        self.query_one("#set-api-key", Button).disabled = busy

    def route_account(self, *, scan_if_missing: bool = False) -> None:
        """scan_if_missing 仅在首次恢复时自动扫码；后续失败保留操作入口，避免循环。"""
        # 应用进入关闭态后不再更新默认屏或继续压入新页面/恢复任务。
        if not self.is_running:
            return
        self.update_account()
        web_missing = self.account.web_status in ("未提供", "已失效")
        if web_missing:
            if scan_if_missing:
                self.push_screen(LoginScreen(self.account), self.login_finished)
            return
        if self.account.key_status in ("未提供", "已失效"):
            self.push_screen(ApiKeyScreen(), self.key_submitted)
        else:
            self.push_screen(
                LibraryScreen(
                    self.account,
                    self.progress,
                    home=True,
                    debug_mode=self.debug_mode,
                    render_worker_factory=self._render_worker_factory,
                    config=self.config,
                )
            )
            if self.recovery is not None:
                self.run_worker(self.resume_reading(), group="recovery", exclusive=True)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """event 指定用户主动重试扫码或补充密钥。"""
        if event.button.id == "login":
            self.push_screen(LoginScreen(self.account), self.login_finished)
        elif event.button.id == "set-api-key":
            self.push_screen(ApiKeyScreen(), self.key_submitted)

    async def _close_providers(self, screens: Iterable[Screen[object]] | None = None) -> None:
        """去重关闭 screens（默认当前屏幕栈）中书架或阅读页持有的数据提供者连接池。"""
        seen: set[int] = set()
        targets = list(self.screen_stack if screens is None else screens)
        for screen in targets:
            if isinstance(screen, (LibraryScreen, ReaderScreen)):
                provider = screen.provider
                if id(provider) not in seen:
                    seen.add(id(provider))
                    await provider.aclose()

    async def on_unmount(self) -> None:
        """应用卸载时取消残留离书任务并兜底关闭尚未释放的数据提供者连接池。"""
        await self.exit_sync_queue.cancel_all()
        await self._close_providers()

    async def on_library_screen_key_required(self) -> None:
        """书架收到凭据失效信号（网页会话或 API Key 失效）时返回凭据修复流程，无需退出应用。"""
        if self.recovery_loading or not self.is_running:
            return
        if isinstance(self.screen, LibraryScreen):
            library = self.screen
            await self.exit_sync_queue.cancel_all()
            if self.is_running and self.screen is library:
                await self.pop_screen()
            await library.provider.aclose()
            self.route_account()

    def login_finished(self, credentials: Credentials | None) -> None:
        """新账号取消即退出；授权 credentials 在独立任务中验证并保存。"""
        # 弹窗 dismiss 回调可能在应用关闭拆栈期间异步到达，关闭后不再启动登录收尾任务。
        if not self.is_running:
            return
        if credentials is None:
            if self.recovery is not None or self.stay_on_login_cancel:
                self.update_account()
                return
            self.exit()
            return
        self.set_account_busy(True)
        report(self, "account", 1, "正在验证并保存凭据…")
        self.run_worker(self.finish_login(credentials), group="account", exclusive=True)

    async def finish_login(self, credentials: Credentials) -> None:
        """保存 credentials 后直接进入书架或引导补充密钥，不重复扫码。"""
        await self.account.accept_login(credentials)
        # accept_login 期间若应用已开始关闭，跳过界面提示与路由切换。
        if not self.is_running:
            return
        report(self, "account", 1, "登录完成", finished=True)
        self.route_account()

    def key_submitted(self, value: str | None) -> None:
        """取消 value 保留手动补充入口；已提交值只经后台验证，不回显。"""
        if not self.is_running:
            return
        if value is None:
            report(self, "account", self.account_notice_version, "", cancelled=True)
        else:
            self.set_account_busy(True)
            self.run_worker(self.save_key(value), group="account", exclusive=True)

    async def save_key(self, value: str) -> None:
        """保存 value 后仅在密钥可用或待验证时进入书架，拒绝时保留重试入口。"""
        self.account_notice_version += 1
        report(self, "account", self.account_notice_version, "正在验证密钥…")
        await self.account.set_api_key(value)
        if not self.is_running:
            return
        status = self.account.key_status
        report(
            self,
            "account",
            self.account_notice_version,
            f"密钥：{status}",
            finished=True,
            level="information"
            if status == "可用"
            else "warning"
            if status == "待验证"
            else "error",
        )
        self.update_account()
        if self.account.key_status in ("可用", "待验证") and self.account.web_status in (
            "可用",
            "待验证",
        ):
            self.route_account()

    async def on_session_expired(self, event: SessionExpired) -> None:
        """只处理仍挂载的阅读任务，同一恢复过程不重复自动扫码。"""
        reader = event.reader
        if reader.closing or reader not in self.screen_stack or self.recovery_loading:
            return
        warning("account.session_expired", book_id=reader.book.book_id)
        automatic = self.recovery is None
        graphic = reader.graphic_screen
        point = reader.recovery_point
        settings = reader.recovery_settings
        if graphic is not None:
            settings = (graphic.font_scale, graphic.line_height, graphic.letter_spacing_scale)
            point = graphic.resume_position
            anchor = graphic.recovery_anchor()
            if anchor is not None:
                stamp = graphic.saved_progress.updated_at if graphic.saved_progress else None
                point = ResumePoint(anchor, stamp, "local", "恢复重新登录前的位置。")
        self.recovery = ReadingRecovery(reader, point, *settings)
        self.account.web_status = "已失效"
        self.recovery_loading = True
        try:
            await reader.close_reader(local_only=True)
            await self.exit_sync_queue.cancel_all()
            closing_screens = list(self.screen_stack[1:])
            for screen in closing_screens:
                self.workers.cancel_node(screen)
            while self.is_running and len(self.screen_stack) > 1:
                await self.pop_screen()
            await self._close_providers(closing_screens)
            self.update_account()
            self.notify("网页会话已失效，请重新扫码；原书位置已保留。", severity="error")
        finally:
            self.recovery_loading = False
        if automatic and self.is_running:
            self.push_screen(LoginScreen(self.account), self.login_finished)

    async def resume_reading(self) -> None:
        """同账号用新服务恢复原书，换账号只进入其书架。"""
        recovery = self.recovery
        if recovery is None:
            return
        old = recovery.reader
        if old.book.account_id != self.account.credentials.vid:
            self.recovery = None
            return
        provider = WereadProvider(
            self.account.credentials, self.account.transport, cache_reads=self.progress is not None
        )
        pushed = False
        try:
            chapters = await provider.get_chapters(old.book)
            if not self.is_running:
                return
            chapter = next((item for item in chapters if item.uid == old.chapter.uid), None)
            if chapter is None:
                raise ContentError("原章节已不在目录中，旧位置已保留。")
            reader = ReaderScreen(
                provider,
                self.account,
                old.book,
                chapter,
                chapters,
                self.progress,
                old.resume_plan if recovery.point is None else None,
                owns_provider=True,
                render_worker_factory=self._render_worker_factory,
                reader_config=self.config.reader,
            )
            reader.recovery_point = recovery.point
            reader.recovery_settings = (
                recovery.font_scale,
                recovery.line_height,
                recovery.letter_spacing_scale,
            )
            reader.record_start = False
            recovery.reader = reader
            await self.push_screen(reader)
            pushed = True
        except (ProviderError, ContentError) as error:
            failure("reading.resume", error, book_id=old.book.book_id)
            self.notify(str(error), severity="error")
        except sqlite3.Error as error:
            failure("reading.resume.storage", error)
            self.notify("本地阅读记录暂不可用，请稍后重试恢复。", severity="error")
        finally:
            if not pushed:
                await provider.aclose()

    def on_reading_ready(self, event: ReadingReady) -> None:
        """实际显示恢复后的书页后结束本次恢复过程。"""
        if (
            self.recovery is not None
            and not self.recovery.reader.closing
            and self.recovery.reader.graphic_screen is event.screen
        ):
            self.recovery = None

    def get_system_commands(self, screen: Screen[object]) -> Iterable[SystemCommand]:
        """在书架和阅读页提供明确的退出登录操作。"""
        yield from super().get_system_commands(screen)
        if isinstance(screen, (LibraryScreen, ReaderScreen, GraphicsScreen)):
            yield SystemCommand("退出登录", "清除全部本地授权并重新扫码，保留阅读记录", self.logout)

    async def action_quit(self) -> None:
        """正常退出先冻结当前阅读，在 5 秒总预算内等待全部在途离书任务收口后再释放连接池。"""
        for screen in list(self.screen_stack):
            if isinstance(screen, ReaderScreen):
                await screen.close_reader()
        await self.exit_sync_queue.drain(timeout=self._quit_sync_timeout)
        await self._close_providers()
        exit_warning = None
        if self.progress is not None and self.progress.unsaved_time:
            try:
                self.progress.flush_time_checkpoints()
            except sqlite3.Error as error:
                failure("reading_time.exit", error)
                exit_warning = "本地阅读时长未保存；退出后将丢失本进程暂存的时长。"
        self.exit(message=exit_warning)

    async def logout(self) -> None:
        """停止旧任务与在途离书队列、关闭连接池、清除授权并开始新的扫码，不执行离书补传。"""
        self.recovery_loading = True
        self.recovery = None
        self.stay_on_login_cancel = True
        cleared = False
        try:
            closing_screens = list(self.screen_stack[1:])
            for screen in closing_screens:
                if isinstance(screen, ReaderScreen):
                    await screen.close_reader(local_only=True)
                self.workers.cancel_node(screen)
            await self.exit_sync_queue.cancel_all()
            while len(self.screen_stack) > 1:
                await self.pop_screen()
            await self._close_providers(closing_screens)
            try:
                await asyncio.to_thread(self.account.store.clear)
            except KeyringError as error:
                failure("logout.credentials", error)
                self.notify("清除登录失败，请检查钥匙串权限后重试。", severity="error")
            else:
                cleared = True
                self.account.credentials = Credentials()
                self.account.web_status = self.account.key_status = "未提供"
                self.sync_failures.clear()
                self.account_notice_version += 1
                info("account.logout", source="ui")
                self.notify("已退出登录，阅读记录和缓存已保留。")
        finally:
            self.recovery_loading = False
        self.route_account(scan_if_missing=cleared)

    def on_app_focus(self, event: events.AppFocus) -> None:
        """终端获得焦点时恢复资格，不将后台时间计入阅读。"""
        self.update_reading_focus(True)

    def on_app_blur(self, event: events.AppBlur) -> None:
        """终端失焦立即结算旧区间并暂停。"""
        self.update_reading_focus(False)

    def update_reading_focus(self, focused: bool) -> None:
        """focused 分发到仍挂载的本书计时器。"""
        for screen in self.screen_stack:
            if isinstance(screen, ReaderScreen):
                screen.reading_clock.focus(focused)

    def on_key(self, event: events.Key) -> None:
        """阅读页、目录及帮助弹窗中的按键刷新活动时间，沿用此前实际内容量。"""
        if isinstance(self.screen, (GraphicsScreen, CatalogueScreen, HelpScreen)):
            for screen in self.screen_stack:
                if isinstance(screen, ReaderScreen):
                    screen.reading_clock.activity()
