"""普通与调试模式的实际书架布局。"""

import json
import httpx
import pytest
from textual.widgets import Header, Footer, Label, Static
from weread_tui.ui.app import WereadApp
from weread_tui.ui.library import LibraryScreen
from weread_tui.account.account import AccountService
from weread_tui.account.credentials import Credentials, CredentialStore
from weread_tui.ui.sync_notice import SyncNotice


@pytest.mark.parametrize('debug', [False, True])
async def test_minimal_bookshelf_filters_and_aligns_titles(debug: bool) -> None:
    """debug 只控制诊断栏，不恢复装饰；固定图钉列保持书名对齐。"""
    def respond(request: httpx.Request) -> httpx.Response:
        """HTTP 提供两本书及明确不支持的条目，不探测逐书权限。"""
        if request.method == 'GET':
            return httpx.Response(200, json={})
        api = json.loads(request.content)['api_name']
        data = {'books': [{'bookId': '1', 'title': '置顶书', 'author': '隐藏作者', 'isTop': 1},
                          {'bookId': '2', 'title': '普通书', 'author': '隐藏作者'}],
                'albums': [{'albumInfo': {'albumId': '3', 'name': '有声书'}}], 'mp': {"count": 1}}
        return httpx.Response(200, json=data if api == '/shelf/sync' else {})
    credentials = CredentialStore()
    credentials.warning = ""
    credentials.save(Credentials(vid='reader', skey='session', api_key='key'))
    app = WereadApp(AccountService(credentials, httpx.MockTransport(respond)), debug_mode=debug)
    async with app.run_test(size=(80, 30), notifications=True) as pilot:
        await pilot.pause()
        assert isinstance(app.screen, LibraryScreen)
        assert not app.screen.query(Header) and not app.screen.query(Footer)
        titles = list(app.screen.query('.book-title').results(Label))
        assert [str(title.content) for title in titles] == ['置顶书', '普通书']
        assert titles[0].region.x == titles[1].region.x
        assert app.screen.query_one('#library-status', Static).display == debug
        assert not app.screen.query_one('#library-state', Static).display
        await pilot.press('?')
        await pilot.pause()
        assert any("j/k" in str(widget.content) for widget in app.screen.query("MessageHost Static").results(Static))


async def test_sync_notifications_deduplicate_only_background_failures() -> None:
    """通过应用公开消息入口验证结果通知，后台成功静默，手动请求不去重。"""
    credentials = CredentialStore()
    credentials.warning = ""
    credentials.save(Credentials(vid="reader", skey="session", api_key="key"))
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={}))
    app = WereadApp(AccountService(credentials, transport))
    async with app.run_test(notifications=True) as pilot:
        await pilot.pause(3.1)
        # 应用级结果消息通过统一浮层显示。
        app.post_message(SyncNotice('reader', '1', '同步成功', 'information', False))
        await pilot.pause()
        assert not app.screen.query("MessageHost Static")
        app.post_message(SyncNotice('reader', '1', '模拟同步失败', 'error', False))
        await pilot.pause()
        assert len(app.screen.query("MessageHost Static")) == 1
        app.post_message(SyncNotice('reader', '1', '模拟同步失败', 'error', False))
        await pilot.pause()
        assert len(app.screen.query("MessageHost Static")) == 1
        app.post_message(SyncNotice('reader', '1', '同步成功', 'information', True))
        await pilot.pause()
        assert len(app.screen.query("MessageHost Static")) == 2
        app.post_message(SyncNotice("reader", "1", "模拟同步失败", "error", False))
        await pilot.pause()
        assert len(app.screen.query("MessageHost Static")) == 3
