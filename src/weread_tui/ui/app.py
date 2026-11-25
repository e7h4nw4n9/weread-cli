"""自动恢复登录、扫码及书架首页的启动流程。"""

from textual import events
from weread_tui.ui.sync_notice import SyncNotice
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.widgets import Button, Static

from weread_tui.account.account import AccountService
from weread_tui.account.credentials import Credentials
from weread_tui.account.credentials import CredentialStore
from weread_tui.ui.login import ApiKeyScreen
from weread_tui.ui.login import LoginScreen
from weread_tui.ui.library import LibraryScreen
from weread_tui.terminal.terminal import refresh_terminal_capabilities
from weread_tui.storage.progress import ProgressStore


class WereadApp(App[None]):
    """启动后直接显示扫码或书架；凭据补充失败时保留明确的重试入口。"""

    TITLE = "微信读书终端阅读器"
    BINDINGS = [Binding("q", "quit", "退出")]
    CSS = """
    Screen { align: center middle; }
    #account-status { width: 80%; height: auto; padding: 1 2; }
    #login, #set-api-key { display: none; }
    """

    def __init__(self, account: AccountService | None = None, progress: ProgressStore | None = None, *, debug_mode: bool = False) -> None:
        """account 提供账号边界；progress 按账号保存本地位置，正式入口提供实际数据库，debug_mode 仅控制诊断展示。"""
        super().__init__()
        self.theme = "textual-ansi"
        self.account = account if account is not None else AccountService(CredentialStore.system())
        self.progress = progress
        self.account_warning = ""
        self.debug_mode = debug_mode
        self.sync_failures: dict[tuple[str, str], tuple[str, str]] = {}

    def on_sync_notice(self, message: SyncNotice) -> None:
        """按书籍去重后台故障；主动同步始终反馈，成功重置故障记录。"""
        key = message.account, message.book
        fingerprint = message.level, message.text
        previous = self.sync_failures.get(key)
        if message.level == "information":
            self.sync_failures.pop(key, None)
        else:
            self.sync_failures[key] = fingerprint
        if message.manual or (message.level != "information" and previous != fingerprint):
            self.notify(message.text, severity=message.level)

    def compose(self) -> ComposeResult:
        """启动期间仅显示恢复状态；没有欢迎页或打开书架按钮。"""
        yield Static("正在恢复登录…", id="account-status", markup=False)
        yield Button("重新扫码", id="login")
        yield Button("补充 API Key", id="set-api-key")

    def on_mount(self) -> None:
        """在后台读取凭据并选择启动页面。"""
        self.run_worker(self.restore_account(), group="account", exclusive=True)

    def on_resize(self, event: events.Resize) -> None:
        """用 event 更新像素缓存，不在运行期间查询终端输入。"""
        refresh_terminal_capabilities(event.size, event.pixel_size)

    async def restore_account(self) -> None:
        """恢复后分别处理网页凭据、官方密钥及无法验证的离线状态。"""
        await self.account.restore()
        self.route_account(scan_if_missing=True)

    def update_account(self) -> None:
        """仅显示两项独立状态和存储提示，不显示凭据。"""
        account = self.account
        if account.store.warning and account.store.warning != self.account_warning:
            self.account_warning = account.store.warning
            self.notify(account.store.warning, severity="warning")
        offline = "网络或服务暂不可用，保留已有凭据。\n" if "待验证" in (account.web_status, account.key_status) else ""
        detail = f"{offline}网页会话：{account.web_status}\n官方 API Key：{account.key_status}\n{account.store.warning}"
        required = "需要扫码登录。" if account.web_status in ("未提供", "已失效") else "需要补充官方 API Key。"
        self.query_one("#account-status", Static).update(detail if self.debug_mode else required)


        self.set_account_busy(False)
        web_missing = account.web_status in ("未提供", "已失效")
        self.query_one("#login", Button).display = web_missing
        self.query_one("#set-api-key", Button).display = not web_missing

    def set_account_busy(self, busy: bool) -> None:
        """busy 为真时禁止再次扫码或补 Key，避免验证/保存期间发生并发账号修改。"""
        self.query_one("#login", Button).disabled = busy
        self.query_one("#set-api-key", Button).disabled = busy

    def route_account(self, *, scan_if_missing: bool = False) -> None:
        """scan_if_missing 仅在首次恢复时自动扫码；后续失败保留操作入口，避免循环。"""
        self.update_account()
        web_missing = self.account.web_status in ("未提供", "已失效")
        if web_missing:
            if scan_if_missing:
                self.push_screen(LoginScreen(self.account), self.login_finished)
            return
        if self.account.key_status in ("未提供", "已失效"):
            self.push_screen(ApiKeyScreen(), self.key_submitted)
        else:
            self.push_screen(LibraryScreen(self.account, self.progress, home=True, debug_mode=self.debug_mode))

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """event 指定用户主动重试扫码或补充密钥。"""
        if event.button.id == "login":
            self.push_screen(LoginScreen(self.account), self.login_finished)
        elif event.button.id == "set-api-key":
            self.push_screen(ApiKeyScreen(), self.key_submitted)

    async def on_library_screen_key_required(self) -> None:
        """书架明确拒绝密钥时返回凭据修复流程，无需退出或再次扫码。"""
        if isinstance(self.screen, LibraryScreen):
            await self.pop_screen()
            self.route_account()

    def login_finished(self, credentials: Credentials | None) -> None:
        """新账号取消即退出；授权 credentials 在独立任务中验证并保存。"""
        if credentials is None:
            self.exit()
            return
        self.set_account_busy(True)
        self.query_one("#account-status", Static).update("已授权，正在验证并保存凭据…")
        self.run_worker(self.finish_login(credentials), group="account", exclusive=True)

    async def finish_login(self, credentials: Credentials) -> None:
        """保存 credentials 后直接进入书架或引导补充密钥，不重复扫码。"""
        await self.account.accept_login(credentials)
        self.route_account()

    def key_submitted(self, value: str | None) -> None:
        """取消 value 保留手动补充入口；已提交值只经后台验证，不回显。"""
        if value is not None:
            self.set_account_busy(True)
            self.run_worker(self.save_key(value), group="account", exclusive=True)

    async def save_key(self, value: str) -> None:
        """保存 value 后仅在密钥可用或待验证时进入书架，拒绝时保留重试入口。"""
        await self.account.set_api_key(value)
        self.update_account()
        if self.account.key_status in ("可用", "待验证") and self.account.web_status in ("可用", "待验证"):
            self.push_screen(LibraryScreen(self.account, self.progress, home=True, debug_mode=self.debug_mode))
