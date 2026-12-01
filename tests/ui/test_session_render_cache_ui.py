"""真实阅读界面下验证会话渲染缓存、下一章 PDF 预渲染、结算并行预热与离书零残留。"""

import asyncio
import io
import json
import zipfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image
from textual.pilot import Pilot
from textual_image._terminal import CellSize, get_cell_size
from textual_image.renderable.tgp import Image as TGPRenderable

from weread_tui.account.account import AccountService
from weread_tui.account.credentials import Credentials, CredentialStore
from weread_tui.core.models import Book, Chapter, ChapterDocument
from weread_tui.reading.source_positions import prepare_document
from weread_tui.storage.progress import ProgressStore
from weread_tui.terminal import terminal
from weread_tui.ui.app import WereadApp
from weread_tui.ui.graphics_screen import GraphicsScreen
from weread_tui.ui.library import LibraryScreen
from weread_tui.ui.login import LoginScreen
from weread_tui.ui.reader import ReaderScreen
from weread_tui.ui.session_recovery import SessionExpired
from weread_tui.weread.chapter_protocol import encode_id


def _image_archive() -> bytes:
    """构造包含 picture-key 有效 PNG 图片的 ZIP 归档。"""
    image = io.BytesIO()
    Image.new("RGB", (8, 8), "blue").save(image, format="PNG")
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("Images/picture-key", image.getvalue())
    return archive.getvalue()


def _track_worker_jobs(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[list[asyncio.subprocess.Process], list[dict[str, Any]]]:
    """在真实渲染子进程管道边界记录进程实例与全部逐行 JSON 任务。"""
    spawn = asyncio.create_subprocess_exec
    spawned: list[asyncio.subprocess.Process] = []
    sent_jobs: list[dict[str, Any]] = []

    async def tracked_spawn(*command: str, **options: Any) -> asyncio.subprocess.Process:
        """启动真实子进程并记录每行发往 stdin 的 JSON 任务。"""
        process = await spawn(*command, **options)
        spawned.append(process)
        stdin = process.stdin
        if stdin is not None:
            original_write = stdin.write

            def record_write(data: bytes) -> None:
                """解析逐行 JSON 请求供测试断言缓存命中与预渲染行为。"""
                for raw in data.splitlines():
                    if raw.strip():
                        sent_jobs.append(json.loads(raw))
                original_write(data)

            monkeypatch.setattr(stdin, "write", record_write)
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", tracked_spawn)
    return spawned, sent_jobs


async def wait_for_settled_page(
    app: WereadApp,
    pilot: Pilot[None],
    *,
    chapter_uid: str | None = None,
    exclude: GraphicsScreen | None = None,
) -> GraphicsScreen:
    """等待目标图形页完成首帧展示且临时 chapter.pdf 归档完成。"""

    async def ready() -> GraphicsScreen:
        """轮询直到目标图形页首帧显示、非排版态且已归档会话临时 PDF。"""
        while True:
            screen = app.screen
            if (
                isinstance(screen, GraphicsScreen)
                and screen is not exclude
                and screen.picture.image is not None
                and not screen.rendering
                and screen.session.has_pdf
                and (chapter_uid is None or screen.document.chapter.uid == chapter_uid)
            ):
                return screen
            await pilot.pause(0.02)

    return await asyncio.wait_for(ready(), 15)


class SessionCacheScenario:
    """受控 HTTP 场景：支持多章阅读、动态样式切换、请求追踪与离线隔离。"""

    def __init__(self, tmp_path: Path) -> None:
        """tmp_path 隔离进度数据库与测试凭据。"""
        fixtures = Path(__file__).parents[1] / "fixtures"
        self.chapter = json.loads((fixtures / "chapter.json").read_text())
        self.illustrated = json.loads((fixtures / "illustrated-chapter.json").read_text())
        self.style = json.loads((fixtures / "hidden-heading-style.json").read_text())
        self.archive = _image_archive()
        self.ch2_with_style = False
        self.requests: list[tuple[str, str]] = []
        self.uids = {encode_id(str(uid)): str(uid) for uid in (2, 3, 4)}
        self.store = ProgressStore(tmp_path / "progress.sqlite3")
        self.credentials = CredentialStore()
        self.credentials.save(Credentials(vid="reader", skey="session", api_key="wrk-test"))

    async def respond(self, request: httpx.Request) -> httpx.Response:
        """响应书架、目录、正文、样式、插图及云端进度只读接口。"""
        path = request.url.path
        if path == "/r/weread-skills":
            return httpx.Response(503)
        if path == "/api/userInfo":
            return httpx.Response(200, json={})
        if path.startswith("/web/reader/"):
            uid = self.uids[path.rsplit("k", 1)[1]]
            self.requests.append((path, uid))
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
            fixture = self.illustrated if uid == "3" else self.chapter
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
            return httpx.Response(200, content=self.archive)
        if path in ("/web/login/renewal", "/api/skills/apikeyGet"):
            return httpx.Response(401)
        assert path == "/api/agent/gateway"
        api = json.loads(request.content)["api_name"]
        if api == "/shelf/sync":
            return httpx.Response(200, json={"books": [{"bookId": "1", "title": "会话缓存测试书"}]})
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
async def open_reading_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scenario: SessionCacheScenario,
    *,
    delay: float = 5.0,
) -> AsyncIterator[tuple[WereadApp, Pilot[None]]]:
    """隔离主目录、图形终端能力与预取延迟并进入测试书籍。"""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(terminal, "Image", TGPRenderable)
    monkeypatch.setattr(get_cell_size, "_result", CellSize(8, 16), raising=False)
    monkeypatch.setattr(ReaderScreen, "PREFETCH_DELAY_SECONDS", delay)
    app = WereadApp(
        AccountService(scenario.credentials, httpx.MockTransport(scenario.respond)), scenario.store
    )
    async with app.run_test(size=(100, 40)) as pilot:
        await pilot.pause()
        await asyncio.wait_for(app.workers.wait_for_complete(), 5)
        await pilot.press("enter")
        yield app, pilot


def _assert_disk_has_only_raw_cache(home: Path) -> None:
    """断言长期缓存目录下绝不残留任何渲染后的 PDF 或页面 PNG，仅允许原始缓存目录。"""
    cache_root = home / ".cache/weread-tui"
    assert list(cache_root.rglob("*.pdf")) == []
    assert list(cache_root.rglob("*.png")) == []
    render_root = cache_root / "render"
    if render_root.exists():
        assert list(render_root.iterdir()) == []


async def test_round_trip_chapter_switches_hit_session_cache_with_single_worker_and_zero_disk_residue(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """进入阅读清理遗留临时目录并复用单长驻子进程；往返切章零重排命中会话缓存，离书后磁盘零渲染残留。"""
    render_root = tmp_path / ".cache/weread-tui/render"
    orphan = render_root / "session-999999-orphan"
    orphan.mkdir(parents=True)
    (orphan / "chapter.pdf").write_bytes(b"%PDF-1.4")
    (orphan / "page-0.png").write_bytes(b"png")

    spawned, sent_jobs = _track_worker_jobs(monkeypatch)
    scenario = SessionCacheScenario(tmp_path)
    async with open_reading_session(tmp_path, monkeypatch, scenario, delay=5.0) as (app, pilot):
        ch2 = await wait_for_settled_page(app, pilot, chapter_uid="2")
        assert not orphan.exists()
        assert len(spawned) == 1

        # 切入第 3 章（首次访问，需排版一次，复用同一长驻子进程）。
        await pilot.press("]")
        ch3 = await wait_for_settled_page(app, pilot, chapter_uid="3", exclude=ch2)
        assert len(spawned) == 1

        # 往返切回第 2 章（[）、目录切回第 3 章（t）、边界翻回第 2 章（h）均零网络、零 paginate 命中会话缓存。
        scenario.requests.clear()
        paginate_before = sum(1 for job in sent_jobs if job["action"] == "paginate")
        await pilot.press("[")
        ch2_back = await wait_for_settled_page(app, pilot, chapter_uid="2", exclude=ch3)
        assert ch2_back.session.cache_hit is True
        assert sum(1 for job in sent_jobs if job["action"] == "paginate") == paginate_before
        assert [item for item in scenario.requests if item[1] == "2"] == []

        scenario.requests.clear()
        await pilot.press("t", "j", "enter")
        ch3_toc = await wait_for_settled_page(app, pilot, chapter_uid="3", exclude=ch2_back)
        assert ch3_toc.session.cache_hit is True
        assert sum(1 for job in sent_jobs if job["action"] == "paginate") == paginate_before
        assert [item for item in scenario.requests if item[1] == "3"] == []

        scenario.requests.clear()
        await pilot.press("h")
        ch2_edge = await wait_for_settled_page(app, pilot, chapter_uid="2", exclude=ch3_toc)
        assert ch2_edge.session.cache_hit is True
        assert ch2_edge.current_page == ch2_edge.session.page_count - 1
        assert [item for item in scenario.requests if item[1] == "2"] == []
        assert sum(1 for job in sent_jobs if job["action"] == "paginate") == paginate_before
        assert len(spawned) == 1

        # Esc 返回书架：立刻关闭长驻渲染进程并彻底删除整个会话渲染目录。
        await pilot.press("escape")
        await pilot.pause()
        await asyncio.wait_for(app.workers.wait_for_complete(), 5)
        assert isinstance(app.screen, LibraryScreen)
        assert spawned[0].returncode == 0
        _assert_disk_has_only_raw_cache(tmp_path)
        assert (tmp_path / ".cache/weread-tui/reading").is_dir()


async def test_r_force_refresh_invalidates_only_current_chapter_session_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """按 r 强刷当前章应失效该章会话渲染缓存并重新联网排版，同时保留锚点/排版设置且不影响其他已缓存章节。"""
    _, sent_jobs = _track_worker_jobs(monkeypatch)
    scenario = SessionCacheScenario(tmp_path)
    book = Book("reader", "1", "会话缓存测试书")
    chapter2 = Chapter("2", "第一章")
    doc2 = ChapterDocument(book, chapter2, scenario.chapter["source"], "epub")
    saved_anchor = prepare_document(doc2.source).anchor_from_source(doc2.source.index("你好"))
    scenario.store.save(doc2, saved_anchor, updated_at=100)

    async with open_reading_session(tmp_path, monkeypatch, scenario, delay=5.0) as (app, pilot):
        ch2 = await wait_for_settled_page(app, pilot, chapter_uid="2")
        await pilot.press("]")
        ch3 = await wait_for_settled_page(app, pilot, chapter_uid="3", exclude=ch2)
        await pilot.press("[")
        ch2_cached = await wait_for_settled_page(app, pilot, chapter_uid="2", exclude=ch3)
        assert ch2_cached.session.cache_hit is True

        scenario.ch2_with_style = True
        scenario.requests.clear()
        paginate_before = sum(1 for job in sent_jobs if job["action"] == "paginate")
        await pilot.press("r")
        refreshed = await wait_for_settled_page(app, pilot, chapter_uid="2", exclude=ch2_cached)
        assert refreshed.session.cache_hit is False
        assert sum(1 for job in sent_jobs if job["action"] == "paginate") == paginate_before + 1
        assert refreshed.stylesheet == scenario.style["source"]
        ch2_endpoints = [endpoint for endpoint, uid in scenario.requests if uid == "2"]
        assert "e_0" in ch2_endpoints and "e_2" in ch2_endpoints

        # 切到第 3 章仍应命中第 3 章未被失效的会话渲染缓存。
        paginate_after_refresh = sum(1 for job in sent_jobs if job["action"] == "paginate")
        await pilot.press("]")
        ch3_again = await wait_for_settled_page(app, pilot, chapter_uid="3", exclude=refreshed)
        assert ch3_again.session.cache_hit is True
        assert sum(1 for job in sent_jobs if job["action"] == "paginate") == paginate_after_refresh

        await pilot.press("escape")
        await pilot.pause()
        await asyncio.wait_for(app.workers.wait_for_complete(), 5)
    _assert_disk_has_only_raw_cache(tmp_path)


@pytest.mark.parametrize("exit_mode", ["escape", "quit", "session_expired", "logout"])
async def test_all_reader_exit_paths_destroy_worker_and_session_render_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    exit_mode: str,
) -> None:
    """离书、正常退出、会话失效收口与退出登录四条路径均彻底关闭渲染子进程并清空所有会话 PDF/PNG。"""
    spawned, _ = _track_worker_jobs(monkeypatch)
    scenario = SessionCacheScenario(tmp_path)
    async with open_reading_session(tmp_path, monkeypatch, scenario, delay=5.0) as (app, pilot):
        await wait_for_settled_page(app, pilot, chapter_uid="2")
        reader = next(screen for screen in app.screen_stack if isinstance(screen, ReaderScreen))
        assert len(spawned) == 1
        assert spawned[0].returncode is None

        if exit_mode == "escape":
            await pilot.press("escape")
            await pilot.pause()
            await asyncio.wait_for(app.workers.wait_for_complete(), 5)
            assert isinstance(app.screen, LibraryScreen)
        elif exit_mode == "quit":
            await app.action_quit()
        elif exit_mode == "session_expired":
            await app.on_session_expired(SessionExpired(reader))
            await pilot.pause()
            assert isinstance(app.screen, LoginScreen)
        else:
            await app.logout()
            await pilot.pause()
            assert isinstance(app.screen, LoginScreen)

        assert spawned[0].returncode is not None
        _assert_disk_has_only_raw_cache(tmp_path)


async def test_idle_prefetch_prerenders_next_chapter_pdf_and_first_two_pages_for_instant_switch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """停稳后后台预取除原始缓存外还低优先级预渲染下一章临时 PDF、PageMap 与首 2 页 PNG，切入下一章与翻至次页均零重排零渲染 IPC。"""
    spawned, sent_jobs = _track_worker_jobs(monkeypatch)
    scenario = SessionCacheScenario(tmp_path)
    # 替换第 3 章正文为稳定 3 页，用于验证首 2 页预栅格化与第 3 页按需复用临时 PDF。
    multi_page_ch3 = (
        "<html><body>"
        "<p>下一章第零页正文</p>"
        '<p style="break-before:page">下一章第一页正文</p>'
        '<p style="break-before:page">下一章第二页正文</p>'
        "</body></html>"
    )
    from weread_tui.weread.provider import WereadProvider

    original_prefetch = WereadProvider.prefetch_chapter

    async def prefetch_with_multipage_ch3(
        provider: WereadProvider, book: Book, chapter: Chapter
    ) -> bool:
        """走真实预取流程，再为第 3 章写入 3 页测试原始正文与空样式以便验证首 2 页预渲染。"""
        ok = await original_prefetch(provider, book, chapter)
        if ok and chapter.uid == "3" and provider.read_cache is not None:
            doc = ChapterDocument(book, chapter, multi_page_ch3, "epub")
            provider.read_cache.save(
                ("chapter", book.book_id, chapter.uid), {"source": doc.source, "format": doc.format}
            )
            provider.read_cache.save(
                ("stylesheet", book.book_id, chapter.uid, doc.revision), {"stylesheet": ""}
            )
        return ok

    monkeypatch.setattr(WereadProvider, "prefetch_chapter", prefetch_with_multipage_ch3)

    async with open_reading_session(tmp_path, monkeypatch, scenario, delay=0.05) as (app, pilot):
        ch2 = await wait_for_settled_page(app, pilot, chapter_uid="2")
        await pilot.pause(0.15)
        await asyncio.wait_for(app.workers.wait_for_complete(), 15)

        prerender_jobs = [
            job for job in sent_jobs if job["action"] == "paginate" and job.get("write_pdf") is True
        ]
        assert len(prerender_jobs) == 1
        assert prerender_jobs[0].get("initial_pages") == [0, 1]

        # 顺翻进入已预渲染的第 3 章：先调大防抖窗口隔离第 4 章预取，验证切入第 3 章及翻至第 2 页零子进程 IPC。
        monkeypatch.setattr(ReaderScreen, "PREFETCH_DELAY_SECONDS", 5.0)
        scenario.requests.clear()
        jobs_before_switch = len(sent_jobs)
        await pilot.press("]")
        ch3 = await wait_for_settled_page(app, pilot, chapter_uid="3", exclude=ch2)
        assert ch3.session.cache_hit is True
        assert ch3.session.page_count == 3
        assert ch3.current_page == 0
        assert [item for item in scenario.requests if item[1] == "3"] == []
        assert len(sent_jobs) == jobs_before_switch

        # 翻到已预栅格化的第 2 页（index=1）：无需重新 paginate，邻页暖机仅按需栅格化第 3 页（index=2）。
        await pilot.press("l")
        await asyncio.wait_for(app.workers.wait_for_complete(), 15)
        assert ch3.current_page == 1
        assert [job["action"] for job in sent_jobs[jobs_before_switch:]] == ["rasterize"]
        assert sent_jobs[-1]["index"] == 2
        assert len(spawned) == 1

        await pilot.press("escape")
        await pilot.pause()
        await asyncio.wait_for(app.workers.wait_for_complete(), 5)
    _assert_disk_has_only_raw_cache(tmp_path)


@pytest.mark.parametrize(
    "action", ["page_turn", "reflow", "switch_chapter", "force_refresh", "leave"]
)
async def test_foreground_actions_immediately_preempt_and_cancel_background_next_chapter_prerender(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    action: str,
) -> None:
    """前台翻页、重排、切章、强刷与离书均应立即抢占取消进行中的下一章后台预渲染且不弹错误告警。"""
    scenario = SessionCacheScenario(tmp_path)
    from weread_tui.weread.provider import WereadProvider

    original_get_chapter = WereadProvider.get_chapter

    async def multipage_ch2(
        provider: WereadProvider,
        book: Book,
        chapter: Chapter,
        *,
        prefer_cache: bool = False,
    ) -> ChapterDocument:
        """为第 2 章提供多页正文以支持翻页抢占测试。"""
        doc = await original_get_chapter(provider, book, chapter, prefer_cache=prefer_cache)
        if chapter.uid == "2":
            return ChapterDocument(book, chapter, "前台翻页抢占测试正文。" * 600, "txt")
        return doc

    monkeypatch.setattr(WereadProvider, "get_chapter", multipage_ch2)

    prerender_started = asyncio.Event()
    prerender_cancelled = asyncio.Event()

    async with open_reading_session(tmp_path, monkeypatch, scenario, delay=0.05) as (app, pilot):
        ch2 = await wait_for_settled_page(app, pilot, chapter_uid="2")
        assert ch2.session.page_count >= 3
        reader = next(screen for screen in app.screen_stack if isinstance(screen, ReaderScreen))
        original_request = reader.render_workspace.worker.request
        block_prerender = True

        async def gated_request(job: dict[str, Any]) -> dict[str, Any]:
            """仅挂起后台预渲染任务（write_pdf=True），其余前台渲染走真实子进程。"""
            if block_prerender and job.get("action") == "paginate" and job.get("write_pdf") is True:
                prerender_started.set()
                try:
                    await asyncio.Future[None]()
                except asyncio.CancelledError:
                    prerender_cancelled.set()
                    raise
            return await original_request(job)

        monkeypatch.setattr(reader.render_workspace.worker, "request", gated_request)

        # 触发后台预取并等待后台预渲染进入执行。
        await asyncio.wait_for(prerender_started.wait(), 5)
        before_entries = set(app.task_entries.keys())
        block_prerender = False

        if action == "page_turn":
            await pilot.press("l", "l")
            await asyncio.wait_for(prerender_cancelled.wait(), 3)
            await pilot.pause(0.1)
            assert ch2.current_page == 2
        elif action == "reflow":
            await pilot.press("+")
            await asyncio.wait_for(prerender_cancelled.wait(), 3)
            async with asyncio.timeout(15):
                while ch2.rendered_settings != (1.1, 1.6):
                    await pilot.pause(0.02)
        elif action == "switch_chapter":
            await pilot.press("]")
            await asyncio.wait_for(prerender_cancelled.wait(), 3)
            ch3 = await wait_for_settled_page(app, pilot, chapter_uid="3", exclude=ch2)
            assert ch3.document.chapter.uid == "3"
        elif action == "force_refresh":
            await pilot.press("r")
            await asyncio.wait_for(prerender_cancelled.wait(), 3)
            refreshed = await wait_for_settled_page(app, pilot, chapter_uid="2", exclude=ch2)
            assert refreshed.document.chapter.uid == "2"
        else:
            await pilot.press("escape")
            await asyncio.wait_for(prerender_cancelled.wait(), 3)
            await pilot.pause()
            await asyncio.wait_for(app.workers.wait_for_complete(), 5)
            assert isinstance(app.screen, LibraryScreen)
            _assert_disk_has_only_raw_cache(tmp_path)

        render_alerts = [
            entry
            for key, entry in app.task_entries.items()
            if key not in before_entries
            and entry.level in ("error", "warning")
            and not entry.text.startswith("同步失败")
        ]
        assert render_alerts == []


async def test_background_prerender_failure_stays_silent_and_logs_sanitized_warning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """后台下一章预渲染失败仅记脱敏告警日志，不弹错误通知、不置离线标记也不打扰当前阅读。"""
    from weread_tui.core import diagnostics
    from weread_tui.rendering.graphics_render import RenderError

    scenario = SessionCacheScenario(tmp_path)
    attempted = asyncio.Event()

    async with open_reading_session(tmp_path, monkeypatch, scenario, delay=0.05) as (app, pilot):
        assert diagnostics.configure()
        log = tmp_path / ".local/state/weread-tui/weread.log"
        ch2 = await wait_for_settled_page(app, pilot, chapter_uid="2")
        reader = next(screen for screen in app.screen_stack if isinstance(screen, ReaderScreen))
        original_request = reader.render_workspace.worker.request

        async def fail_prerender(job: dict[str, Any]) -> dict[str, Any]:
            """仅让后台预渲染抛出携带敏感文本的 RenderError，验证静默与脱敏。"""
            if job.get("action") == "paginate" and job.get("write_pdf") is True:
                attempted.set()
                raise RenderError("secret-prerender-payload")
            return await original_request(job)

        monkeypatch.setattr(reader.render_workspace.worker, "request", fail_prerender)
        before_entries = set(app.task_entries.keys())
        before_size = log.stat().st_size

        await asyncio.wait_for(attempted.wait(), 5)
        await asyncio.wait_for(app.workers.wait_for_complete(), 10)
        await pilot.pause()

        assert app.screen is ch2
        assert not ch2.provider.using_cache
        new_alerts = [
            entry
            for key, entry in app.task_entries.items()
            if key not in before_entries and entry.level in ("error", "warning")
        ]
        assert new_alerts == []
        content = log.read_bytes()[before_size:].decode()
        assert "render.prerender.failed" in content
        assert "secret-prerender-payload" not in content


async def test_settlement_warms_target_chapter_raw_cache_in_parallel_without_writing_new_position(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """切章等待旧章结算期间并行只读预热目标章原始缓存；结算完成前不写新章进度，结算后直接命中不重复拉正文。"""
    scenario = SessionCacheScenario(tmp_path)
    ch3_warmed = asyncio.Event()
    original_respond = scenario.respond

    async def tracked_respond(request: httpx.Request) -> httpx.Response:
        """在原始场景响应上记录第 3 章插图归档完成信号，验证结算期并行只读预热。"""
        response = await original_respond(request)
        if request.url.host == "res.weread.qq.com":
            ch3_warmed.set()
        return response

    monkeypatch.setattr(scenario, "respond", tracked_respond)

    async with open_reading_session(tmp_path, monkeypatch, scenario, delay=5.0) as (app, pilot):
        ch2 = await wait_for_settled_page(app, pilot, chapter_uid="2")
        reader = next(screen for screen in app.screen_stack if isinstance(screen, ReaderScreen))
        before_position = scenario.store.load("reader", "1")
        assert before_position is not None and before_position.chapter_uid == "2"

        settle_entered = asyncio.Event()
        settle_release = asyncio.Event()
        original_settle = reader.settle_before_transition

        async def gated_settle(*, local_only: bool = False) -> None:
            """阻塞旧章结算窗口，验证并行预热与旧章先于新章落盘的安全边界。"""
            settle_entered.set()
            await settle_release.wait()
            await original_settle(local_only=local_only)

        monkeypatch.setattr(reader, "settle_before_transition", gated_settle)
        scenario.requests.clear()

        try:
            await pilot.press("]")
            await asyncio.wait_for(settle_entered.wait(), 3)
            # 旧章结算尚未放行期间，第 3 章原始正文、样式与插图已在后台并行预热完成。
            await asyncio.wait_for(ch3_warmed.wait(), 5)
            assert not settle_release.is_set()
            assert reader.chapter.uid == "2"
            assert scenario.store.load("reader", "1") == before_position
        finally:
            settle_release.set()

        ch3 = await wait_for_settled_page(app, pilot, chapter_uid="3", exclude=ch2)
        assert ch3.document.chapter.uid == "3"
        after_position = scenario.store.load("reader", "1")
        assert after_position is not None and after_position.chapter_uid == "3"
        ch3_body_requests = [
            endpoint for endpoint, uid in scenario.requests if uid == "3" and endpoint == "e_0"
        ]
        assert ch3_body_requests == ["e_0"]


@pytest.mark.parametrize("interruption", ["reselect", "leave"])
async def test_reselect_or_leave_during_settlement_immediately_cancels_old_target_warmup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    interruption: str,
) -> None:
    """等待旧章结算期间改选其他章节或取消离书时，必须立即终止旧目标章预热任务。"""
    scenario = SessionCacheScenario(tmp_path)
    ch3_started = asyncio.Event()
    ch3_cancelled = asyncio.Event()
    ch4_warmed = asyncio.Event()
    original_respond = scenario.respond

    async def controlled_respond(request: httpx.Request) -> httpx.Response:
        """挂起第 3 章只读请求以验证改选/离书立即取消，同时观测第 4 章改选预热。"""
        path = request.url.path
        if path.startswith("/web/reader/") and scenario.uids[path.rsplit("k", 1)[1]] == "3":
            ch3_started.set()
            try:
                await asyncio.Future[None]()
            except asyncio.CancelledError:
                ch3_cancelled.set()
                raise
        response = await original_respond(request)
        if path.endswith("/e_3") and scenario.uids[json.loads(request.content)["c"]] == "4":
            ch4_warmed.set()
        return response

    monkeypatch.setattr(scenario, "respond", controlled_respond)

    async with open_reading_session(tmp_path, monkeypatch, scenario, delay=5.0) as (app, pilot):
        ch2 = await wait_for_settled_page(app, pilot, chapter_uid="2")
        reader = next(screen for screen in app.screen_stack if isinstance(screen, ReaderScreen))
        before_position = scenario.store.load("reader", "1")
        assert before_position is not None and before_position.chapter_uid == "2"

        settle_entered = asyncio.Event()
        settle_release = asyncio.Event()
        original_settle = reader.settle_before_transition

        async def gated_settle(*, local_only: bool = False) -> None:
            """阻塞旧章结算窗口，便于测试结算途中的改选与离书取消。"""
            if not local_only:
                settle_entered.set()
                await settle_release.wait()
            await original_settle(local_only=local_only)

        monkeypatch.setattr(reader, "settle_before_transition", gated_settle)

        try:
            await pilot.press("]")
            await asyncio.wait_for(settle_entered.wait(), 3)
            await asyncio.wait_for(ch3_started.wait(), 3)
            assert not ch3_cancelled.is_set()

            if interruption == "reselect":
                # 结算期间改选第 4 章：立即终止第 3 章预热并改为并行预热第 4 章，且不提前写新章位置。
                await pilot.press("]")
                await asyncio.wait_for(ch3_cancelled.wait(), 3)
                await asyncio.wait_for(ch4_warmed.wait(), 5)
                assert not settle_release.is_set()
                assert scenario.store.load("reader", "1") == before_position
                settle_release.set()
                ch4 = await wait_for_settled_page(app, pilot, chapter_uid="4", exclude=ch2)
                assert ch4.document.chapter.uid == "4"
                saved = scenario.store.load("reader", "1")
                assert saved is not None and saved.chapter_uid == "4"
            else:
                # 结算期间按 Esc 离书：立即终止第 3 章预热，释放结算后返回书架且磁盘零渲染残留。
                app.simulate_key("escape")
                await asyncio.wait_for(ch3_cancelled.wait(), 3)
                assert not settle_release.is_set()
                settle_release.set()
                await pilot.pause()
                await asyncio.wait_for(app.workers.wait_for_complete(), 5)
                assert isinstance(app.screen, LibraryScreen)
                assert scenario.store.load("reader", "1") == before_position
                _assert_disk_has_only_raw_cache(tmp_path)
        finally:
            settle_release.set()


async def test_custom_font_scale_persists_across_chapter_switch_and_hits_prerendered_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """调整字号后后台预渲染按当前字号生成下一章缓存；切入下一章应保留字号并零 paginate 命中预渲染缓存。"""
    _, sent_jobs = _track_worker_jobs(monkeypatch)
    scenario = SessionCacheScenario(tmp_path)
    async with open_reading_session(tmp_path, monkeypatch, scenario, delay=0.05) as (app, pilot):
        ch2 = await wait_for_settled_page(app, pilot, chapter_uid="2")
        assert ch2.font_scale == pytest.approx(1.0)

        # 放大字号并等待当前章重排停稳及下一章后台预渲染完成。
        await pilot.press("+")
        async with asyncio.timeout(15):
            while not (
                isinstance(app.screen, GraphicsScreen)
                and app.screen.font_scale > 1.0
                and not app.screen.rendering
                and app.screen.session.has_pdf
            ):
                await pilot.pause(0.02)
        enlarged_scale = ch2.font_scale
        enlarged_font_size = ch2.font_size
        enlarged_line_height = ch2.line_height

        # 等待以放大后字号执行的下一章后台预渲染落入工作区。
        async with asyncio.timeout(15):
            while not any(
                job["action"] == "paginate"
                and job.get("write_pdf") is True
                and float(job.get("font_size", 0.0)) == pytest.approx(enlarged_font_size)
                for job in sent_jobs
            ):
                await pilot.pause(0.05)
        await asyncio.wait_for(app.workers.wait_for_complete(), 15)

        # 冻结第 4 章预取延迟，切入第 3 章验证字号继承且零 paginate 命中预渲染缓存。
        monkeypatch.setattr(ReaderScreen, "PREFETCH_DELAY_SECONDS", 5.0)
        paginate_before = sum(1 for job in sent_jobs if job["action"] == "paginate")
        await pilot.press("]")
        ch3 = await wait_for_settled_page(app, pilot, chapter_uid="3", exclude=ch2)
        assert ch3.font_scale == pytest.approx(enlarged_scale)
        assert ch3.line_height == pytest.approx(enlarged_line_height)
        assert ch3.session.cache_hit is True
        assert sum(1 for job in sent_jobs if job["action"] == "paginate") == paginate_before

        await pilot.press("escape")
        await pilot.pause()
        await asyncio.wait_for(app.workers.wait_for_complete(), 5)
    _assert_disk_has_only_raw_cache(tmp_path)
