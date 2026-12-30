"""扫码及官方密钥输入界面。"""

import asyncio
from typing import ClassVar

import httpx
import qrcode  # type: ignore[import-untyped]  # 上游尚未提供类型标记。
from PIL import Image as PILImage
from textual.app import ComposeResult
from textual.binding import BindingType
from textual.containers import CenterMiddle, Vertical
from textual.geometry import Size
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Static
from textual_image.widget import AutoImage, SixelImage
from textual_image.widget import Image as TextualImage

from weread_cli.account.account import AccountService
from weread_cli.account.auth import LoginAttempt, LoginError
from weread_cli.account.browser_identity import detect_browser_identity
from weread_cli.account.credentials import Credentials
from weread_cli.terminal.terminal import has_graphics_protocol, terminal_capabilities
from weread_cli.ui.keybindings import LOGIN_BINDINGS
from weread_cli.ui.loading import LoadingState
from weread_cli.ui.navigation import SCROLLBAR_CONTENT_GAP, VERTICAL_SCROLLBAR_WIDTH
from weread_cli.ui.task_messages import MessageHost, report

MAX_QR_ROWS = 14
MIN_QR_ROWS = 6


def qr_text(url: str, *, border: int = 2) -> str:
    """把 url 编为半高字符二维码，border 控制白色静区宽度。"""
    code = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_L, border=border)
    code.add_data(url)
    code.make(fit=True)
    matrix = code.get_matrix()
    if len(matrix) % 2:
        matrix.append([False] * len(matrix))
    return "\n".join(
        "".join(
            " ▄▀█"[2 * top + bottom]
            for top, bottom in zip(matrix[row], matrix[row + 1], strict=True)
        )
        for row in range(0, len(matrix), 2)
    )


def qr_image(url: str, *, border: int = 2) -> PILImage.Image:
    """把 url 生成清晰的黑白二维码 PIL 图像，border 为静区模块数。"""
    code = qrcode.QRCode(
        error_correction=qrcode.constants.ERROR_CORRECT_L, border=border, box_size=8
    )
    code.add_data(url)
    code.make(fit=True)
    rendered: PILImage.Image = code.make_image(fill_color="black", back_color="white").convert(
        "RGB"
    )
    return rendered


def qr_box_size(screen_size: Size, cell_width: int, cell_height: int) -> tuple[int, int]:
    """根据父窗口 screen_size 与单元格像素 cell_width/cell_height 计算不超过上限的正方形二维码格数。"""
    max_cols = max(12, screen_size.width - 10)
    max_rows = max(MIN_QR_ROWS, min(MAX_QR_ROWS, screen_size.height - 12))
    ratio = cell_height / cell_width if cell_width > 0 and cell_height > 0 else 2.0
    rows = max_rows
    cols = max(12, round(rows * ratio))
    if cols > max_cols:
        cols = max_cols
        rows = max(MIN_QR_ROWS, round(cols / ratio))
        cols = min(max_cols, max(12, round(rows * ratio)))
    return cols, rows


class LoginScreen(ModalScreen[Credentials | None]):
    """居中弹窗显示受限尺寸二维码并管理本次登录的轮询生命周期。"""

    BINDINGS: ClassVar[list[BindingType]] = [*LOGIN_BINDINGS]
    DEFAULT_CSS = f"""
    LoginScreen {{ align: center middle; }}
    LoginScreen CenterMiddle {{ width: 100%; height: 100%; }}
    LoginScreen #login-dialog {{
        width: auto;
        min-width: 32;
        max-width: 90%;
        height: auto;
        max-height: 90%;
        padding: 1 1 1 2;
        border: round $accent;
        background: $surface;
        align: center middle;
        overflow-y: auto;
        scrollbar-size-vertical: {VERTICAL_SCROLLBAR_WIDTH};
    }}
    LoginScreen #login-dialog > * {{ margin-right: {SCROLLBAR_CONTENT_GAP}; }}
    LoginScreen #login-loading {{ height: 7; min-width: 24; }}
    LoginScreen Static {{ width: auto; height: auto; text-align: center; }}
    LoginScreen #login-title {{ margin-bottom: 1; }}
    LoginScreen #qr {{ color: black; background: white; display: none; }}
    LoginScreen #qr-image {{ display: none; }}
    LoginScreen Input {{ width: 100%; max-width: 30; display: none; margin-top: 1; }}
    LoginScreen Button {{ margin-top: 1; }}
    """

    def __init__(self, account: AccountService) -> None:
        """account 接收本次成功登录的账号。"""
        super().__init__()
        self.account = account
        self._otp: asyncio.Future[str] | None = None
        self.notice_version = 0
        self._qr_widget: AutoImage | SixelImage | None = None

    def compose(self) -> ComposeResult:
        """生成居中弹窗、加载态、二维码与验证码输入。"""
        with CenterMiddle():
            with Vertical(id="login-dialog"):
                yield Static("请用微信扫描二维码", id="login-title")
                yield LoadingState("正在获取二维码…", id="login-loading")
                yield Static("", id="qr", markup=False)
                yield Input(placeholder="手机上的四位验证码", id="otp", max_length=4)
                yield Button("重新扫码", id="retry")
        yield MessageHost()

    def on_mount(self) -> None:
        """进入界面后开始一次扫码尝试。"""
        self.start_login()

    def on_resize(self) -> None:
        """父窗口变化时按比例调整二维码最大显示尺寸。"""
        self._apply_qr_bounds()

    def on_unmount(self) -> None:
        """卸载弹窗时释放终端图形二维码缓冲区，防止残留图像。"""
        if self._qr_widget is not None:
            self._qr_widget.image = None

    def _apply_qr_bounds(self) -> None:
        """将图形二维码控件约束在不超过 MAX_QR_ROWS 且适配父窗口的正方形格数内。"""
        if self._qr_widget is None or not self._qr_widget.display:
            return
        capabilities = terminal_capabilities()
        cols, rows = qr_box_size(self.size, capabilities.cell_width, capabilities.cell_height)
        self._qr_widget.styles.width = cols
        self._qr_widget.styles.height = rows

    def _is_active(self) -> bool:
        """返回登录弹窗是否仍挂载于运行中的应用且位于屏幕栈内。"""
        return self.is_attached and self.app.is_running and self in self.app.screen_stack

    async def _show_qr(self, url: str) -> None:
        """优先用受限尺寸图形二维码展示 url，非图形环境回退紧凑半高字符。"""
        if not self._is_active():
            return
        qr = self.query_one("#qr", Static)
        if has_graphics_protocol():
            image = await asyncio.to_thread(qr_image, url)
            if not self._is_active():
                return
            if self._qr_widget is None:
                self._qr_widget = TextualImage(image, id="qr-image")
                await self.query_one("#login-dialog", Vertical).mount(self._qr_widget, before=qr)
                if not self._is_active():
                    self._qr_widget.image = None
                    return
            else:
                self._qr_widget.image = image
            qr.display = False
            self._qr_widget.display = True
            self._apply_qr_bounds()
        else:
            qr.update(qr_text(url))
            qr.display = True

    def _hide_qr(self) -> None:
        """隐藏二维码区域。"""
        if self._qr_widget is not None:
            self._qr_widget.image = None
            self._qr_widget.display = False
        if not self._is_active():
            return
        qr = self.query_one("#qr", Static)
        qr.update("")
        qr.display = False

    def start_login(self) -> None:
        """重试前取消旧轮询，只保留当前扫码尝试。"""
        self.notice_version = getattr(self.app, "account_notice_version", 0) + 1
        setattr(self.app, "account_notice_version", self.notice_version)  # noqa: B010
        self.run_worker(self.login(), group="qr", exclusive=True)

    async def login(self) -> None:
        """完成匿名扫码握手，退出界面时由 Textual 取消此任务。"""
        if not self._is_active():
            return
        version = self.notice_version
        loading = self.query_one("#login-loading", LoadingState)
        otp_input = self.query_one("#otp", Input)
        self._hide_qr()
        otp_input.display = False
        loading.show("正在获取二维码…")
        try:
            identity = await asyncio.to_thread(detect_browser_identity)
            if not self._is_active():
                return
            if identity.warning:
                self.notify(identity.warning, severity="warning")
            async with self.account.web_client(user_agent=identity.user_agent) as client:
                attempt = LoginAttempt(client)
                url = await attempt.start()
                if not self._is_active():
                    return
                await self._show_qr(url)
                if not self._is_active():
                    return
                loading.hide()
                report(self, "login", version, "等待扫码确认")
                otp = ""
                while True:
                    result = await attempt.poll(otp)
                    if not self._is_active():
                        return
                    report(self, "login", version, result.message)
                    if result.credentials is not None:
                        self.dismiss(result.credentials)
                        return
                    if result.needs_otp:
                        self._hide_qr()
                        otp_input.display = True
                        otp_input.value = ""
                        otp_input.focus()
                        self._otp = asyncio.get_running_loop().create_future()
                        # 手机验证码输入也受本次二维码的单调时钟期限约束。
                        async with asyncio.timeout_at(attempt.deadline):
                            otp = await self._otp
                        self._otp = None
                        if not self._is_active():
                            return
                        otp_input.display = False
                    else:
                        await asyncio.sleep(1.5)
                        if not self._is_active():
                            return
        except (LoginError, TimeoutError) as error:
            if not self._is_active():
                return
            loading.hide()
            self._hide_qr()
            report(
                self,
                "login",
                version,
                str(error) or "二维码已过期，请重新扫码。",
                finished=True,
                level="error",
            )
        except httpx.HTTPError:
            if not self._is_active():
                return
            loading.hide()
            report(
                self,
                "login",
                version,
                "无法连接登录服务，请检查网络后重新扫码。",
                finished=True,
                level="error",
            )
        except (ValueError, KeyError):
            if not self._is_active():
                return
            loading.hide()
            report(
                self,
                "login",
                version,
                "登录服务响应格式已变化，请稍后重试。",
                finished=True,
                level="error",
            )

    def on_input_submitted(self, event: Input.Submitted) -> None:
        """event 携带用户提交的手机验证码。"""
        value = event.value.strip()
        if len(value) != 4 or not value.isascii() or not value.isdecimal():
            self.notify("请输入四位数字验证码。", severity="error")
        elif self._otp is not None and not self._otp.done():
            self._otp.set_result(value)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """event 为重新扫码按钮操作。"""
        self.start_login()

    def action_cancel(self) -> None:
        """关闭扫码界面，同时取消绑定在本界面上的后台任务。"""
        report(self, "login", self.notice_version, "", cancelled=True)
        self.dismiss(None)


class ApiKeyScreen(ModalScreen[str | None]):
    """以居中自适应弹窗隐藏输入官方 API Key。"""

    BINDINGS: ClassVar[list[BindingType]] = [*LOGIN_BINDINGS]
    DEFAULT_CSS = f"""
    ApiKeyScreen {{ align: center middle; }}
    ApiKeyScreen CenterMiddle {{ width: 100%; height: 100%; }}
    ApiKeyScreen #api-key-dialog {{
        width: 70%;
        min-width: 34;
        max-width: 72;
        height: auto;
        max-height: 85%;
        padding: 1 1 1 2;
        border: round $accent;
        background: $surface;
        overflow-y: auto;
        scrollbar-size-vertical: {VERTICAL_SCROLLBAR_WIDTH};
    }}
    ApiKeyScreen Static {{
        width: 100%;
        height: auto;
        margin-bottom: 1;
        padding-right: {SCROLLBAR_CONTENT_GAP};
    }}
    ApiKeyScreen Input {{ width: 100%; margin-right: {SCROLLBAR_CONTENT_GAP}; }}
    """

    def compose(self) -> ComposeResult:
        """生成居中弹窗与隐藏输入框，不回显已保存的密钥。"""
        with CenterMiddle():
            with Vertical(id="api-key-dialog"):
                yield Static(
                    "网页会话与官方 API Key 分别验证。\n请在微信读书 App 设置中开通微信读书 Skill，获取 API Key 后在此补充。\n请填写官方 API Key。"
                )
                yield Input(placeholder="wrk-…", password=True, id="api-key")
        yield MessageHost()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        """event 提供待保存的官方密钥。"""
        value = event.value.strip()
        if not value.startswith("wrk-") or len(value) <= 4:
            self.notify("请输入以 wrk- 开头的完整 API Key。", severity="error")
            return
        event.input.value = ""
        self.dismiss(value)

    def action_cancel(self) -> None:
        """取消输入，不修改已有密钥。"""
        self.query_one(Input).value = ""
        self.dismiss(None)
