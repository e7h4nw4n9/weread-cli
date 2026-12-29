"""通过真实启动与扫码界面验证缺失凭据时的路由。"""

import asyncio
import io
import json
from pathlib import Path

import httpx
import pytest
from PIL import Image
from support.ui_harness import wait_for_library, wait_for_page, wait_for_workers, wait_until
from textual.widgets import ListView
from textual_image.renderable.tgp import Image as TGPRenderable

from weread_cli.account.account import AccountService
from weread_cli.account.credentials import Credentials, CredentialStore
from weread_cli.storage.progress import ProgressStore
from weread_cli.terminal import terminal
from weread_cli.ui.app import WereadApp
from weread_cli.ui.graphics_screen import GraphicsScreen
from weread_cli.ui.library import LibraryScreen
from weread_cli.ui.login import LoginScreen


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


class _CountingTransport(httpx.AsyncBaseTransport):
    """包装 MockTransport 统计连接池关闭次数，在公开传输边界核验连接释放。"""

    def __init__(self, handler: httpx.MockTransport) -> None:
        """handler 处理响应，aclose_calls 累计连接池关闭次数。"""
        self._handler = handler
        self.aclose_calls = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        """转发 request 至受控 MockTransport。"""
        return await self._handler.handle_async_request(request)

    async def aclose(self) -> None:
        """累计一次底层连接池关闭。"""
        self.aclose_calls += 1


@pytest.mark.parametrize("lifecycle_event", ["quit", "library_exit", "logout", "session_expired"])
async def test_app_closes_provider_http_pools_on_quit_logout_and_session_expiry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    lifecycle_event: str,
) -> None:
    """lifecycle_event 覆盖阅读页退出、书架退出、退出登录与会话失效重建；四条路径均显式释放旧数据提供者连接池。"""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(terminal, "Image", TGPRenderable)

    fixture = json.loads((Path(__file__).parents[1] / "fixtures/chapter.json").read_text())
    picture = io.BytesIO()
    Image.new("RGB", (8, 8), "red").save(picture, format="PNG")
    png_bytes = picture.getvalue()
    expired = False

    async def respond(request: httpx.Request) -> httpx.Response:
        """提供书架、目录、正文、插图与登录校验响应，并按 expired 触发会话失效。"""
        path = request.url.path
        if path == "/api/userInfo":
            return httpx.Response(200, json={})
        if path == "/r/weread-skills":
            return httpx.Response(200, text="")
        if path.endswith("getLoginUid"):
            return httpx.Response(200, json={"uid": "qr-uid"})
        if path.endswith("getLoginInfo"):
            await asyncio.sleep(0.02)
            return httpx.Response(200, json={})
        if path in ("/web/login/renewal", "/api/skills/apikeyGet"):
            return httpx.Response(
                200,
                json={"errCode": -2012} if expired else {"validKey": True, "apikey": "wrk-test"},
            )
        if path.startswith("/web/reader/"):
            state = {
                "reader": {
                    "psvts": "ps-1",
                    "bookInfo": {"bookId": "1"},
                    "currentChapter": {"chapterUid": 2},
                }
            }
            return httpx.Response(
                200, text=f"<script>window.__INITIAL_STATE__={json.dumps(state)};</script>"
            )
        if path.startswith("/web/book/chapter/"):
            endpoint = path.rsplit("/", 1)[1]
            if endpoint == "e_2":
                return httpx.Response(200, json={"errCode": -2012} if expired else {})
            return httpx.Response(
                200, text=str(fixture["parts"][("e_0", "e_1", "e_3").index(endpoint)])
            )
        if path == "/web/book/chapterInfos":
            return httpx.Response(
                200, json={"errCode": -2012} if expired else [{"bookId": "1", "updated": []}]
            )
        if request.url.host == "res.weread.qq.com":
            return httpx.Response(200, content=png_bytes)
        data = json.loads(request.content)
        api = data["api_name"]
        if api == "/shelf/sync":
            return httpx.Response(200, json={"books": [{"bookId": "1", "title": "连接池测试书"}]})
        if api == "/book/chapterinfo":
            return httpx.Response(
                200, json={"chapters": [{"chapterUid": 2, "title": "第一章", "level": 1}]}
            )
        if api == "/book/getprogress":
            return httpx.Response(200, json={"bookId": "1", "book": {}})
        return httpx.Response(200, json={})

    transport = _CountingTransport(httpx.MockTransport(respond))
    store = CredentialStore()
    store.save(Credentials(vid="reader", skey="session", api_key="wrk-test"))
    app = WereadApp(
        AccountService(store, transport), progress=ProgressStore(tmp_path / "progress.sqlite3")
    )

    async with app.run_test(size=(100, 40)) as pilot:
        await wait_until(
            pilot,
            lambda: (
                isinstance(app.screen, LibraryScreen)
                and not app.screen.loading_books
                and app.screen.query_one("#books", ListView).display
            ),
            timeout=10.0,
            description="书架完成初始加载",
        )
        await wait_for_workers(app, 5)
        library = app.screen
        assert isinstance(library, LibraryScreen)
        provider = library.provider

        await pilot.press("enter")
        await wait_for_page(app, pilot)

        before_close = transport.aclose_calls
        if lifecycle_event == "quit":
            await app.action_quit()
            await wait_until(
                pilot,
                lambda: not app.is_running,
                timeout=5.0,
                description="应用退出停止运行",
            )
        elif lifecycle_event == "library_exit":
            await pilot.press("escape")
            await wait_for_library(app, pilot, wait_workers=False, timeout=5.0)
            await pilot.press("q")
            await wait_until(
                pilot,
                lambda: not app.is_running,
                timeout=5.0,
                description="书架退出停止运行",
            )
        elif lifecycle_event == "logout":
            await app.logout()
            await wait_until(
                pilot,
                lambda: (
                    isinstance(app.screen, LoginScreen)
                    and transport.aclose_calls >= before_close + 2
                ),
                timeout=5.0,
                description="退出登录切回登录屏并释放连接池",
            )
        else:
            expired = True
            graphic = app.screen
            assert isinstance(graphic, GraphicsScreen)
            graphic.stylesheet = None
            graphic.prefer_cache = False
            graphic.start_render()
            await wait_until(
                pilot,
                lambda: (
                    isinstance(app.screen, LoginScreen)
                    and transport.aclose_calls >= before_close + 2
                ),
                timeout=10.0,
                description="会话失效切回登录屏并释放连接池",
            )

        after_event = transport.aclose_calls
        # 网关连接池与网页会话连接池在事件触发时已关闭释放。
        assert after_event >= before_close + 2
        # 再次调用 provider.aclose() 不产生额外关闭，证实旧连接池已全部释放。
        await provider.aclose()
        assert transport.aclose_calls == after_event
        if app.is_running and isinstance(app.screen, LoginScreen):
            await pilot.press("escape")
            await pilot.pause()


async def test_app_resume_reading_closes_standalone_provider_on_leaving_book(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """会话失效后经 resume_reading 恢复阅读时创建的独立 WereadProvider，在按 Esc 离书返回书架时必须释放连接池。"""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(terminal, "Image", TGPRenderable)

    fixture = json.loads((Path(__file__).parents[1] / "fixtures/chapter.json").read_text())
    expired = False

    async def respond(request: httpx.Request) -> httpx.Response:
        """支持首次打开、触发会话失效与重新登录后经 resume_reading 恢复阅读。"""
        path = request.url.path
        if path == "/api/userInfo":
            return httpx.Response(200, json={})
        if path == "/r/weread-skills":
            return httpx.Response(200, text="")
        if path.endswith("getLoginUid"):
            return httpx.Response(200, json={"uid": "qr-uid"})
        if path.endswith("getLoginInfo"):
            await asyncio.sleep(0.02)
            return httpx.Response(200, json={})
        if path in ("/web/login/renewal", "/api/skills/apikeyGet"):
            return httpx.Response(
                200,
                json={"errCode": -2012} if expired else {"validKey": True, "apikey": "wrk-test"},
            )
        if path.startswith("/web/reader/"):
            state = {
                "reader": {
                    "psvts": "ps-1",
                    "bookInfo": {"bookId": "1"},
                    "currentChapter": {"chapterUid": 2},
                }
            }
            return httpx.Response(
                200, text=f"<script>window.__INITIAL_STATE__={json.dumps(state)};</script>"
            )
        if path.startswith("/web/book/chapter/"):
            endpoint = path.rsplit("/", 1)[1]
            if endpoint == "e_2":
                return httpx.Response(200, json={"errCode": -2012} if expired else {})
            return httpx.Response(
                200, text=str(fixture["parts"][("e_0", "e_1", "e_3").index(endpoint)])
            )
        if path == "/web/book/chapterInfos":
            return httpx.Response(
                200, json={"errCode": -2012} if expired else [{"bookId": "1", "updated": []}]
            )
        data = json.loads(request.content)
        api = data["api_name"]
        if api == "/shelf/sync":
            return httpx.Response(
                200, json={"books": [{"bookId": "1", "title": "恢复连接池测试书"}]}
            )
        if api == "/book/chapterinfo":
            return httpx.Response(
                200, json={"chapters": [{"chapterUid": 2, "title": "第一章", "level": 1}]}
            )
        if api == "/book/getprogress":
            return httpx.Response(200, json={"bookId": "1", "book": {}})
        return httpx.Response(200, json={})

    transport = _CountingTransport(httpx.MockTransport(respond))
    store = CredentialStore()
    store.save(Credentials(vid="reader", skey="session", api_key="wrk-test"))
    app = WereadApp(
        AccountService(store, transport), progress=ProgressStore(tmp_path / "progress.sqlite3")
    )

    async with app.run_test(size=(100, 40)) as pilot:
        await wait_until(
            pilot,
            lambda: (
                isinstance(app.screen, LibraryScreen)
                and not app.screen.loading_books
                and app.screen.query_one("#books", ListView).display
            ),
            timeout=10.0,
            description="书架完成初始加载",
        )
        await wait_for_workers(app, 5)
        await pilot.press("enter")
        await wait_for_page(app, pilot)

        # 触发网页会话失效并进入扫码界面。
        expired = True
        graphic = app.screen
        assert isinstance(graphic, GraphicsScreen)
        graphic.stylesheet = None
        graphic.prefer_cache = False
        graphic.start_render()
        await wait_until(
            pilot,
            lambda: isinstance(app.screen, LoginScreen),
            timeout=10.0,
            description="触发网页会话失效进入扫码界面",
        )

        # 模拟扫码恢复同一账号，由 resume_reading 创建独立 provider 打开阅读页。
        expired = False
        app.screen.dismiss(Credentials(vid="reader", skey="fresh-session", api_key="wrk-test"))
        await wait_until(
            pilot,
            lambda: (
                isinstance(app.screen, GraphicsScreen)
                and app.screen.picture.image is not None
                and not app.screen.rendering
                and app.recovery is None
            ),
            timeout=15.0,
            description="扫码恢复后重新进入图形阅读页",
        )

        from weread_cli.ui.reader import ReaderScreen

        library = next(screen for screen in app.screen_stack if isinstance(screen, LibraryScreen))
        reader = next(screen for screen in app.screen_stack if isinstance(screen, ReaderScreen))
        resumed_provider = reader.provider
        assert resumed_provider is not library.provider

        before_escape = transport.aclose_calls
        await pilot.press("escape")
        await wait_for_library(app, pilot, wait_workers=False, timeout=5.0)
        await wait_until(
            pilot,
            lambda: transport.aclose_calls >= before_escape + 2,
            timeout=5.0,
            description="离书返回书架后释放独立 provider 连接池",
        )

        after_escape = transport.aclose_calls
        assert after_escape >= before_escape + 2
        # 独立 provider 已关闭，再次 aclose 不应产生额外关闭。
        await resumed_provider.aclose()
        assert transport.aclose_calls == after_escape
