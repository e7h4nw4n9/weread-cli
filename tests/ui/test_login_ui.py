"""在界面边界验证取消扫码。"""

import asyncio

import httpx
from support.ui_harness import wait_until
from textual.widgets import Button, Input, Static

from weread_cli.account.account import AccountService
from weread_cli.account.credentials import Credentials, CredentialStore
from weread_cli.ui.app import WereadApp
from weread_cli.ui.library import LibraryScreen
from weread_cli.ui.login import ApiKeyScreen


def _api_key_input_ready(app: WereadApp) -> bool:
    """判断补 Key 弹窗已挂载且 #api-key 输入框已完成布局可点击。"""
    if not isinstance(app.screen, ApiKeyScreen):
        return False
    inputs = list(app.screen.query("#api-key").results(Input))
    return bool(inputs) and inputs[0].region.width > 0 and inputs[0].region.height > 0


async def test_cancel_stops_pending_login_request() -> None:
    """新账号取消自动扫码时停止长轮询并退出应用。"""
    polling = asyncio.Event()
    cancelled = asyncio.Event()

    async def respond(request: httpx.Request) -> httpx.Response:
        """根据 request 模拟等待中的扫码服务。"""
        if request.url.path == "/r/weread-skills":
            return httpx.Response(200)
        if request.url.path.endswith("getLoginUid"):
            return httpx.Response(200, json={"uid": "attempt"})
        polling.set()
        try:
            await asyncio.Future[None]()
        finally:
            cancelled.set()
        raise AssertionError("长轮询应被取消")

    account = AccountService(CredentialStore(), transport=httpx.MockTransport(respond))
    app = WereadApp(account=account, debug_mode=True)
    async with app.run_test(size=(80, 40)) as pilot:
        await asyncio.wait_for(polling.wait(), timeout=5)
        await pilot.press("escape")
        await asyncio.wait_for(cancelled.wait(), timeout=5)
        await wait_until(pilot, lambda: not app.is_running, description="取消扫码后应用退出")
        assert not app.is_running


async def test_user_can_supply_api_key_without_exposing_it() -> None:
    """已有网页会话缺少 Key 时自动引导隐藏输入，成功后显示书架而非重复扫码。"""

    def respond(request: httpx.Request) -> httpx.Response:
        """验证 request 使用了新密钥，然后返回可用状态。"""
        if request.url.path == "/api/userInfo":
            return httpx.Response(200, json={})
        assert request.headers["Authorization"] == "Bearer wrk-user-key"
        return httpx.Response(200, json={"errcode": 0})

    store = CredentialStore()
    store.save(Credentials(vid="reader", skey="session"))
    account = AccountService(store, transport=httpx.MockTransport(respond))
    app = WereadApp(account=account, debug_mode=True)
    async with app.run_test(size=(80, 40)) as pilot:
        await wait_until(
            pilot, lambda: _api_key_input_ready(app), description="弹出补充 API Key 页面并完成布局"
        )
        field = app.screen.query_one("#api-key", Input)
        assert field.password
        await pilot.click("#api-key")
        await pilot.press(*"wrk-user-key", "enter")
        await wait_until(
            pilot,
            lambda: (
                isinstance(app.screen, LibraryScreen)
                and "官方 API Key：可用"
                in str(app.screen.query_one("#library-status", Static).content)
            ),
            description="提交 API Key 后进入书架并更新状态",
        )
        status = str(app.screen.query_one("#library-status", Static).content)
        assert "官方 API Key：可用" in status
        assert "网页会话：可用" in status
        assert "wrk-user-key" not in status


async def test_successful_scan_updates_homepage_and_preserves_web_session() -> None:
    """扫码成功后即使没有官方密钥，网页会话仍可用。"""

    def respond(request: httpx.Request) -> httpx.Response:
        """为 request 返回独立编造的协议样本，不使用真实凭据。"""
        path = request.url.path
        if path == "/r/weread-skills":
            return httpx.Response(200)
        if path.endswith("getLoginUid"):
            return httpx.Response(200, json={"uid": "attempt"})
        if path.endswith("getLoginInfo"):
            return httpx.Response(200, json={"webLoginVid": "reader", "accessToken": "secret"})
        if path.endswith("apikeyGet"):
            return httpx.Response(200, json={})
        assert path == "/api/userInfo"
        return httpx.Response(200, json={"name": "读者"})

    account = AccountService(CredentialStore(), transport=httpx.MockTransport(respond))
    app = WereadApp(account=account, debug_mode=True)
    async with app.run_test(size=(80, 40)) as pilot:
        await wait_until(
            pilot,
            lambda: (
                isinstance(app.screen, ApiKeyScreen)
                and app.query_one("#debug-status", Static).display
                and "网页会话：可用" in str(app.query_one("#debug-status", Static).content)
            ),
            description="扫码完成后更新首页调试状态并弹出补 Key 页面",
        )
        debug_status = app.query_one("#debug-status", Static)
        assert debug_status.display
        assert debug_status.region.bottom == 40
        status = str(debug_status.content)
        assert "网页会话：可用" in status
        assert "官方 API Key：未提供" in status
        assert "secret" not in status
        assert "需要补充官方 API Key" in str(app.query_one("#account-status", Static).content)
        assert isinstance(app.screen, ApiKeyScreen)
        await pilot.press("escape")
        await wait_until(
            pilot,
            lambda: (
                not isinstance(app.screen, ApiKeyScreen) and app.query_one("#set-api-key").display
            ),
            description="取消补 Key 后返回默认首页并展示手动补 Key 入口",
        )
        assert app.query_one("#set-api-key").display
        assert not isinstance(app.screen, ApiKeyScreen)


async def test_expired_qr_can_be_replaced_in_place() -> None:
    """扫码过期后可在原界面获取新的二维码，不沿用旧 UID。"""
    attempts = 0
    expired = asyncio.Event()

    def respond(request: httpx.Request) -> httpx.Response:
        """按 request 为每次扫码生成不同 UID 并返回过期状态。"""
        nonlocal attempts
        if request.url.path == "/r/weread-skills":
            return httpx.Response(200)
        if request.url.path.endswith("getLoginUid"):
            attempts += 1
            return httpx.Response(200, json={"uid": f"attempt-{attempts}"})
        expired.set()
        return httpx.Response(200, json={"logicCode": "LOGIN_TIMEOUT"})

    account = AccountService(CredentialStore(), transport=httpx.MockTransport(respond))
    app = WereadApp(account=account, debug_mode=True)
    async with app.run_test(size=(80, 40)) as pilot:
        await asyncio.wait_for(expired.wait(), timeout=5)
        await wait_until(
            pilot,
            lambda: (
                any(
                    "过期" in str(widget.content)
                    for widget in app.screen.query("MessageHost Static").results(Static)
                )
                and app.screen.query_one("#retry", Button).display
                and app.screen.query_one("#retry", Button).region.width > 0
            ),
            description="等待二维码过期提示与可点击重试按钮出现",
        )
        await pilot.click(app.screen.query_one("#retry", Button))
        await wait_until(pilot, lambda: attempts == 2, description="点击重试后拉取新的二维码 UID")
        assert attempts == 2
