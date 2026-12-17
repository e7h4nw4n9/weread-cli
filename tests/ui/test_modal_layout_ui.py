"""验证统一居中 Loading、弹窗居中自适应尺寸与登录二维码最大尺寸上限。"""

import asyncio
from typing import Any

import httpx
import pytest
from support.ui_harness import wait_until
from textual.app import App
from textual.geometry import Size
from textual.screen import ModalScreen
from textual.widgets import LoadingIndicator, Static

from weread_cli.account.account import AccountService
from weread_cli.account.credentials import CredentialStore
from weread_cli.core.models import Chapter
from weread_cli.ui.catalogue import CatalogueScreen
from weread_cli.ui.loading import LoadingState
from weread_cli.ui.login import MAX_QR_ROWS, ApiKeyScreen, LoginScreen, qr_box_size


async def test_loading_state_shows_indicator_and_updates_label() -> None:
    """LoadingState 居中展示加载动画与对应文案，并支持显隐切换。"""
    app = App[None]()
    async with app.run_test(size=(80, 24)) as pilot:
        widget = LoadingState("正在加载测试…", id="probe-loading")
        await app.mount(widget)
        await pilot.pause()
        assert widget.display
        assert widget.query_one(LoadingIndicator)
        assert str(widget.query_one(".loading-label", Static).content) == "正在加载测试…"
        widget.show("正在切换…")
        assert (
            widget.display
            and str(widget.query_one(".loading-label", Static).content) == "正在切换…"
        )
        widget.hide()
        assert not widget.display


def test_qr_box_size_caps_maximum_and_scales_for_small_windows() -> None:
    """大窗口受 MAX_QR_ROWS 上限约束且近似正方形，小窗口按父级尺寸等比缩小。"""
    large_cols, large_rows = qr_box_size(Size(180, 60), 10, 20)
    assert large_rows == MAX_QR_ROWS
    assert large_cols <= 32
    assert abs(large_cols * 10 - large_rows * 20) <= 20

    small_cols, small_rows = qr_box_size(Size(36, 18), 10, 20)
    assert small_rows < large_rows
    assert small_cols < 36 and small_rows < 18


@pytest.mark.parametrize("size", [(120, 40), (50, 22)])
async def test_all_modals_center_and_fit_within_parent_window(size: tuple[int, int]) -> None:
    """size 覆盖常规与窄矮窗口，登录、密钥与目录弹窗均居中且不越界。"""
    width, height = size

    def respond(request: httpx.Request) -> httpx.Response:
        """响应 request 的扫码握手。"""
        if request.url.path == "/r/weread-skills":
            return httpx.Response(200)
        if request.url.path.endswith("getLoginUid"):
            return httpx.Response(200, json={"uid": "qr-uid"})
        return httpx.Response(200, json={})

    account = AccountService(CredentialStore(), transport=httpx.MockTransport(respond))
    chapters = [Chapter("1", "第一章"), Chapter("2", "第二章")]
    cases: list[tuple[ModalScreen[Any], str]] = [
        (LoginScreen(account), "#login-dialog"),
        (ApiKeyScreen(), "#api-key-dialog"),
        (CatalogueScreen(chapters, "1"), "#catalogue-dialog"),
    ]
    for modal, dialog_id in cases:
        app = App[None]()
        async with app.run_test(size=size) as pilot:
            await app.push_screen(modal)
            await pilot.pause()
            region = modal.query_one(dialog_id).region
            assert region.x >= 0 and region.y >= 0
            assert region.right <= width and region.bottom <= height
            assert abs((region.x + region.right) - width) <= 2
            assert abs((region.y + region.bottom) - height) <= 2


async def test_catalogue_and_api_key_dialogs_adapt_on_resize() -> None:
    """父窗口缩小时，目录与密钥弹窗自动按比例收缩并保持居中。"""
    chapters = [Chapter("1", "第一章"), Chapter("2", "第二章")]
    resize_cases: list[tuple[ModalScreen[Any], str, bool]] = [
        (CatalogueScreen(chapters, "1"), "#catalogue-dialog", True),
        (ApiKeyScreen(), "#api-key-dialog", False),
    ]
    for modal, dialog_id, shrinks_height in resize_cases:
        app = App[None]()
        async with app.run_test(size=(120, 40)) as pilot:
            await app.push_screen(modal)
            await pilot.pause()
            large = modal.query_one(dialog_id).region
            await pilot.resize_terminal(60, 20)
            await pilot.pause()
            small = modal.query_one(dialog_id).region
            assert small.width < large.width
            if shrinks_height:
                assert small.height < large.height
            assert small.right <= 60 and small.bottom <= 20
            assert abs((small.x + small.right) - 60) <= 2


async def test_login_graphical_qr_respects_max_size_resizes_and_cleans_up_on_unmount(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """图形终端中二维码受最大尺寸上限约束、随窗口收缩，卸载时主动清空图像缓冲。"""
    from textual_image.renderable.tgp import Image as TGPRenderable

    from weread_cli.terminal import terminal

    monkeypatch.setattr(terminal, "Image", TGPRenderable)
    terminal.set_terminal_cell_size(10, 20)

    def respond(request: httpx.Request) -> httpx.Response:
        """按 request 返回扫码 UID 并挂起轮询。"""
        if request.url.path == "/r/weread-skills":
            return httpx.Response(200)
        if request.url.path.endswith("getLoginUid"):
            return httpx.Response(200, json={"uid": "qr-uid"})
        return httpx.Response(200, json={})

    account = AccountService(CredentialStore(), transport=httpx.MockTransport(respond))
    app = App[None]()
    async with app.run_test(size=(140, 50)) as pilot:
        modal = LoginScreen(account)
        await app.push_screen(modal)
        await wait_until(
            pilot,
            lambda: (
                modal._qr_widget is not None
                and modal._qr_widget.display
                and modal._qr_widget.image is not None
            ),
            description="等待图形二维码挂载并显示",
        )
        qr_widget = modal._qr_widget
        assert qr_widget is not None and qr_widget.display
        assert qr_widget.image is not None
        large = qr_widget.region
        assert large.height == MAX_QR_ROWS
        await pilot.resize_terminal(44, 20)
        await wait_until(
            pilot,
            lambda: qr_widget.region.height < large.height and qr_widget.region.width < large.width,
            description="等待二维码随窗口缩放",
        )
        small = qr_widget.region
        assert small.height < large.height and small.width < large.width
        await pilot.press("escape")
        await wait_until(
            pilot,
            lambda: qr_widget.image is None,
            description="等待关闭登录弹窗后清空二维码图像",
        )
        assert qr_widget.image is None


async def test_login_modal_displays_centered_loading_while_fetching_qr() -> None:
    """获取二维码期间在弹窗内显示居中 loading 与对应文字，不弹右上角获取中卡片。"""
    gate = asyncio.Event()
    started = asyncio.Event()

    async def respond(request: httpx.Request) -> httpx.Response:
        """按 request 挂起 getLoginUid 以观察加载态。"""
        if request.url.path == "/r/weread-skills":
            return httpx.Response(200)
        if request.url.path.endswith("getLoginUid"):
            started.set()
            await gate.wait()
            return httpx.Response(200, json={"uid": "qr-uid"})
        return httpx.Response(200, json={})

    account = AccountService(CredentialStore(), transport=httpx.MockTransport(respond))
    app = App[None]()
    async with app.run_test(size=(100, 36)) as pilot:
        modal = LoginScreen(account)
        await app.push_screen(modal)
        await asyncio.wait_for(started.wait(), timeout=2)
        await wait_until(
            pilot,
            lambda: modal.query_one("#login-loading", LoadingState).display,
            description="等待获取二维码期间显示居中加载态",
        )
        loading = modal.query_one("#login-loading", LoadingState)
        assert loading.display
        assert "正在获取二维码" in str(loading.query_one(".loading-label", Static).content)
        assert not any(
            "正在获取二维码" in str(w.content)
            for w in modal.query("MessageHost Static").results(Static)
        )
        gate.set()
        await wait_until(
            pilot,
            lambda: not loading.display,
            description="等待获取二维码完成后隐藏加载态",
        )
        assert not loading.display
