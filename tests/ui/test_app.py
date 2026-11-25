"""通过真实启动与扫码界面验证缺失凭据时的路由。"""

import asyncio

import httpx
import pytest

from weread_tui.ui.app import WereadApp
from weread_tui.account.account import AccountService
from weread_tui.account.credentials import Credentials
from weread_tui.account.credentials import CredentialStore
from weread_tui.ui.login import LoginScreen


@pytest.mark.parametrize("expired", [False, True])
async def test_missing_or_expired_session_automatically_opens_qr(expired: bool) -> None:
    """expired 指定明确失效的旧凭据；两种情况自动扫码，取消退出。"""
    polling = asyncio.Event()
    async def respond(request: httpx.Request) -> httpx.Response:
        """外部认证可明确拒绝，匿名扫码维持等待，不涉及真实凭据。"""
        if request.url.path == "/api/userInfo":
            return httpx.Response(401)
        if request.method == "POST":
            return httpx.Response(200, json={})
        if request.url.path.endswith("getLoginUid"):
            return httpx.Response(200, json={"uid": "attempt"})
        if request.url.path.endswith("getLoginInfo"):
            polling.set()
            await asyncio.Future[None]()
        return httpx.Response(200)

    store = CredentialStore()
    if expired:
        store.save(Credentials(vid="old", skey="expired", api_key="wrk-valid"))
    app = WereadApp(account=AccountService(store, httpx.MockTransport(respond)))
    async with app.run_test(size=(80, 40)) as pilot:
        await asyncio.wait_for(polling.wait(), 2)
        assert isinstance(app.screen, LoginScreen)
        await pilot.press("escape")
        assert not app.is_running
