"""真实阅读界面中途失效的扫码恢复回归。"""

import asyncio
from pathlib import Path

import httpx
import pytest
from support.ui_harness import (
    RecoveryServer,
    open_page,
    sync_app,
    wait_for_workers,
    wait_until,
)
from textual.screen import Screen

from weread_cli.account.credentials import Credentials
from weread_cli.ui.app import WereadApp
from weread_cli.ui.graphics_screen import GraphicsScreen
from weread_cli.ui.library import LibraryScreen
from weread_cli.ui.login import LoginScreen


def _repeat_recovery_settled(app: WereadApp) -> bool:
    """判断扫码拿到新会话后，持续失效触发的二次恢复也已收口回默认登录入口。"""
    return (
        app.account.credentials.skey == "fresh-session"
        and app.account.web_status == "已失效"
        and len(app.screen_stack) == 1
        and not app.recovery_loading
    )


def _trigger_session_expiry(server: RecoveryServer, screen: GraphicsScreen) -> None:
    """令 server 会话失效并清空 screen 本地图片资源缓存，迫使重排触发真实请求失效。"""
    server.expired = True
    assert screen.resources is not None
    for path in screen.resources.paths.values():
        path.unlink()
    screen.resources = None
    screen.stylesheet = None
    screen.start_render()


@pytest.mark.parametrize("mode", ["same", "different", "cancel", "repeat"])
async def test_session_recovery_preserves_position_and_has_no_login_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """mode 覆盖自动恢复、换账号、取消后手动恢复以及持续失效。"""
    server = RecoveryServer(
        "other" if mode == "different" else "reader", mode == "cancel", mode == "repeat"
    )
    async with sync_app(tmp_path, monkeypatch, server) as (app, pilot, store):
        screen = await open_page(app, pilot)
        await pilot.press("l")
        await wait_for_workers(app)
        await pilot.press("shift+right")
        await wait_for_workers(app)
        assert screen.letter_spacing_scale == 1.2
        saved = store.load("reader", "1")
        assert saved is not None
        _trigger_session_expiry(server, screen)
        await wait_until(pilot, lambda: server.scans > 0, timeout=20.0, description="触发扫码恢复")
        if mode == "cancel":
            await wait_until(
                pilot,
                lambda: isinstance(app.screen, LoginScreen),
                timeout=20.0,
                description="弹出扫码登录页",
            )
            await pilot.press("escape")
            await wait_until(
                pilot,
                lambda: not isinstance(app.screen, LoginScreen),
                timeout=5.0,
                description="取消并关闭扫码登录页",
            )
            assert app.is_running and app.recovery is not None
            server.cancel = False
            await pilot.click("#login")
        if mode == "repeat":
            await wait_until(
                pilot,
                lambda: _repeat_recovery_settled(app),
                timeout=20.0,
                description="持续失效恢复收口回默认登录入口",
            )
            assert app.account.credentials.skey == "fresh-session"
            assert app.account.web_status == "已失效"
            assert app.recovery is not None and server.scans == 1
        elif mode == "different":
            await wait_until(
                pilot,
                lambda: isinstance(app.screen, LibraryScreen) and app.recovery is None,
                timeout=20.0,
                description="换账号恢复至书架",
            )
            assert app.account.credentials.vid == "other"
        else:
            await wait_until(
                pilot,
                lambda: (
                    isinstance(app.screen, GraphicsScreen)
                    and app.screen is not screen
                    and app.recovery is None
                ),
                timeout=20.0,
                description="同账号恢复至原图形书页",
            )
            assert isinstance(app.screen, GraphicsScreen)
            assert app.screen.reading_anchor == saved.anchor
            assert app.screen.letter_spacing_scale == 1.2
            assert app.account.credentials.api_key == "key"
        assert store.load("reader", "1") == saved
        assert server.scans == (2 if mode == "cancel" else 1)


@pytest.mark.parametrize("fault", ["images", "stylesheet", "body"])
async def test_first_load_expiry_restores_original_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    """fault 选择真实 HTTP 失效点，首次书页未显示时仍恢复原目标。"""
    server = RecoveryServer(fault=fault)
    server.expired = True
    async with sync_app(tmp_path, monkeypatch, server) as (app, pilot, _store):
        await pilot.press("enter")
        await wait_until(
            pilot,
            lambda: (
                server.scans == 1
                and isinstance(app.screen, GraphicsScreen)
                and not app.screen.rendering
                and app.recovery is None
            ),
            timeout=20.0,
            description="首次加载失效恢复至目标章",
        )
        assert isinstance(app.screen, GraphicsScreen)
        assert app.screen.document.chapter.uid == "2"
        assert app.screen.resources is not None and not app.screen.resources.missing
        assert app.account.credentials.skey == "fresh-session"
        assert not server.writes


async def test_normal_sync_cookie_rotation_does_not_reopen_qr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """正常同步轮换认证后，再取未缓存图片继续使用新Cookie，不依赖再次续期。"""

    class RotatingServer(RecoveryServer):
        """只在 HTTP 边界模拟正常 Set-Cookie 轮换。"""

        renewals = 0
        rotated = False

        async def respond(self, request: httpx.Request) -> httpx.Response:
            """核对后续图片请求确实携带新认证，而非依赖重新扫码。"""
            if request.url.path == "/web/book/read" and not self.rotated:
                return httpx.Response(200, json={"errCode": -2012})
            if request.url.path == "/web/login/renewal":
                self.renewals += 1
                self.rotated = True
                return httpx.Response(
                    200,
                    json={"errCode": -12013},
                    headers={
                        "Set-Cookie": "wr_skey=rotated; Domain=.weread.qq.com; Path=/; Secure"
                    },
                )
            if request.url.path == "/web/book/chapterInfos" and self.rotated:
                assert "wr_skey=rotated" in request.headers.get("cookie", "")
                assert request.headers["X-Skey"] == "rotated"
            return await super().respond(request)

    server = RotatingServer()
    async with sync_app(tmp_path, monkeypatch, server) as (app, pilot, _store):
        screen = await open_page(app, pilot)
        await pilot.press("l", "s")
        await wait_until(
            pilot,
            lambda: (
                bool(server.writes)
                and not any(getattr(node, "syncing", False) for node in app.screen_stack)
            ),
            timeout=15.0,
            description="等待手动同步与 Cookie 轮换完成",
        )
        assert screen.resources is not None
        for path in screen.resources.paths.values():
            path.unlink()
        screen.resources = None
        screen.start_render()
        await wait_until(
            pilot, lambda: not screen.rendering, timeout=15.0, description="等待图片重拉与重排完成"
        )
        assert server.scans == 0 and server.renewals == 1
        assert screen.resources is not None and not screen.resources.missing
        saved = app.account.store.load().session.cookies
        assert any(cookie["name"] == "wr_skey" and cookie["value"] == "rotated" for cookie in saved)


async def test_repeat_session_expiry_not_dropped_before_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """刷新回调滞后于快速扫码恢复时，二次失效不应被 recovery_loading 吞掉。"""
    server = RecoveryServer("reader", repeat=True)
    async with sync_app(tmp_path, monkeypatch, server) as (app, pilot, _store):
        screen = await open_page(app, pilot)
        deferred_callbacks: list[tuple[object, tuple[object, ...], dict[str, object]]] = []

        # 拦截应用级刷新回调，模拟 CI 刷新调度滞后于快速扫码恢复。
        def defer_refresh(callback: object, *args: object, **kwargs: object) -> bool:
            deferred_callbacks.append((callback, args, kwargs))
            return True

        monkeypatch.setattr(app, "call_after_refresh", defer_refresh)
        _trigger_session_expiry(server, screen)
        await wait_until(pilot, lambda: server.scans > 0, timeout=5.0, description="触发扫码恢复")
        await wait_until(
            pilot,
            lambda: _repeat_recovery_settled(app),
            timeout=5.0,
            description="二次失效收口回默认登录入口",
        )
        assert len(app.screen_stack) == 1
        assert not app.recovery_loading
        assert app.account.credentials.skey == "fresh-session"
        assert app.account.web_status == "已失效"
        assert app.recovery is not None
        assert server.scans == 1


async def test_app_shutdown_during_finish_login_does_not_fail_with_no_matches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """登录收尾恰逢应用开始关闭且默认屏幕节点已卸载时，不应抛出 NoMatches。"""
    apikey_entered = asyncio.Event()
    shutdown_started = asyncio.Event()
    finish_login_done = asyncio.Event()
    default_screen_holder: list[Screen[object]] = []

    class ShutdownRaceServer(RecoveryServer):
        """在扫码后 apikeyGet 边界等待应用进入关闭并卸载 #app-loading 后放行响应。"""

        async def respond(self, request: httpx.Request) -> httpx.Response:
            """复现 finish_login 在 _close_all 拆完默认屏幕节点后醒来的关闭期竞态。"""
            if self.scans > 0 and request.url.path.endswith("apikeyGet"):
                apikey_entered.set()
                await shutdown_started.wait()
                default_screen = default_screen_holder[0]
                async with asyncio.timeout(5):
                    while default_screen.is_attached and list(default_screen.query("#app-loading")):
                        await asyncio.sleep(0)
            return await super().respond(request)

    server = ShutdownRaceServer("reader", repeat=True)
    async with sync_app(tmp_path, monkeypatch, server) as (app, pilot, _store):
        default_screen_holder.append(app.screen_stack[0])
        original_finish_login = app.finish_login

        async def tracked_finish_login(credentials: Credentials) -> None:
            """在 finish_login 结束时发出信号，确保关闭流程不会提前取消该任务。"""
            try:
                await original_finish_login(credentials)
            finally:
                finish_login_done.set()

        monkeypatch.setattr(app, "finish_login", tracked_finish_login)
        screen = await open_page(app, pilot)
        _trigger_session_expiry(server, screen)
        async with asyncio.timeout(5):
            await apikey_entered.wait()
        original_close_messages = app._close_messages

        # _close_all 卸载完默认屏幕节点后，等待 finish_login 跑完 accept_login 与关闭态守卫，
        # 再放行 _close_messages 触发 workers.cancel_all，消除线程池调度导致的亚毫秒级取消竞态。
        async def synchronized_close_messages(wait: bool = True) -> None:
            """等待 finish_login 收口后再关闭消息循环，保留真实 _close_all 关闭顺序。"""
            async with asyncio.timeout(5):
                await finish_login_done.wait()
            await original_close_messages(wait=wait)

        monkeypatch.setattr(app, "_close_messages", synchronized_close_messages)
        shutdown_started.set()
    # 确认 accept_login 已完整保存新会话并真正经过 finish_login 的关闭态守卫，而非中途被取消。
    assert app.account.credentials.skey == "fresh-session"
