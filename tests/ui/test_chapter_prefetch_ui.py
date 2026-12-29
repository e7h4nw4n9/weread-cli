"""真实图形阅读界面下的本地缓存优先、后台预取下一章、取消及 r 强刷验证。"""

import asyncio
import io
import json
import zipfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
from PIL import Image
from support.fake_timer import ManualTimerController
from support.ui_harness import wait_for_library, wait_for_page, wait_for_workers, wait_until
from textual.pilot import Pilot
from textual.widgets import ListView
from textual_image.renderable.tgp import Image as TGPRenderable

from weread_cli.account.account import AccountService
from weread_cli.account.credentials import Credentials, CredentialStore
from weread_cli.core.models import Book, Chapter, ChapterDocument
from weread_cli.reading.source_positions import prepare_document
from weread_cli.storage.progress import ProgressStore
from weread_cli.terminal import terminal
from weread_cli.ui.app import WereadApp
from weread_cli.ui.library import LibraryScreen
from weread_cli.ui.reader import ReaderScreen
from weread_cli.weread.chapter_protocol import encode_id


def _image_archive() -> bytes:
    """构造包含 picture-key 有效 PNG 图片的 ZIP 归档。"""
    image = io.BytesIO()
    Image.new("RGB", (8, 8), "blue").save(image, format="PNG")
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("Images/picture-key", image.getvalue())
    return archive.getvalue()


class PrefetchScenario:
    """受控 HTTP 场景：支持插图章节、动态样式切换、请求记录、阻塞取消与故障注入。"""

    def __init__(
        self, tmp_path: Path, *, ch3_mode: str = "illustrated", blocked_uid: str | None = None
    ) -> None:
        """tmp_path 隔离目录，ch3_mode 控制第 3 章行为，blocked_uid 指定挂起阻塞章节。"""
        fixtures = Path(__file__).parents[1] / "fixtures"
        self.chapter = json.loads((fixtures / "chapter.json").read_text())
        self.illustrated = json.loads((fixtures / "illustrated-chapter.json").read_text())
        self.style = json.loads((fixtures / "hidden-heading-style.json").read_text())
        self.archive = _image_archive()
        self.ch3_mode = ch3_mode
        self.ch2_with_style = False
        self.blocked_uid = blocked_uid
        self.blocked_started = asyncio.Event()
        self.blocked_cancelled = asyncio.Event()
        self.ch3_done = asyncio.Event()
        self.ch3_attempted = asyncio.Event()
        self.requests: list[tuple[str, str]] = []
        self.uids = {encode_id(str(uid)): str(uid) for uid in (2, 3, 4)}
        self.store = ProgressStore(tmp_path / "progress.sqlite3")
        self.credentials = CredentialStore()
        self.credentials.save(Credentials(vid="reader", skey="session", api_key="wrk-test"))

    async def respond(self, request: httpx.Request) -> httpx.Response:
        """处理只读 HTTP 请求，记录路径与章节标识并执行故障或阻塞注入。"""
        path = request.url.path
        if path == "/api/userInfo":
            return httpx.Response(200, json={})
        if path.startswith("/web/reader/"):
            uid = self.uids[path.rsplit("k", 1)[1]]
            self.requests.append((path, uid))
            if uid == "3":
                self.ch3_attempted.set()
            if self.blocked_uid == uid:
                self.blocked_started.set()
                try:
                    await asyncio.Future[None]()
                except asyncio.CancelledError:
                    self.blocked_cancelled.set()
                    raise
            if uid == "3" and self.ch3_mode == "unauthorized":
                return httpx.Response(401)
            if uid == "3" and self.ch3_mode == "network-error":
                raise httpx.ConnectError("offline", request=request)
            state = {
                "reader": {
                    "psvts": "state",
                    "bookInfo": {"bookId": "1"},
                    "currentChapter": {"chapterUid": int(uid)},
                }
            }
            return httpx.Response(
                200, text=f"<script>window.__INITIAL_STATE__={json.dumps(state)};</script>"
            )
        if path.startswith("/web/book/chapter/"):
            endpoint = path.rsplit("/", 1)[1]
            uid = self.uids[json.loads(request.content)["c"]]
            self.requests.append((endpoint, uid))
            if endpoint == "e_2":
                if uid == "3" or (uid == "2" and self.ch2_with_style):
                    return httpx.Response(200, text=self.style["part"])
                return httpx.Response(200, json={})
            fixture = (
                self.illustrated
                if (uid == "3" and self.ch3_mode == "illustrated")
                else self.chapter
            )
            return httpx.Response(200, text=fixture["parts"][("e_0", "e_1", "e_3").index(endpoint)])
        if path == "/web/book/chapterInfos":
            self.requests.append((path, "3"))
            return httpx.Response(
                200,
                json=[
                    {
                        "bookId": "1",
                        "updated": [
                            {"chapterUid": 3, "tar": "https://res.weread.qq.com/ch3-assets"},
                        ],
                    }
                ],
            )
        if request.url.host == "res.weread.qq.com":
            self.requests.append(("image-tar", "3"))
            self.ch3_done.set()
            return httpx.Response(200, content=self.archive)
        if path == "/web/login/renewal":
            return httpx.Response(401)
        if path == "/api/skills/apikeyGet":
            return httpx.Response(200, json={"apikey": "wrk-test"})
        if path == "/web/book/read":
            return httpx.Response(200, json={"succ": 1})
        assert path == "/api/agent/gateway"
        api = json.loads(request.content)["api_name"]
        if api == "/shelf/sync":
            return httpx.Response(200, json={"books": [{"bookId": "1", "title": "预取测试书"}]})
        if api == "/book/chapterinfo":
            return httpx.Response(
                200,
                json={
                    "chapters": [
                        {"chapterUid": 2, "title": "第一章", "level": 1},
                        {"chapterUid": 3, "title": "第二章", "level": 1},
                        {"chapterUid": 4, "title": "第三章", "level": 1},
                    ]
                },
            )
        if api == "/book/getprogress":
            return httpx.Response(200, json={"bookId": "1", "book": {}})
        assert api == "/_list"
        return httpx.Response(200, json={})


@asynccontextmanager
async def open_book(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scenario: PrefetchScenario,
) -> AsyncIterator[tuple[WereadApp, Pilot[None], ManualTimerController]]:
    """隔离主目录、XDG 目录与终端能力，定向接管 ReaderScreen 预取定时器并打开测试书籍。"""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / ".local/share"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / ".local/state"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / ".cache"))
    monkeypatch.setattr(terminal, "Image", TGPRenderable)
    timers = ManualTimerController.patch_widget_timers(monkeypatch, ReaderScreen)
    app = WereadApp(
        AccountService(scenario.credentials, httpx.MockTransport(scenario.respond)), scenario.store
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
        await pilot.press("enter")
        yield app, pilot, timers


async def test_next_chapter_auto_prefetches_and_switches_from_cache_without_network(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """首帧就绪后自动后台预取下一章正文、样式与插图，按 ] 切章零请求命中且无离线告警。"""
    scenario = PrefetchScenario(tmp_path, ch3_mode="illustrated")
    async with open_book(tmp_path, monkeypatch, scenario) as (app, pilot, timers):
        first = await wait_for_page(app, pilot, chapter_uid="2")
        await wait_until(pilot, lambda: len(timers.pending) == 1, description="挂起第 3 章预取定时")
        assert await timers.flush(pilot) == 1
        await asyncio.wait_for(scenario.ch3_done.wait(), 5)
        await wait_for_workers(app, 5)
        await pilot.pause()

        scenario.requests.clear()
        await pilot.press("]")
        second = await wait_for_page(app, pilot, chapter_uid="3", exclude=first)
        ch3_requests = [item for item in scenario.requests if item[1] == "3"]
        assert ch3_requests == []
        assert not second.document.from_cache
        assert not second.provider.using_cache
        assert second.stylesheet == scenario.style["source"]
        assert second.resources is not None and not second.resources.missing
        assert all("本地缓存" not in entry.text for entry in app.task_entries.values())


async def test_r_key_in_graphics_screen_force_refreshes_and_preserves_anchor_and_settings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """图形页按 r 强制联网拉取本章正文与样式、更新缓存，并保留阅读锚点与字号/行距。"""
    scenario = PrefetchScenario(tmp_path, ch3_mode="illustrated")
    book = Book("reader", "1", "预取测试书")
    chapter2 = Chapter("2", "第一章")
    doc2 = ChapterDocument(book, chapter2, scenario.chapter["source"], "epub")
    saved_anchor = prepare_document(doc2.source).anchor_from_source(doc2.source.index("微信读书"))
    scenario.store.save(doc2, saved_anchor, updated_at=100)

    async with open_book(tmp_path, monkeypatch, scenario) as (app, pilot, _timers):
        first = await wait_for_page(app, pilot, chapter_uid="2")
        assert first.stylesheet == ""
        assert first.reading_anchor == saved_anchor

        await pilot.press("+")
        await pilot.pause()
        await wait_for_workers(app, 5)
        first = await wait_for_page(app, pilot, chapter_uid="2")
        await pilot.press("shift+up")
        await pilot.pause()
        await wait_for_workers(app, 5)
        first = await wait_for_page(app, pilot, chapter_uid="2")
        await pilot.press("shift+right")
        await pilot.pause()
        await wait_for_workers(app, 5)
        first = await wait_for_page(app, pilot, chapter_uid="2")
        assert (
            first.font_scale == 1.1
            and first.line_height == 1.8
            and first.letter_spacing_scale == 1.2
        )
        expected_anchor = first.reading_anchor
        assert expected_anchor == saved_anchor

        scenario.ch2_with_style = True
        scenario.requests.clear()
        await pilot.press("r")
        refreshed = await wait_for_page(app, pilot, chapter_uid="2", exclude=first)
        ch2_endpoints = [endpoint for endpoint, uid in scenario.requests if uid == "2"]
        assert "e_0" in ch2_endpoints and "e_2" in ch2_endpoints
        assert refreshed.stylesheet == scenario.style["source"]
        assert (
            refreshed.font_scale == 1.1
            and refreshed.line_height == 1.8
            and refreshed.letter_spacing_scale == 1.2
        )
        assert refreshed.reading_anchor == expected_anchor

        # 切到下一章再切回，应直接命中强刷更新后的新样式缓存
        await pilot.press("]")
        ch3 = await wait_for_page(app, pilot, chapter_uid="3", exclude=refreshed)
        scenario.requests.clear()
        await pilot.press("[")
        back = await wait_for_page(app, pilot, chapter_uid="2", exclude=ch3)
        assert [item for item in scenario.requests if item[1] == "2"] == []
        assert back.stylesheet == scenario.style["source"]


async def test_leaving_book_and_quick_switch_cancel_pending_prefetch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """离书返回书架或快速切章时立即取消挂起与进行中的后台预取任务。"""
    # 1. 离书返回书架：进行中且阻塞的第 3 章预取任务应被立即取消
    scenario = PrefetchScenario(tmp_path, blocked_uid="3")
    async with open_book(tmp_path, monkeypatch, scenario) as (app, pilot, timers):
        first = await wait_for_page(app, pilot, chapter_uid="2")
        await wait_until(pilot, lambda: len(timers.pending) == 1, description="挂起第 3 章预取定时")
        assert await timers.flush(pilot) == 1
        await asyncio.wait_for(scenario.blocked_started.wait(), 3)
        await pilot.press("escape")
        await asyncio.wait_for(scenario.blocked_cancelled.wait(), 3)
        await wait_for_library(app, pilot, wait_workers=False)
        assert isinstance(app.screen, LibraryScreen)
        assert first.picture.image is None

    # 2. 仍在防抖窗口内按 Esc 离书：挂起定时器被取消且不会为第 3 章发起请求
    scenario2 = PrefetchScenario(tmp_path / "leave-debounce", ch3_mode="illustrated")
    async with open_book(tmp_path / "leave-debounce", monkeypatch, scenario2) as (
        app,
        pilot,
        timers2,
    ):
        first2 = await wait_for_page(app, pilot, chapter_uid="2")
        reader = next(screen for screen in app.screen_stack if isinstance(screen, ReaderScreen))
        await wait_until(
            pilot,
            lambda: reader.prefetch_timer is not None and len(timers2.pending) == 1,
            description="等待第 3 章防抖定时器挂起",
        )
        await pilot.press("escape")
        await wait_for_library(app, pilot, wait_workers=False)
        assert isinstance(app.screen, LibraryScreen)
        assert reader.prefetch_timer is None
        assert timers2.pending == []
        assert await timers2.flush(pilot) == 0
        assert [item for item in scenario2.requests if item[1] == "3"] == []
        assert first2.picture.image is None

    # 3. 阻塞中的第 3 章预取期间按 ] 快速切章：旧预取被立即取消并顺利切入目标章
    scenario3 = PrefetchScenario(tmp_path / "switch-blocked", blocked_uid="3")
    async with open_book(tmp_path / "switch-blocked", monkeypatch, scenario3) as (
        app,
        pilot,
        timers3,
    ):
        first3 = await wait_for_page(app, pilot, chapter_uid="2")
        await wait_until(pilot, lambda: len(timers3.pending) == 1, description="挂起阻塞预取定时器")
        assert await timers3.flush(pilot) == 1
        await asyncio.wait_for(scenario3.blocked_started.wait(), 3)
        scenario3.blocked_uid = None
        await pilot.press("]")
        await asyncio.wait_for(scenario3.blocked_cancelled.wait(), 3)
        second3 = await wait_for_page(app, pilot, chapter_uid="3", exclude=first3)
        assert second3.document.chapter.uid == "3"

    # 4. 防抖窗口内按 ] / [ 快速切章：挂起预取定时器被取消且不为跳过的后续章浪费请求
    scenario4 = PrefetchScenario(tmp_path / "switch-debounce", ch3_mode="illustrated")
    async with open_book(tmp_path / "switch-debounce", monkeypatch, scenario4) as (
        app,
        pilot,
        timers4,
    ):
        first4 = await wait_for_page(app, pilot, chapter_uid="2")
        reader4 = next(screen for screen in app.screen_stack if isinstance(screen, ReaderScreen))
        await wait_until(
            pilot,
            lambda: reader4.prefetch_timer is not None and len(timers4.pending) == 1,
            description="等待第 2 章挂起预取定时器",
        )
        first_timer = timers4.pending[0]
        scenario4.requests.clear()
        await pilot.press("]")
        second4 = await wait_for_page(app, pilot, chapter_uid="3", exclude=first4)
        assert first_timer.stopped
        ch3_body_requests = [
            endpoint for endpoint, uid in scenario4.requests if uid == "3" and endpoint == "e_0"
        ]
        assert ch3_body_requests == ["e_0"]
        await wait_until(
            pilot,
            lambda: reader4.prefetch_timer is not None and len(timers4.pending) == 1,
            description="等待第 3 章挂起预取定时器",
        )
        ch4_timer = timers4.pending[0]
        await pilot.press("[")
        await wait_for_page(app, pilot, chapter_uid="2", exclude=second4)
        assert ch4_timer.stopped
        assert ch4_timer not in timers4.pending
        await timers4.flush(pilot)
        await wait_for_workers(app, 5)
        assert [item for item in scenario4.requests if item[1] == "4"] == []


@pytest.mark.parametrize("failure_mode", ["unauthorized", "network-error"])
async def test_prefetch_failure_stays_silent_without_logout_or_offline_flag(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_mode: str,
) -> None:
    """后台预取遇 401 或网络故障时保持静默：不登出、不弹新错误/告警、不置离线缓存标记。"""
    scenario = PrefetchScenario(tmp_path, ch3_mode=failure_mode)
    async with open_book(tmp_path, monkeypatch, scenario) as (app, pilot, timers):
        first = await wait_for_page(app, pilot, chapter_uid="2")
        await wait_until(pilot, lambda: len(timers.pending) == 1, description="挂起预取定时器")
        before_entries = set(app.task_entries.keys())
        assert await timers.flush(pilot) == 1
        await asyncio.wait_for(scenario.ch3_attempted.wait(), 3)
        await wait_for_workers(app, 5)
        await pilot.pause()
        assert app.screen is first
        assert not first.provider.using_cache
        new_alerts = [
            entry
            for key, entry in app.task_entries.items()
            if key not in before_entries and entry.level in ("error", "warning")
        ]
        assert new_alerts == []


async def test_round_trip_cached_chapter_switches_succeed_under_eager_task_factory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """tmp_path/monkeypatch 隔离缓存与终端；eager_task_factory 下经 []、目录与边界翻页往返切章不卡死。"""
    assert asyncio.get_running_loop().get_task_factory() is asyncio.eager_task_factory
    scenario = PrefetchScenario(tmp_path, ch3_mode="illustrated")
    async with open_book(tmp_path, monkeypatch, scenario) as (app, pilot, timers):
        first = await wait_for_page(app, pilot, chapter_uid="2")
        await wait_until(pilot, lambda: len(timers.pending) == 1, description="挂起第 3 章预取定时")
        assert await timers.flush(pilot) == 1
        await asyncio.wait_for(scenario.ch3_done.wait(), 5)
        await wait_for_workers(app, 5)
        await pilot.pause()

        scenario.requests.clear()
        await pilot.press("]")
        ch3 = await wait_for_page(app, pilot, chapter_uid="3", exclude=first)
        assert [item for item in scenario.requests if item[1] == "3"] == []

        await pilot.press("[")
        ch2 = await wait_for_page(app, pilot, chapter_uid="2", exclude=ch3)
        assert [item for item in scenario.requests if item[1] == "2"] == []

        scenario.requests.clear()
        await pilot.press("t", "j", "enter")
        ch3_from_toc = await wait_for_page(app, pilot, chapter_uid="3", exclude=ch2)
        assert [item for item in scenario.requests if item[1] == "3"] == []

        scenario.requests.clear()
        await pilot.press("h")
        ch2_from_edge = await wait_for_page(app, pilot, chapter_uid="2", exclude=ch3_from_toc)
        assert [item for item in scenario.requests if item[1] == "2"] == []
        assert ch2_from_edge.current_page == ch2_from_edge.session.page_count - 1
        assert not ch2_from_edge.document.from_cache
