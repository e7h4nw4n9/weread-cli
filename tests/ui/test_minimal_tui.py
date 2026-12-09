"""普通与调试模式的实际书架布局。"""

import json

import httpx
import pytest
from textual.widgets import Footer, Header, Label, Static

from weread_cli.account.account import AccountService
from weread_cli.account.credentials import Credentials, CredentialStore
from weread_cli.ui.app import WereadApp
from weread_cli.ui.help_screen import HelpScreen
from weread_cli.ui.library import LibraryScreen
from weread_cli.ui.sync_notice import SyncNotice


@pytest.mark.parametrize("debug", [False, True])
async def test_minimal_bookshelf_filters_and_aligns_titles(debug: bool) -> None:
    """debug 只控制诊断栏，不恢复装饰；固定图钉列保持书名对齐。"""

    def respond(request: httpx.Request) -> httpx.Response:
        """HTTP 提供两本书及明确不支持的条目，不探测逐书权限。"""
        if request.method == "GET":
            return httpx.Response(200, json={})
        api = json.loads(request.content)["api_name"]
        data = {
            "books": [
                {"bookId": "1", "title": "置顶书", "author": "隐藏作者", "isTop": 1},
                {"bookId": "2", "title": "普通书", "author": "隐藏作者"},
            ],
            "albums": [{"albumInfo": {"albumId": "3", "name": "有声书"}}],
            "mp": {"count": 1},
        }
        return httpx.Response(200, json=data if api == "/shelf/sync" else {})

    credentials = CredentialStore()
    credentials.warning = ""
    credentials.save(Credentials(vid="reader", skey="session", api_key="key"))
    app = WereadApp(AccountService(credentials, httpx.MockTransport(respond)), debug_mode=debug)
    async with app.run_test(size=(80, 30), notifications=True) as pilot:
        await pilot.pause()
        assert isinstance(app.screen, LibraryScreen)
        assert not app.screen.query(Header) and not app.screen.query(Footer)
        titles = list(app.screen.query(".book-title").results(Label))
        assert [str(title.content) for title in titles] == ["置顶书", "普通书"]
        assert titles[0].region.x == titles[1].region.x
        assert app.screen.query_one("#library-status", Static).display == debug
        assert app.screen.query_one("#books").region.y == 0
        if debug:
            assert app.screen.query_one("#library-status", Static).region.bottom == 30
        assert not app.screen.query_one("#library-state", Static).display
        await pilot.press("?")
        await pilot.pause()
        assert isinstance(app.screen, HelpScreen)
        assert not app.screen.query(Header) and not app.screen.query(Footer)
        await pilot.press("escape")
        await pilot.pause()
        assert isinstance(app.screen, LibraryScreen)


async def test_bookshelf_shows_loading_then_displays_list_at_top_without_shift() -> None:
    """书架未加载完成时隐藏列表并居中显示 loading，完成后一次性显示且无顶部空白。"""
    import asyncio

    from weread_cli.ui.loading import LoadingState

    started = asyncio.Event()
    release = asyncio.Event()

    async def respond(request: httpx.Request) -> httpx.Response:
        """按 request 挂起书架响应以验证 loading 态与加载后位置。"""
        if request.method == "GET":
            return httpx.Response(200, json={})
        api = json.loads(request.content).get("api_name")
        if api != "/shelf/sync":
            return httpx.Response(200, json={})
        started.set()
        await release.wait()
        return httpx.Response(
            200,
            json={
                "books": [
                    {"bookId": "1", "title": "第一本书"},
                    {"bookId": "2", "title": "第二本书"},
                ]
            },
        )

    credentials = CredentialStore()
    credentials.warning = ""
    credentials.save(Credentials(vid="reader", skey="session", api_key="key"))
    app = WereadApp(AccountService(credentials, httpx.MockTransport(respond)), debug_mode=False)
    async with app.run_test(size=(80, 30)) as pilot:
        await asyncio.wait_for(started.wait(), timeout=2)
        await pilot.pause()
        assert isinstance(app.screen, LibraryScreen)
        loading = app.screen.query_one("#library-loading", LoadingState)
        assert loading.display
        assert "正在加载书架" in str(loading.query_one(".loading-label", Static).content)
        assert not app.screen.query_one("#books").display
        assert not app.screen.query_one("#library-state").display
        assert not any(
            "正在读取书架" in str(w.content)
            for w in app.screen.query("MessageHost Static").results(Static)
        )

        release.set()
        await pilot.pause()
        await asyncio.wait_for(app.workers.wait_for_complete(), timeout=5)
        assert not loading.display
        books = app.screen.query_one("#books")
        assert books.display and books.region.y == 0
        assert [str(label.content) for label in books.query(".book-title").results(Label)] == [
            "第一本书",
            "第二本书",
        ]
        assert not any(
            "书架已加载" in str(w.content)
            for w in app.screen.query("MessageHost Static").results(Static)
        )


async def test_sync_notifications_deduplicate_only_background_failures() -> None:
    """通过应用公开消息入口验证结果通知，后台成功静默，手动请求不去重。"""
    import asyncio

    credentials = CredentialStore()
    credentials.warning = ""
    credentials.save(Credentials(vid="reader", skey="session", api_key="key"))
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={}))
    app = WereadApp(AccountService(credentials, transport))
    async with app.run_test(notifications=True) as pilot:
        await pilot.pause()
        await asyncio.wait_for(app.workers.wait_for_complete(), timeout=5)
        await pilot.pause()
        # 应用级结果消息通过统一浮层显示。
        app.post_message(SyncNotice("reader", "1", "同步成功", "information", False))
        await pilot.pause()
        assert not app.screen.query("MessageHost Static")
        app.post_message(SyncNotice("reader", "1", "模拟同步失败", "error", False))
        await pilot.pause()
        assert len(app.screen.query("MessageHost Static")) == 1
        app.post_message(SyncNotice("reader", "1", "模拟同步失败", "error", False))
        await pilot.pause()
        assert len(app.screen.query("MessageHost Static")) == 1
        app.post_message(SyncNotice("reader", "1", "同步成功", "information", True))
        await pilot.pause()
        assert len(app.screen.query("MessageHost Static")) == 2
        app.post_message(SyncNotice("reader", "1", "模拟同步失败", "error", False))
        await pilot.pause()
        assert len(app.screen.query("MessageHost Static")) == 3
