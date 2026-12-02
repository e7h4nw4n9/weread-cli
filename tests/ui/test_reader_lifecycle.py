"""通过真实书页、临时 SQLite 及受控 HTTP 验证云端恢复生命周期。"""

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
from textual.pilot import Pilot
from textual_image._terminal import CellSize, get_cell_size
from textual_image.renderable.tgp import Image as TGPRenderable

from weread_tui.account.account import AccountService
from weread_tui.account.credentials import Credentials, CredentialStore
from weread_tui.storage.progress import ProgressStore
from weread_tui.terminal import terminal
from weread_tui.ui.app import WereadApp
from weread_tui.ui.graphics_screen import GraphicsScreen
from weread_tui.ui.library import LibraryScreen
from weread_tui.ui.reader import ReaderScreen
from weread_tui.weread.chapter_protocol import encode_id


async def wait_for_page(app: WereadApp, pilot: Pilot[None]) -> GraphicsScreen:
    """等待 app/pilot 显示实际完成的图形页，不用内部函数返回充当可见成功。"""

    async def ready() -> GraphicsScreen:
        """以图片及排版状态为完成条件。"""
        while True:
            screen = app.screen
            if (
                isinstance(screen, GraphicsScreen)
                and screen.picture.image is not None
                and not screen.rendering
            ):
                return screen
            await pilot.pause(0.02)

    return await asyncio.wait_for(ready(), 15)


@asynccontextmanager
async def reading_app(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    cloud: dict[str, int],
    gate: tuple[asyncio.Event, asyncio.Event] | None = None,
) -> AsyncIterator[tuple[WereadApp, Pilot[None], ProgressStore]]:
    """tmp_path 隔离数据库；cloud/gate 控制云端响应和迟到返回时序。"""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(terminal, "Image", TGPRenderable)
    monkeypatch.setattr(get_cell_size, "_result", CellSize(8, 16), raising=False)
    fixture = json.loads((Path(__file__).parents[1] / "fixtures/chapter.json").read_text())
    uids = {encode_id(str(uid)): uid for uid in (2, 3, 4)}

    async def respond(request: httpx.Request) -> httpx.Response:
        """只接受真实读取端点，不允许上传阅读进度或时长。"""
        path = request.url.path
        if path == "/r/weread-skills":
            return httpx.Response(503)
        if path == "/api/userInfo":
            return httpx.Response(200, json={})
        if path.startswith("/web/reader/"):
            uid = uids[path.rsplit("k", 1)[1]]
            return httpx.Response(
                200,
                text="window.__INITIAL_STATE__="
                + json.dumps(
                    {
                        "reader": {
                            "psvts": "state",
                            "bookInfo": {"bookId": "1"},
                            "currentChapter": {"chapterUid": uid},
                        }
                    }
                ),
            )
        if path.startswith("/web/book/chapter/"):
            name = path.rsplit("/", 1)[1]
            if name == "e_2":
                return httpx.Response(200, json={})
            return httpx.Response(200, text=fixture["parts"][("e_0", "e_1", "e_3").index(name)])
        assert path == "/api/agent/gateway"
        api = json.loads(request.content)["api_name"]
        if api == "/shelf/sync":
            return httpx.Response(200, json={"books": [{"bookId": "1", "title": "图形阅读测试书"}]})
        if api == "/book/chapterinfo":
            return httpx.Response(
                200,
                json={
                    "chapters": [
                        {"chapterUid": 2, "title": "第一部分", "level": 1},
                        {"chapterUid": 3, "title": "第一章", "level": 2},
                        {"chapterUid": 4, "title": "尾声", "level": 1},
                    ]
                },
            )
        if api == "/book/getprogress":
            if cloud and gate is not None:
                gate[0].set()
                await gate[1].wait()
            return httpx.Response(200, json={"bookId": "1", "book": cloud})
        assert api == "/_list"
        return httpx.Response(200, json={})

    credentials = CredentialStore()
    credentials.save(Credentials(vid="reader", skey="session", api_key="wrk-test"))
    store = ProgressStore(tmp_path / "progress.sqlite3")
    app = WereadApp(AccountService(credentials, httpx.MockTransport(respond)), store)
    async with app.run_test(size=(100, 40)) as pilot:
        await pilot.pause()
        await pilot.press("enter")
        yield app, pilot, store


def reader_for(app: WereadApp) -> ReaderScreen:
    """从 app 当前阅读栈取得真实控制器。"""
    return next(screen for screen in app.screen_stack if isinstance(screen, ReaderScreen))


async def test_cloud_adoption_survives_another_sync_until_catalogue_cancel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """目录期间采用云端后再同步，取消仍显示已落盘云端位置并清理旧页资源。"""
    cloud: dict[str, int] = {}
    async with reading_app(tmp_path, monkeypatch, cloud=cloud) as (app, pilot, store):
        original = await wait_for_page(app, pilot)
        reader = reader_for(app)
        assert reader.sync is not None and original.reading_anchor is not None
        reader.sync.record(original.document, original.reading_anchor, updated_at=100)
        cloud.update(chapterUid=3, chapterOffset=0, updateTime=200, progress=30)
        directory = original.session.directory
        await pilot.press("t")
        await reader.synchronize()
        adopted = store.load("reader", "1")
        assert adopted is not None and adopted.chapter_uid == "3"
        assert reader.pending_cloud_resume is not None
        await reader.synchronize()
        assert not hasattr(reader.sync, "remote") and reader.pending_cloud_resume is not None
        await pilot.press("escape")
        restored = await wait_for_page(app, pilot)
        assert restored is not original and restored.document.chapter.uid == "3"
        assert restored.reading_anchor == adopted.anchor
        assert store.load("reader", "1") == adopted
        assert original.picture.image is None and not directory.exists()


@pytest.mark.parametrize("choice", ["cancel", "select"])
async def test_catalogue_close_during_delayed_sync_respects_explicit_selection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    choice: str,
) -> None:
    """choice 决定取消或选章；迟到 HTTP 只能恢复未被明确操作替代的原书页。"""
    cloud: dict[str, int] = {}
    entered, release = asyncio.Event(), asyncio.Event()
    async with reading_app(tmp_path, monkeypatch, cloud=cloud, gate=(entered, release)) as (
        app,
        pilot,
        store,
    ):
        original = await wait_for_page(app, pilot)
        reader = reader_for(app)
        assert reader.sync is not None and original.reading_anchor is not None
        reader.sync.record(original.document, original.reading_anchor, updated_at=100)
        cloud.update(chapterUid=4, chapterOffset=0, updateTime=200, progress=30)
        await pilot.press("t")
        task = asyncio.create_task(reader.synchronize())
        await asyncio.wait_for(entered.wait(), 3)
        try:
            if choice == "select":
                await pilot.press("j", "enter")
                selected = await wait_for_page(app, pilot)
                assert selected.document.chapter.uid == "3"
            else:
                await pilot.press("escape")
            release.set()
            await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 3)
            current = await wait_for_page(app, pilot)
            assert current.document.chapter.uid == ("3" if choice == "select" else "4")
            saved = store.load("reader", "1")
            assert saved is not None and saved.chapter_uid == current.document.chapter.uid
            assert original.picture.image is None and not original.session.directory.exists()
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("exit_reason", ["leave", "login"])
async def test_late_sync_after_leaving_book_keeps_new_screen_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    exit_reason: str,
) -> None:
    """离书中的同步响应不能重新打开书页或访问已移除控件。"""
    cloud: dict[str, int] = {}
    entered, release = asyncio.Event(), asyncio.Event()
    async with reading_app(tmp_path, monkeypatch, cloud=cloud, gate=(entered, release)) as (
        app,
        pilot,
        _store,
    ):
        original = await wait_for_page(app, pilot)
        reader = reader_for(app)
        assert reader.sync is not None and original.reading_anchor is not None
        reader.sync.record(original.document, original.reading_anchor, updated_at=100)
        cloud.update(chapterUid=4, chapterOffset=0, updateTime=200, progress=30)
        task = asyncio.create_task(reader.synchronize())
        await asyncio.wait_for(entered.wait(), 3)
        try:
            if exit_reason == "login":
                from weread_tui.ui.session_recovery import SessionExpired

                await app.on_session_expired(SessionExpired(reader))
            else:
                original.action_back()

            async def leaving() -> None:
                """等待控制器开始离书后才放行外部响应。"""
                while not reader.transitioning:
                    await pilot.pause(0.02)

            await asyncio.wait_for(leaving(), 3)
            release.set()
            await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 3)
            await pilot.pause()
            await asyncio.wait_for(app.workers.wait_for_complete(), 5)
            if exit_reason == "login":
                from weread_tui.ui.login import LoginScreen

                assert isinstance(app.screen, LoginScreen)
            else:
                assert isinstance(app.screen, LibraryScreen)
            assert reader.pending_cloud_resume is None
            assert original.picture.image is None and not original.session.directory.exists()
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)
