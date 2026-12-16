"""真实阅读界面中途失效的扫码恢复回归。"""

import asyncio
from pathlib import Path

import httpx
import pytest
from support.ui_harness import RecoveryServer, open_page, sync_app

from weread_cli.ui.graphics_screen import GraphicsScreen
from weread_cli.ui.library import LibraryScreen
from weread_cli.ui.login import LoginScreen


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
        await app.workers.wait_for_complete()
        await pilot.press("shift+right")
        await app.workers.wait_for_complete()
        assert screen.letter_spacing_scale == 1.2
        saved = store.load("reader", "1")
        assert saved is not None
        server.expired = True
        assert screen.resources is not None
        for path in screen.resources.paths.values():
            path.unlink()
        screen.resources = None
        screen.stylesheet = None
        screen.start_render()
        async with asyncio.timeout(20):
            while server.scans == 0:
                await pilot.pause(0.02)
            if mode == "cancel":
                while not isinstance(app.screen, LoginScreen):
                    await pilot.pause(0.02)
                await pilot.press("escape")
                await pilot.pause()
                assert app.is_running and app.recovery is not None
                server.cancel = False
                await pilot.click("#login")
            if mode == "repeat":
                while len(app.screen_stack) > 1 or app.recovery_loading:
                    await pilot.pause(0.02)
                assert app.recovery is not None and server.scans == 1
            elif mode == "different":
                while not isinstance(app.screen, LibraryScreen) or app.recovery is not None:
                    await pilot.pause(0.02)
                assert app.account.credentials.vid == "other"
            else:
                while not (
                    isinstance(app.screen, GraphicsScreen)
                    and app.screen is not screen
                    and app.recovery is None
                ):
                    await pilot.pause(0.02)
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
        async with asyncio.timeout(20):
            while not (
                server.scans == 1
                and isinstance(app.screen, GraphicsScreen)
                and not app.screen.rendering
                and app.recovery is None
            ):
                await pilot.pause(0.02)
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
        async with asyncio.timeout(15):
            while not server.writes or any(
                getattr(node, "syncing", False) for node in app.screen_stack
            ):
                await pilot.pause(0.02)
        assert screen.resources is not None
        for path in screen.resources.paths.values():
            path.unlink()
        screen.resources = None
        screen.start_render()
        async with asyncio.timeout(15):
            while screen.rendering:
                await pilot.pause(0.02)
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
        server.expired = True
        assert screen.resources is not None
        for path in screen.resources.paths.values():
            path.unlink()
        screen.resources = None
        screen.stylesheet = None
        screen.start_render()
        async with asyncio.timeout(5):
            while server.scans == 0:
                await pilot.pause(0.02)
            while len(app.screen_stack) > 1 or app.recovery_loading:
                await pilot.pause(0.02)
        assert len(app.screen_stack) == 1
        assert not app.recovery_loading
        assert app.recovery is not None
        assert server.scans == 1
