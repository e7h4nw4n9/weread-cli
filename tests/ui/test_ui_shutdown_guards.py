"""生产界面异步关闭态守卫回归测试：验证卸载或关闭后放行挂起点时静默安全收口。"""

from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image as PILImage
from support.fake_render_worker import FakeRenderWorker
from textual import events
from textual.app import App
from textual.message import Message
from textual.screen import Screen
from textual_image.renderable.tgp import Image as TGPRenderable

from weread_cli.account.account import AccountService
from weread_cli.account.browser_identity import BrowserIdentity
from weread_cli.account.credentials import Credentials, CredentialStore
from weread_cli.core.models import Book, Chapter, ChapterDocument
from weread_cli.core.positions import ContentAnchor
from weread_cli.storage.progress import ProgressStore
from weread_cli.terminal import terminal
from weread_cli.terminal.terminal import TerminalCapabilities
from weread_cli.ui import login as login_module
from weread_cli.ui.graphics_screen import (
    GraphicsCallbacks,
    GraphicsRenderOptions,
    GraphicsScreen,
)
from weread_cli.ui.library import LibraryScreen
from weread_cli.ui.login import LoginScreen
from weread_cli.weread.provider import WereadProvider
from weread_cli.weread.resources import ImageResources
from weread_cli.weread.web_reader import WebSessionExpired


def _track_login_worker(
    monkeypatch: pytest.MonkeyPatch,
    screen: LoginScreen,
) -> tuple[asyncio.Event, list[BaseException], list[bool]]:
    """包装 LoginScreen.login 以记录正常收口、取消状态与未捕获异常。"""
    done = asyncio.Event()
    errors: list[BaseException] = []
    completed: list[bool] = []
    original_login = screen.login

    async def tracked_login() -> None:
        try:
            await original_login()
            completed.append(True)
        except asyncio.CancelledError:
            raise
        except BaseException as error:
            errors.append(error)
            raise
        finally:
            done.set()

    monkeypatch.setattr(screen, "login", tracked_login)
    return done, errors, completed


def _track_load_chapters(
    monkeypatch: pytest.MonkeyPatch,
    screen: LibraryScreen,
) -> tuple[asyncio.Event, list[BaseException], list[bool]]:
    """包装 LibraryScreen.load_chapters 以记录正常收口与未捕获异常。"""
    done = asyncio.Event()
    errors: list[BaseException] = []
    completed: list[bool] = []
    original_load_chapters = screen.load_chapters

    async def tracked_load_chapters(book: Book) -> None:
        try:
            await original_load_chapters(book)
            completed.append(True)
        except asyncio.CancelledError:
            raise
        except BaseException as error:
            errors.append(error)
            raise
        finally:
            done.set()

    monkeypatch.setattr(screen, "load_chapters", tracked_load_chapters)
    return done, errors, completed


def _release_before_screen_unmount(
    monkeypatch: pytest.MonkeyPatch,
    screen: Screen[Any],
    *,
    release: threading.Event | asyncio.Event,
    done: asyncio.Event,
) -> None:
    """在屏幕子节点全部卸载后、Unmount 尚未取消其 worker 前放行挂起点。"""
    original_dispatch = screen._dispatch_message

    async def synchronized_dispatch(message: Message) -> None:
        if isinstance(message, events.Unmount):
            release.set()
            async with asyncio.timeout(5):
                await done.wait()
        await original_dispatch(message)

    monkeypatch.setattr(screen, "_dispatch_message", synchronized_dispatch)


async def test_login_screen_shutdown_during_browser_identity_thread_exits_quietly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """浏览器身份探测线程池在应用关闭拆栈后返回时，应立即静默退出且不再发起登录请求。"""
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()
    requests: list[str] = []

    def slow_detect() -> BrowserIdentity:
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(timeout=5)
        return BrowserIdentity(user_agent="TestUA", warning="身份降级告警")

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        return httpx.Response(200, json={"logicCode": "LOGIN_TIMEOUT"})

    monkeypatch.setattr(login_module, "detect_browser_identity", slow_detect)
    account = AccountService(CredentialStore(), transport=httpx.MockTransport(respond))
    screen = LoginScreen(account)
    done, errors, completed = _track_login_worker(monkeypatch, screen)
    app = App[None]()
    async with app.run_test(size=(80, 40)):
        await app.push_screen(screen)
        async with asyncio.timeout(5):
            await entered.wait()
        _release_before_screen_unmount(monkeypatch, screen, release=release, done=done)

    assert completed == [True]
    assert not errors
    assert requests == []


async def test_login_screen_shutdown_during_qr_image_thread_avoids_no_matches_and_image_leak(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """图形二维码生成线程池在弹窗卸载后返回时，不应抛 NoMatches 也不应残留二维码图像控件。"""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(terminal, "Image", TGPRenderable)

    loop = asyncio.get_running_loop()
    qr_entered = asyncio.Event()
    qr_release = threading.Event()

    def slow_qr_image(url: str, *, border: int = 2) -> PILImage.Image:
        del url, border
        loop.call_soon_threadsafe(qr_entered.set)
        assert qr_release.wait(timeout=5)
        return PILImage.new("RGB", (16, 16), "white")

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/r/weread-skills":
            return httpx.Response(200)
        if request.url.path.endswith("getLoginUid"):
            return httpx.Response(200, json={"uid": "attempt-qr"})
        return httpx.Response(200, json={"logicCode": "LOGIN_TIMEOUT"})

    monkeypatch.setattr(login_module, "qr_image", slow_qr_image)
    account = AccountService(CredentialStore(), transport=httpx.MockTransport(respond))
    screen = LoginScreen(account)
    done, errors, completed = _track_login_worker(monkeypatch, screen)
    app = App[None]()
    async with app.run_test(size=(80, 40)):
        await app.push_screen(screen)
        async with asyncio.timeout(5):
            await qr_entered.wait()
        _release_before_screen_unmount(monkeypatch, screen, release=qr_release, done=done)

    assert completed == [True]
    assert not errors
    assert screen._qr_widget is None


async def test_login_screen_dismiss_during_poll_error_exits_without_no_matches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """登录弹窗取消关闭后轮询抛出过期异常时，异常分支不得访问已卸载的二维码节点。"""
    poll_entered = asyncio.Event()
    poll_release = asyncio.Event()

    async def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/r/weread-skills":
            return httpx.Response(200)
        if request.url.path.endswith("getLoginUid"):
            return httpx.Response(200, json={"uid": "attempt-poll"})
        poll_entered.set()
        async with asyncio.timeout(5):
            await poll_release.wait()
        return httpx.Response(200, json={"logicCode": "LOGIN_TIMEOUT"})

    account = AccountService(CredentialStore(), transport=httpx.MockTransport(respond))
    screen = LoginScreen(account)
    done, errors, completed = _track_login_worker(monkeypatch, screen)
    app = App[None]()
    async with app.run_test(size=(80, 40)) as pilot:
        await app.push_screen(screen)
        async with asyncio.timeout(5):
            await poll_entered.wait()
        _release_before_screen_unmount(monkeypatch, screen, release=poll_release, done=done)
        await pilot.press("escape")
        async with asyncio.timeout(5):
            await done.wait()

    assert completed == [True]
    assert not errors


async def test_login_screen_dismiss_during_poll_success_does_not_double_dismiss(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """登录弹窗取消关闭后轮询才返回成功凭据时，不应重复 dismiss 误弹底层页面。"""
    poll_entered = asyncio.Event()
    poll_release = asyncio.Event()
    dismiss_results: list[Credentials | None] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/r/weread-skills":
            return httpx.Response(200)
        if request.url.path.endswith("getLoginUid"):
            return httpx.Response(200, json={"uid": "attempt-success"})
        poll_entered.set()
        async with asyncio.timeout(5):
            await poll_release.wait()
        return httpx.Response(200, json={"webLoginVid": "reader", "accessToken": "secret"})

    account = AccountService(CredentialStore(), transport=httpx.MockTransport(respond))
    screen = LoginScreen(account)
    done, errors, completed = _track_login_worker(monkeypatch, screen)
    app = App[None]()
    async with app.run_test(size=(80, 40)) as pilot:
        await app.push_screen(screen, dismiss_results.append)
        async with asyncio.timeout(5):
            await poll_entered.wait()
        _release_before_screen_unmount(monkeypatch, screen, release=poll_release, done=done)
        await pilot.press("escape")
        async with asyncio.timeout(5):
            await done.wait()

    assert completed == [True]
    assert not errors
    assert dismiss_results == [None]


async def test_library_load_chapters_pop_during_fetch_skips_push_screen_and_hide_loading(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """书架页退栈后目录请求才返回时，不应误推阅读页，也不应在卸载态查询加载浮卡抛错。"""
    chapters_entered = asyncio.Event()
    chapters_release = asyncio.Event()

    async def respond(request: httpx.Request) -> httpx.Response:
        data = json.loads(request.content)
        if data["api_name"] == "/shelf/sync":
            return httpx.Response(
                200, json={"books": [{"bookId": "b1", "title": "关闭守卫测试书"}]}
            )
        if data["api_name"] == "/book/chapterinfo":
            chapters_entered.set()
            async with asyncio.timeout(5):
                await chapters_release.wait()
            return httpx.Response(
                200,
                json={"chapters": [{"chapterUid": "c1", "title": "第一章", "level": 1}]},
            )
        return httpx.Response(200, json={})

    account = AccountService(CredentialStore(), httpx.MockTransport(respond))
    account.credentials = Credentials(vid="reader", api_key="wrk-test")
    screen = LibraryScreen(account)
    done, errors, completed = _track_load_chapters(monkeypatch, screen)
    pushed: list[object] = []

    app = App[None]()
    async with app.run_test(size=(100, 40)) as pilot:
        await app.push_screen(screen)
        async with asyncio.timeout(5):
            while screen.loading_books or not screen.books:
                await pilot.pause(0.01)

        original_push_screen = app.push_screen

        def tracked_push_screen(target: Any, *args: Any, **kwargs: Any) -> Any:
            pushed.append(target)
            return original_push_screen(target, *args, **kwargs)

        monkeypatch.setattr(app, "push_screen", tracked_push_screen)
        await pilot.press("enter")
        async with asyncio.timeout(5):
            await chapters_entered.wait()

        _release_before_screen_unmount(monkeypatch, screen, release=chapters_release, done=done)
        await app.pop_screen()
        async with asyncio.timeout(5):
            await done.wait()

    assert completed == [True]
    assert not errors
    assert pushed == []


async def test_library_load_chapters_error_during_shutdown_skips_key_required_and_report(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """应用关闭拆栈期间目录请求返回鉴权失败时，应静默退出，不改写密钥状态也不上报错误。"""
    chapters_entered = asyncio.Event()
    chapters_release = asyncio.Event()

    async def respond(request: httpx.Request) -> httpx.Response:
        data = json.loads(request.content)
        if data["api_name"] == "/shelf/sync":
            return httpx.Response(
                200, json={"books": [{"bookId": "b1", "title": "关闭守卫测试书"}]}
            )
        if data["api_name"] == "/book/chapterinfo":
            chapters_entered.set()
            async with asyncio.timeout(5):
                await chapters_release.wait()
            return httpx.Response(401, json={"errcode": 401})
        return httpx.Response(200, json={})

    account = AccountService(CredentialStore(), httpx.MockTransport(respond))
    account.credentials = Credentials(vid="reader", api_key="wrk-test")
    account.key_status = "可用"
    screen = LibraryScreen(account, home=True)
    done, errors, completed = _track_load_chapters(monkeypatch, screen)

    app = App[None]()
    async with app.run_test(size=(100, 40)) as pilot:
        await app.push_screen(screen)
        async with asyncio.timeout(5):
            while screen.loading_books or not screen.books:
                await pilot.pause(0.01)
        await pilot.press("enter")
        async with asyncio.timeout(5):
            await chapters_entered.wait()
        _release_before_screen_unmount(monkeypatch, screen, release=chapters_release, done=done)

    assert completed == [True]
    assert not errors
    assert account.key_status == "可用"


async def test_library_load_chapters_with_progress_shutdown_during_gather_skips_push_screen(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """带本地进度并发拉取目录与云端续读时恰逢关闭拆栈，应静默退出且不推入阅读页。"""
    chapters_entered = asyncio.Event()
    chapters_release = asyncio.Event()

    async def respond(request: httpx.Request) -> httpx.Response:
        data = json.loads(request.content)
        if data["api_name"] == "/shelf/sync":
            return httpx.Response(
                200, json={"books": [{"bookId": "b1", "title": "并发目录测试书"}]}
            )
        if data["api_name"] == "/book/chapterinfo":
            chapters_entered.set()
            async with asyncio.timeout(5):
                await chapters_release.wait()
            return httpx.Response(
                200,
                json={"chapters": [{"chapterUid": "c1", "title": "第一章", "level": 1}]},
            )
        return httpx.Response(200, json={"bookId": "b1", "book": {}})

    account = AccountService(CredentialStore(), httpx.MockTransport(respond))
    account.credentials = Credentials(vid="reader", api_key="wrk-test")
    progress = ProgressStore(tmp_path / "progress.sqlite3")
    screen = LibraryScreen(account, progress)
    done, errors, completed = _track_load_chapters(monkeypatch, screen)
    pushed: list[object] = []

    app = App[None]()
    async with app.run_test(size=(100, 40)) as pilot:
        await app.push_screen(screen)
        async with asyncio.timeout(5):
            while screen.loading_books or not screen.books:
                await pilot.pause(0.01)

        original_push_screen = app.push_screen

        def tracked_push_screen(target: Any, *args: Any, **kwargs: Any) -> Any:
            pushed.append(target)
            return original_push_screen(target, *args, **kwargs)

        monkeypatch.setattr(app, "push_screen", tracked_push_screen)
        await pilot.press("enter")
        async with asyncio.timeout(5):
            await chapters_entered.wait()
        _release_before_screen_unmount(monkeypatch, screen, release=chapters_release, done=done)

    assert completed == [True]
    assert not errors
    assert pushed == []


def _track_render_chapter(
    monkeypatch: pytest.MonkeyPatch,
    screen: GraphicsScreen,
) -> tuple[asyncio.Event, list[BaseException], list[bool]]:
    """包装 GraphicsScreen.render_chapter 以记录正常收口与未捕获异常。"""
    done = asyncio.Event()
    errors: list[BaseException] = []
    completed: list[bool] = []
    original_render_chapter = screen.render_chapter

    async def tracked_render_chapter(anchor: ContentAnchor | None, version: int) -> None:
        try:
            await original_render_chapter(anchor, version)
            completed.append(True)
        except asyncio.CancelledError:
            raise
        except BaseException as error:
            errors.append(error)
            raise
        finally:
            done.set()

    monkeypatch.setattr(screen, "render_chapter", tracked_render_chapter)
    return done, errors, completed


async def test_graphics_screen_prepare_assets_during_shutdown_skips_paginate_and_session_expired(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """应用拆栈期间资源准备醒来且 closing 尚未置位时，不应触发会话失效回调或继续排版。"""
    images_entered = asyncio.Event()
    images_release = asyncio.Event()
    session_expired_calls: list[bool] = []

    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={}))
    provider = WereadProvider(
        Credentials(vid="reader", skey="session"), transport, tmp_path / "resources"
    )

    async def blocked_images(document: ChapterDocument) -> ImageResources:
        del document
        images_entered.set()
        async with asyncio.timeout(5):
            await images_release.wait()
        raise WebSessionExpired("网页会话已失效。")

    monkeypatch.setattr(provider, "get_images", blocked_images)
    document = ChapterDocument(
        Book("reader", "1", "书"), Chapter("2", "第一章"), "第一段测试正文。", "txt"
    )
    worker = FakeRenderWorker()
    screen = GraphicsScreen(
        provider,
        document,
        TerminalCapabilities(8, 16, True),
        callbacks=GraphicsCallbacks(session_expired=lambda: session_expired_calls.append(True)),
        render=GraphicsRenderOptions(worker=worker, reflow_debounce=0.01, size_poll_interval=0.5),
    )
    done, errors, completed = _track_render_chapter(monkeypatch, screen)
    pending_dir: Path | None = None

    app = App[None]()
    try:
        async with app.run_test(size=(80, 30)):
            await app.push_screen(screen)
            async with asyncio.timeout(5):
                await images_entered.wait()
            assert screen.pending is not None
            pending_dir = screen.pending.directory
            _release_before_screen_unmount(monkeypatch, screen, release=images_release, done=done)
    finally:
        await worker.close()

    assert completed == [True]
    assert not errors
    assert session_expired_calls == []
    assert worker.jobs == []
    assert pending_dir is not None and not pending_dir.exists()


async def test_graphics_screen_after_paginate_during_shutdown_skips_install_and_closes_pending(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """分页返回恰逢应用拆栈且 closing 尚未置位时，不得安装视口并须释放临时渲染会话。"""
    paginate_entered = asyncio.Event()
    paginate_release = asyncio.Event()
    load_visible_calls: list[bool] = []

    async def hold_paginate(job: dict[str, Any]) -> dict[str, Any] | None:
        if job.get("action") == "paginate":
            paginate_entered.set()
            async with asyncio.timeout(5):
                await paginate_release.wait()
        return None

    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={}))
    provider = WereadProvider(
        Credentials(vid="reader", skey="session"), transport, tmp_path / "resources"
    )
    document = ChapterDocument(
        Book("reader", "1", "书"), Chapter("2", "第一章"), "第一段测试正文。" * 20, "txt"
    )
    worker = FakeRenderWorker(on_request=hold_paginate)
    screen = GraphicsScreen(
        provider,
        document,
        TerminalCapabilities(8, 16, True),
        render=GraphicsRenderOptions(worker=worker, reflow_debounce=0.01, size_poll_interval=0.5),
    )
    done, errors, completed = _track_render_chapter(monkeypatch, screen)
    original_load_visible = screen.pages.load_visible

    async def tracked_load_visible(*args: Any, **kwargs: Any) -> Any:
        load_visible_calls.append(True)
        return await original_load_visible(*args, **kwargs)

    monkeypatch.setattr(screen.pages, "load_visible", tracked_load_visible)
    pending_dir: Path | None = None

    app = App[None]()
    try:
        async with app.run_test(size=(80, 30)):
            await app.push_screen(screen)
            async with asyncio.timeout(5):
                await paginate_entered.wait()
            assert screen.pending is not None
            pending_dir = screen.pending.directory
            _release_before_screen_unmount(monkeypatch, screen, release=paginate_release, done=done)
    finally:
        await worker.close()

    assert completed == [True]
    assert not errors
    assert load_visible_calls == []
    assert screen.session.page_count == 0
    assert pending_dir is not None and not pending_dir.exists()
