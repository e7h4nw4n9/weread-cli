"""真实界面、只读 HTTP、SQLite 与原生排版下的图形阅读导航。"""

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

from weread_cli.account.account import AccountService
from weread_cli.account.credentials import Credentials, CredentialStore
from weread_cli.storage.progress import ProgressStore
from weread_cli.terminal import terminal
from weread_cli.ui.app import WereadApp
from weread_cli.ui.graphics_screen import GraphicsScreen
from weread_cli.ui.help_screen import HelpScreen
from weread_cli.ui.library import LibraryScreen
from weread_cli.weread.chapter_protocol import encode_id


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
    blocked: tuple[int, asyncio.Event, asyncio.Event] | None = None,
    ignore_cancellation: bool = False,
) -> AsyncIterator[tuple[WereadApp, Pilot[None], ProgressStore]]:
    """tmp_path/monkeypatch 隔离文件和终端能力；HTTP 样本经正式正文解码路径。"""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(terminal, "Image", TGPRenderable)
    monkeypatch.setattr(get_cell_size, "_result", CellSize(8, 16), raising=False)
    fixture = json.loads((Path(__file__).parents[1] / "fixtures/chapter.json").read_text())
    uids = {encode_id(str(uid)): uid for uid in (2, 3, 4)}

    async def respond(request: httpx.Request) -> httpx.Response:
        """只接受真实读取端点，不允许上传阅读进度或时长。"""
        path = request.url.path
        if path == "/api/userInfo":
            return httpx.Response(200, json={})
        if path.startswith("/web/reader/"):
            uid = uids[path.rsplit("k", 1)[1]]
            if blocked is not None and uid == blocked[0]:
                blocked[1].set()
                try:
                    await asyncio.Future[None]()
                except asyncio.CancelledError:
                    if not ignore_cancellation:
                        raise
                finally:
                    blocked[2].set()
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
            return httpx.Response(200, json={"bookId": "1", "book": {}})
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


async def test_book_opens_graphic_page_and_escape_returns_directly_to_shelf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """无需 g 进入书页，Esc 一步回书架并清理图像、临时文件与后台进程。"""
    async with reading_app(tmp_path, monkeypatch) as (app, pilot, store):
        await asyncio.wait_for(app.workers.wait_for_complete(), 15)
        assert isinstance(app.screen, GraphicsScreen)
        screen = await wait_for_page(app, pilot)
        assert not app.query("#reading-content")
        assert store.load("reader", "1") is not None
        directory = screen.session.directory
        previous = store.load("reader", "1")
        await pilot.press("g", "a", "/", "comma", "s")
        assert app.screen is screen and store.load("reader", "1") == previous
        await pilot.press("?")
        await pilot.pause()
        assert isinstance(app.screen, HelpScreen)
        await pilot.press("escape")
        await pilot.pause()
        assert app.screen is screen and store.load("reader", "1") == previous
        await pilot.press("escape")
        await pilot.pause()
        assert isinstance(app.screen, LibraryScreen)
        assert screen.picture.image is None and not directory.exists()
        await pilot.press("q")
        assert not app.is_running


async def test_catalogue_cancel_keeps_position_and_selection_jumps_to_chapter_start(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """目录定位当前章，取消不变更位置；弹窗隔离阅读按键，选择后从目标章首阅读。"""
    from textual.widgets import Label, ListView

    async with reading_app(tmp_path, monkeypatch) as (app, pilot, store):
        screen = await wait_for_page(app, pilot)
        previous = store.load("reader", "1")
        picture = screen.picture.image
        await pilot.press("t")
        catalogue = app.screen.query_one("#toc-chapters", ListView)
        assert catalogue.index == 0
        assert [str(label.content) for label in catalogue.query(Label)] == [
            "第一部分",
            "  第一章",
            "尾声",
        ]
        await pilot.press("]", "+", "shift+up", "shift+right", "g", "a", "comma", "s")
        assert screen.document.chapter.uid == "2"
        assert (
            screen.font_scale == 1.0
            and screen.line_height == 1.6
            and screen.letter_spacing_scale == 1.0
        )
        await pilot.press("escape")
        assert app.screen is screen and screen.picture.image == picture
        assert store.load("reader", "1") == previous
        await pilot.press("t", "j", "enter")
        changed = await wait_for_page(app, pilot)
        assert changed.document.chapter.uid == "3" and changed.current_page == 0
        saved = store.load("reader", "1")
        assert saved is not None and saved.chapter_uid == "3"


@pytest.mark.parametrize("ignore_cancellation", [False, True])
async def test_quick_chapter_changes_discard_old_http_result_and_respect_boundaries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    ignore_cancellation: bool,
) -> None:
    """ignore_cancellation 使外部旧请求取消后仍返回；最终书页与进度只能属于最新目标。"""
    pending, cancelled = asyncio.Event(), asyncio.Event()
    async with reading_app(
        tmp_path,
        monkeypatch,
        blocked=(3, pending, cancelled),
        ignore_cancellation=ignore_cancellation,
    ) as (app, pilot, store):
        first = await wait_for_page(app, pilot)
        await pilot.press("]")
        await asyncio.wait_for(pending.wait(), 3)
        await pilot.press("]")
        await asyncio.wait_for(cancelled.wait(), 3)
        last = await wait_for_page(app, pilot)
        assert last.document.chapter.uid == "4"
        position = store.load("reader", "1")
        assert position is not None and position.chapter_uid == "4"
        assert first.picture.image is None and not first.session.directory.exists()
        await pilot.press("]")
        assert app.screen is last and store.load("reader", "1") == position
        await pilot.press("t", "k", "k", "enter")
        chapter = await wait_for_page(app, pilot)
        assert chapter.document.chapter.uid == "2"
        await pilot.press("[")
        assert app.screen is chapter


async def test_loading_does_not_stack_catalogue_over_a_pending_chapter(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """正文等待期间 t 给出等待反馈，避免异步完成后把图形页压在未结束的目录之上。"""
    pending, cancelled = asyncio.Event(), asyncio.Event()
    async with reading_app(tmp_path, monkeypatch, blocked=(3, pending, cancelled)) as (
        app,
        pilot,
        _,
    ):
        await wait_for_page(app, pilot)
        await pilot.press("]")
        await asyncio.wait_for(pending.wait(), 3)
        await pilot.press("t")
        assert not app.screen.query("#toc-chapters")
        await pilot.press("]")
        await asyncio.wait_for(cancelled.wait(), 3)
        assert (await wait_for_page(app, pilot)).document.chapter.uid == "4"


async def test_selecting_current_chapter_in_catalogue_starts_at_its_beginning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同章续读锚点可恢复，但目录 Enter 明确重回章首，不复用旧锚点。"""
    from weread_cli.reading.source_positions import prepare_document

    async with reading_app(tmp_path, monkeypatch) as (app, pilot, store):
        original = await wait_for_page(app, pilot)
        prepared = prepare_document(original.document.source)
        anchor = prepared.anchor_from_source(original.document.source.index("微信"))
        saved = store.save(original.document, anchor, updated_at=100)
        await pilot.press("escape", "enter")
        resumed = await wait_for_page(app, pilot)
        assert resumed.reading_anchor == anchor and store.load("reader", "1") == saved
        await pilot.press("t", "enter")
        restarted = await wait_for_page(app, pilot)
        assert restarted.document.chapter.uid == "2" and restarted.current_page == 0
        assert restarted.session.page_map is not None
        assert restarted.reading_anchor == restarted.session.page_map.first_anchor(0)
        assert restarted.reading_anchor != anchor
        changed = store.load("reader", "1")
        assert changed is not None and changed.updated_at > saved.updated_at
