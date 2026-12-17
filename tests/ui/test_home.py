"""通过真实界面、HTTP 与本地文件验证账号恢复和书架首页。"""

import json
from pathlib import Path

import httpx
import pytest
from support.ui_harness import wait_for_library, wait_for_page, wait_until
from textual.widgets import Label, ListView, Static

from weread_cli.account.account import AccountService
from weread_cli.account.credentials import Credentials, CredentialStore
from weread_cli.ui.app import WereadApp
from weread_cli.ui.library import LibraryScreen


def _api_key_ready(app: WereadApp) -> bool:
    """判断补 Key 弹窗已挂载且 #api-key 输入框已完成布局可点击。"""
    from textual.widgets import Input

    from weread_cli.ui.login import ApiKeyScreen

    if not isinstance(app.screen, ApiKeyScreen):
        return False
    inputs = list(app.screen.query("#api-key").results(Input))
    return bool(inputs) and inputs[0].region.width > 0 and inputs[0].region.height > 0


def _shelf_ready(app: WereadApp, *, allow_empty: bool = False) -> bool:
    """判断应用已进入书架且初始书单加载完成。"""
    if not isinstance(app.screen, LibraryScreen) or app.screen.loading_books:
        return False
    shelf = app.screen.query_one("#books", ListView)
    if allow_empty:
        return shelf.display or app.screen.query_one("#library-state", Static).display
    return shelf.display


async def test_saved_account_opens_bookshelf_without_welcome_or_button() -> None:
    """有效凭据恢复后直接显示本人书架，不需要点击中间按钮。"""

    def respond(request: httpx.Request) -> httpx.Response:
        """request 经过真实认证与书架入口，数据只使用合成样本。"""
        if request.url.path == "/api/userInfo":
            return httpx.Response(200, json={"name": "测试读者"})
        api = json.loads(request.content)["api_name"]
        return httpx.Response(
            200,
            json={"books": [{"bookId": "1", "title": "首页测试书"}]}
            if api == "/shelf/sync"
            else {},
        )

    store = CredentialStore()
    store.save(Credentials(vid="reader", skey="test-session", api_key="wrk-test"))
    app = WereadApp(account=AccountService(store, httpx.MockTransport(respond)))
    async with app.run_test(size=(100, 40)) as pilot:
        await wait_until(pilot, lambda: _shelf_ready(app), description="等待恢复账号后加载书架")
        assert isinstance(app.screen, LibraryScreen)
        assert [
            str(label.content) for label in app.screen.query("#books Label").results(Label)
        ] == ["首页测试书"]
        assert not app.query("#welcome") and not app.query("#bookshelf")
        assert not app.screen.query("#chapters")
        await pilot.press("q")
        await wait_until(pilot, lambda: not app.is_running, description="按 q 后应用退出")
        assert not app.is_running


async def test_pinned_books_use_latest_real_reading_time_and_account_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """tmp_path 隔离真实进度；置顶优先，更新时间不参与，缺失/同时间保留源顺序。"""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    from weread_cli.core.models import Book, Chapter, ChapterDocument
    from weread_cli.core.positions import ContentAnchor
    from weread_cli.storage.progress import ProgressStore

    books = [
        {"bookId": "missing", "title": "缺时间", "updateTime": 999999},
        {"bookId": "cloud", "title": "云端最近", "readUpdateTime": 300},
        {"bookId": "pin-old", "title": "旧置顶", "isTop": 1, "readUpdateTime": 10},
        {"bookId": "local", "title": "本地最近", "readUpdateTime": 20},
        {"bookId": "pin-new", "title": "新置顶", "isTop": 1, "readUpdateTime": 200},
        {"bookId": "tie", "title": "同时间", "readUpdateTime": 300},
    ]

    def respond(request: httpx.Request) -> httpx.Response:
        """真实 HTTP 入口提供有置顶及时间的合成书架。"""
        if request.url.path == "/api/userInfo":
            return httpx.Response(200, json={})
        api = json.loads(request.content)["api_name"]
        return httpx.Response(200, json={"books": books} if api == "/shelf/sync" else {})

    progress = ProgressStore(tmp_path / "progress.sqlite3")
    for account, book_id, timestamp in [("reader", "local", 400), ("other", "missing", 1000)]:
        document = ChapterDocument(
            Book(account, book_id, "测试书"), Chapter("1", "正文"), "正文", "txt"
        )
        progress.save(document, ContentAnchor("r1", 0, document.revision), updated_at=timestamp)
    credentials = CredentialStore()
    credentials.save(Credentials(vid="reader", skey="test-session", api_key="wrk-test"))
    app = WereadApp(AccountService(credentials, httpx.MockTransport(respond)), progress)
    async with app.run_test(size=(100, 40)) as pilot:
        await wait_until(pilot, lambda: _shelf_ready(app), description="等待置顶与阅读时间排序加载")
        labels = [str(label.content) for label in app.screen.query("#books Label").results(Label)]
        assert labels == ["新置顶", "旧置顶", "本地最近", "云端最近", "同时间", "缺时间"]


@pytest.mark.parametrize("account_id", ["reader", "other"])
async def test_offline_restore_keeps_only_own_cached_shelf(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    account_id: str,
) -> None:
    """account_id 区分缓存所有者；离线不强制扫码，也不显示其他账号缓存。"""
    from weread_cli.storage.progress import ProgressStore
    from weread_cli.weread.provider import WereadProvider

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    first = Credentials(vid="reader", skey="session", api_key="wrk-first")
    online = WereadProvider(
        first,
        httpx.MockTransport(
            lambda request: httpx.Response(
                200, json={"books": [{"bookId": "1", "title": "本账号缓存书"}]}
            )
        ),
        cache_reads=True,
    )
    await online.get_bookshelf()

    def disconnected(request: httpx.Request) -> httpx.Response:
        """所有实际 HTTP 请求均连接失败，不能伪造明确鉴权拒绝。"""
        raise httpx.ConnectError("offline", request=request)

    store = CredentialStore()
    store.save(Credentials(vid=account_id, skey="session", api_key="wrk-offline"))
    app = WereadApp(
        AccountService(store, httpx.MockTransport(disconnected)),
        ProgressStore(tmp_path / "progress.sqlite3"),
        debug_mode=True,
    )
    async with app.run_test(size=(100, 40)) as pilot:
        await wait_until(
            pilot,
            lambda: _shelf_ready(app, allow_empty=True),
            description="等待离线恢复书架状态收口",
        )
        assert isinstance(app.screen, LibraryScreen)
        status = str(app.screen.query_one("#library-status", Static).content)
        assert "离线" in status and "待验证" in status and "已失效" not in status
        labels = [str(label.content) for label in app.screen.query("#books Label").results(Label)]
        assert labels == (["本账号缓存书"] if account_id == "reader" else [])
        assert store.load().skey == "session"


@pytest.mark.parametrize("removed_chapter", [False, True])
@pytest.mark.parametrize("progress_unavailable", [False, True])
async def test_return_from_reading_updates_sort_and_keeps_selected_book(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    removed_chapter: bool,
    progress_unavailable: bool,
) -> None:
    """removed_chapter/进度网络故障仅影响续读；临时存储验证首章回退、旧记录保留及排序。"""
    from textual_image.renderable.tgp import Image as TGPRenderable

    from weread_cli.storage.progress import ProgressStore
    from weread_cli.terminal import terminal
    from weread_cli.ui.graphics_screen import GraphicsScreen

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(terminal, "Image", TGPRenderable)
    fixture = json.loads((Path(__file__).parents[1] / "fixtures/chapter.json").read_text())

    def respond(request: httpx.Request) -> httpx.Response:
        """完整外部 HTTP 返回实际解码所需原文，进度只从真实阅读动作保存。"""
        path = request.url.path
        if path == "/api/userInfo":
            return httpx.Response(200, json={})
        if path.startswith("/web/reader/"):
            return httpx.Response(
                200,
                text="window.__INITIAL_STATE__="
                + json.dumps(
                    {
                        "reader": {
                            "psvts": "state",
                            "bookInfo": {"bookId": "2"},
                            "currentChapter": {"chapterUid": 2},
                        }
                    }
                ),
            )
        if path.startswith("/web/book/chapter/"):
            endpoint = path.rsplit("/", 1)[1]
            if endpoint == "e_2":
                return httpx.Response(200, json={})
            return httpx.Response(200, text=fixture["parts"][("e_0", "e_1", "e_3").index(endpoint)])
        api = json.loads(request.content)["api_name"]
        data: dict[str, object] = {}
        if api == "/shelf/sync":
            data = {
                "books": [
                    {"bookId": "1", "title": "原先最近", "readUpdateTime": 300},
                    {"bookId": "2", "title": "刚读的书", "readUpdateTime": 100},
                ]
            }
        elif api == "/book/chapterinfo":
            data = {"chapters": [{"chapterUid": 2, "title": "正文"}]}
        elif api == "/book/getprogress":
            if progress_unavailable:
                return httpx.Response(503)
            data = {"bookId": "2", "book": {}}
        return httpx.Response(200, json=data)

    credentials = CredentialStore()
    credentials.save(Credentials(vid="reader", skey="session", api_key="wrk-test"))
    progress = ProgressStore(tmp_path / "progress.sqlite3")
    if removed_chapter:
        from weread_cli.core.models import Book, Chapter, ChapterDocument
        from weread_cli.core.positions import ContentAnchor

        old_document = ChapterDocument(
            Book("reader", "2", "刚读的书"), Chapter("removed", "旧章"), "旧正文", "txt"
        )
        previous = progress.save(
            old_document, ContentAnchor("r1", 0, old_document.revision), updated_at=10
        )
    app = WereadApp(AccountService(credentials, httpx.MockTransport(respond)), progress)
    async with app.run_test(size=(100, 40)) as pilot:
        await wait_until(pilot, lambda: _shelf_ready(app), description="等待两本书书架加载完成")
        await pilot.press("down", "enter")
        await wait_for_page(app, pilot, chapter_uid="2")
        assert isinstance(app.screen, GraphicsScreen)
        assert progress.load("reader", "2") is not None
        if removed_chapter:
            assert progress.load("reader", "2", "removed") == previous
        await pilot.press("escape")
        await wait_for_library(app, pilot)
        await wait_until(
            pilot,
            lambda: (
                _shelf_ready(app)
                and [
                    str(label.content)
                    for label in app.screen.query_one("#books", ListView).query(Label)
                ]
                == ["刚读的书", "原先最近"]
            ),
            description="等待返回书架后按最新阅读时间重排",
        )
        shelf = app.screen.query_one("#books", ListView)
        labels = [str(label.content) for label in shelf.query(Label)]
        assert labels == ["刚读的书", "原先最近"]
        assert shelf.index == 0
        assert "正在读取" not in str(app.screen.query_one("#library-status", Static).content)


async def test_new_scan_with_key_goes_directly_to_bookshelf() -> None:
    """新账号扫码授权并获取 Key 后直达书架，不显示中间按钮或遗留旧账号。"""
    requests: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """匿名扫码与授权后 API 使用独立合成凭据。"""
        path = request.url.path
        requests.append(path)
        if path.endswith("getLoginUid"):
            return httpx.Response(200, json={"uid": "attempt"})
        if path.endswith("getLoginInfo"):
            return httpx.Response(
                200, json={"webLoginVid": "new-reader", "accessToken": "synthetic-session"}
            )
        if path.endswith("apikeyGet"):
            return httpx.Response(200, json={"apikey": "wrk-new"})
        if request.method == "POST" and json.loads(request.content)["api_name"] == "/shelf/sync":
            assert request.headers["Authorization"] == "Bearer wrk-new"
            return httpx.Response(200, json={"books": [{"bookId": "1", "title": "新账号的书"}]})
        return httpx.Response(200, json={})

    app = WereadApp(AccountService(CredentialStore(), httpx.MockTransport(respond)))
    async with app.run_test(size=(100, 40)) as pilot:
        await wait_until(
            pilot, lambda: _shelf_ready(app), description="等待新账号扫码后直达并加载书架"
        )
        assert isinstance(app.screen, LibraryScreen)
        assert "新账号的书" in str(app.screen.query_one("#books Label", Label).content)
        assert requests.count("/api/auth/getLoginUid") == 1
        assert app.account.credentials.vid == "new-reader"


async def test_expired_key_prompts_once_without_restarting_scan() -> None:
    """网页会话有效但 Key 明确拒绝时，引导补 Key；再次拒绝只保留手动重试。"""
    from textual.widgets import Input

    from weread_cli.ui.login import ApiKeyScreen

    def respond(request: httpx.Request) -> httpx.Response:
        """网页成功而网关始终明确拒绝，任何扫码调用均是错误分支。"""
        if request.url.path == "/api/userInfo":
            return httpx.Response(200, json={})
        assert request.url.host == "i.weread.qq.com"
        return httpx.Response(401)

    store = CredentialStore()
    store.save(Credentials(vid="reader", skey="session", api_key="wrk-expired"))
    app = WereadApp(AccountService(store, httpx.MockTransport(respond)))
    async with app.run_test(size=(100, 40)) as pilot:
        await wait_until(
            pilot, lambda: _api_key_ready(app), description="等待弹出补 Key 页面并完成布局"
        )
        assert isinstance(app.screen, ApiKeyScreen)
        assert app.screen.query_one(Input).password
        await pilot.click("#api-key")
        await pilot.press(*"wrk-invalid", "enter")
        await wait_until(
            pilot,
            lambda: len(app.screen_stack) == 1 and app.query_one("#set-api-key").display,
            description="等待无效 Key 返回首页并保留手动重试入口",
        )
        assert len(app.screen_stack) == 1
        assert app.query_one("#set-api-key").display
        assert "需要补充官方 API Key" in str(app.query_one("#account-status", Static).content)


async def test_bookshelf_hides_audio_and_articles() -> None:
    """仅电子书可见，有声书和文章收藏不参与列表导航。"""

    def respond(request: httpx.Request) -> httpx.Response:
        """request 的字段由固定版本官方 shelf 文档定义。"""
        if request.url.path == "/api/userInfo":
            return httpx.Response(200, json={})
        if json.loads(request.content)["api_name"] == "/shelf/sync":
            return httpx.Response(
                200,
                json={
                    "books": [{"bookId": "1", "title": "电子书", "readUpdateTime": 300}],
                    "albums": [
                        {
                            "albumInfo": {"albumId": "audio", "name": "有声书", "updateTime": 1},
                            "albumInfoExtra": {"isTop": 1, "lectureReadUpdateTime": 100},
                        }
                    ],
                    "mp": {"present": 1},
                },
            )
        return httpx.Response(200, json={})

    credentials = CredentialStore()
    credentials.save(Credentials(vid="reader", skey="session", api_key="wrk-test"))
    app = WereadApp(AccountService(credentials, httpx.MockTransport(respond)))
    async with app.run_test(size=(100, 40)) as pilot:
        await wait_until(pilot, lambda: _shelf_ready(app), description="等待电子书过滤后加载完成")
        labels = [str(label.content) for label in app.screen.query("#books Label").results(Label)]
        assert labels == ["电子书"]


async def test_account_actions_are_disabled_until_scan_is_saved() -> None:
    """慢速授权验证期间不能再次扫码，避免两套账号保存互相覆盖。"""
    import asyncio

    from textual.widgets import Button

    waiting, release = asyncio.Event(), asyncio.Event()
    attempts = 0

    async def respond(request: httpx.Request) -> httpx.Response:
        """外部 Key 获取暂挂，窗口返回根页后仍必须保持互斥。"""
        nonlocal attempts
        path = request.url.path
        if path.endswith("getLoginUid"):
            attempts += 1
            return httpx.Response(200, json={"uid": "attempt"})
        if path.endswith("getLoginInfo"):
            return httpx.Response(200, json={"webLoginVid": "reader", "accessToken": "session"})
        if path.endswith("apikeyGet"):
            waiting.set()
            await release.wait()
            return httpx.Response(200, json={"apikey": "wrk-test"})
        return httpx.Response(200, json={})

    app = WereadApp(AccountService(CredentialStore(), httpx.MockTransport(respond)))
    async with app.run_test(size=(100, 40)) as pilot:
        await asyncio.wait_for(waiting.wait(), 5)
        await wait_until(
            pilot,
            lambda: (
                app.query_one("#login", Button).disabled
                and app.query_one("#set-api-key", Button).disabled
            ),
            description="等待慢速授权验证期间禁用账号操作按钮",
        )
        assert app.query_one("#login", Button).disabled
        assert app.query_one("#set-api-key", Button).disabled
        await pilot.click("#login")
        assert attempts == 1
        release.set()
        await wait_until(
            pilot, lambda: isinstance(app.screen, LibraryScreen), description="等待授权保存进入书架"
        )
        assert isinstance(app.screen, LibraryScreen)


async def test_shelf_authentication_failure_can_be_repaired_without_restart() -> None:
    """启动检查通过但书架拒绝 Key 时直接补充，使用新 Key 恢复首页。"""
    from textual.widgets import Input

    from weread_cli.ui.login import ApiKeyScreen

    def respond(request: httpx.Request) -> httpx.Response:
        """只有旧 Key 的书架请求被拒绝，其余认证正常且不发生重新扫码。"""
        if request.url.path == "/api/userInfo":
            return httpx.Response(200, json={})
        api = json.loads(request.content)["api_name"]
        if api == "/shelf/sync":
            if request.headers["Authorization"] == "Bearer wrk-old":
                return httpx.Response(401)
            return httpx.Response(200, json={"books": [{"bookId": "1", "title": "已修复"}]})
        return httpx.Response(200, json={})

    store = CredentialStore()
    store.save(Credentials(vid="reader", skey="session", api_key="wrk-old"))
    app = WereadApp(AccountService(store, httpx.MockTransport(respond)))
    async with app.run_test(size=(100, 40)) as pilot:
        await wait_until(
            pilot, lambda: _api_key_ready(app), description="等待书架 401 弹出补 Key 并完成布局"
        )
        assert isinstance(app.screen, ApiKeyScreen)
        await pilot.click("#api-key")
        assert app.screen.query_one(Input).password
        await pilot.press(*"wrk-repaired", "enter")
        await wait_until(pilot, lambda: _shelf_ready(app), description="等待补 Key 后恢复加载书架")
        assert isinstance(app.screen, LibraryScreen)
        assert "已修复" in str(app.screen.query_one("#books Label", Label).content)


async def test_book_with_empty_catalogue_stays_on_shelf_with_reason() -> None:
    """无可读章节时留在书籍列表解释原因，不尝试索引空目录或进入空阅读页。"""

    def respond(request: httpx.Request) -> httpx.Response:
        """外部书架包含一个空目录条目，其余认证通过。"""
        if request.url.path == "/api/userInfo":
            return httpx.Response(200, json={})
        api = json.loads(request.content)["api_name"]
        return httpx.Response(
            200,
            json={"books": [{"bookId": "empty", "title": "空目录书"}]}
            if api == "/shelf/sync"
            else {},
        )

    credentials = CredentialStore()
    credentials.save(Credentials(vid="reader", skey="session", api_key="wrk-test"))
    app = WereadApp(AccountService(credentials, httpx.MockTransport(respond)))
    async with app.run_test(size=(100, 40)) as pilot:
        await wait_until(pilot, lambda: _shelf_ready(app), description="等待空目录测试书架加载完成")
        await pilot.press("enter")
        await wait_until(
            pilot,
            lambda: any(
                "暂无可读章节" in str(widget.content)
                for widget in app.screen.query("MessageHost Static").results(Static)
            ),
            description="等待书架展示暂无可读章节提示",
        )
        assert isinstance(app.screen, LibraryScreen)
        assert any(
            "暂无可读章节" in str(widget.content)
            for widget in app.screen.query("MessageHost Static").results(Static)
        )
