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
from support.fake_timer import ManualTimerController
from support.ui_harness import (
    make_render_worker_factory,
    track_fake_workers,
    wait_for_library,
    wait_for_page,
    wait_for_render_settled,
    wait_for_workers,
    wait_until,
)
from textual.pilot import Pilot
from textual.widgets import ListView
from textual_image.renderable.tgp import Image as TGPRenderable

from weread_cli.account.account import AccountService
from weread_cli.account.credentials import Credentials, CredentialStore
from weread_cli.core.models import Book, Chapter, ChapterDocument
from weread_cli.reading.source_positions import prepare_document
from weread_cli.rendering.graphics_render import RenderWorkerFactory
from weread_cli.rendering.render_spec import DynamicLayout
from weread_cli.storage.progress import ProgressStore
from weread_cli.terminal import terminal
from weread_cli.ui.app import WereadApp
from weread_cli.ui.graphics_screen import GraphicsScreen
from weread_cli.ui.library import LibraryScreen
from weread_cli.ui.login import LoginScreen
from weread_cli.ui.reader import ReaderScreen
from weread_cli.ui.session_recovery import SessionExpired
from weread_cli.weread.chapter_protocol import encode_id


def _image_archive() -> bytes:
    """构造包含 picture-key 有效 PNG 图片的 ZIP 归档。"""
    image = io.BytesIO()
    Image.new("RGB", (8, 8), "blue").save(image, format="PNG")
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("Images/picture-key", image.getvalue())
    return archive.getvalue()


async def wait_for_settled_page(
    app: WereadApp,
    pilot: Pilot[None],
    *,
    chapter_uid: str | None = None,
    exclude: GraphicsScreen | None = None,
) -> GraphicsScreen:
    """等待目标图形页完成首帧展示且临时 chapter.pdf 归档完成。"""
    screen = await wait_for_page(
        app,
        pilot,
        chapter_uid=chapter_uid,
        exclude=exclude,
        require_pdf=True,
    )
    await wait_for_render_settled(screen, pilot, require_frame=True)
    return screen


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
        if path == "/web/login/renewal":
            return httpx.Response(401)
        if path == "/api/skills/apikeyGet":
            return httpx.Response(200, json={"apikey": "wrk-test"})
        if path == "/web/book/read":
            return httpx.Response(200, json={"succ": 1})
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
    render_worker_factory: RenderWorkerFactory | None = None,
) -> AsyncIterator[tuple[WereadApp, Pilot[None], ManualTimerController]]:
    """隔离主目录、图形终端能力，接管 ReaderScreen 预取定时器并进入测试书籍。"""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(terminal, "Image", TGPRenderable)
    timers = ManualTimerController.patch_widget_timers(monkeypatch, ReaderScreen)
    app = WereadApp(
        AccountService(scenario.credentials, httpx.MockTransport(scenario.respond)),
        scenario.store,
        render_worker_factory=render_worker_factory,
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


def _assert_disk_has_only_raw_cache(home: Path) -> None:
    """断言长期缓存目录下绝不残留任何渲染后的 PDF 或页面 PNG，仅允许原始缓存目录。"""
    cache_root = home / ".cache/weread-cli"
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
    render_root = tmp_path / ".cache/weread-cli/render"
    orphan = render_root / "session-999999-orphan"
    orphan.mkdir(parents=True)
    (orphan / "chapter.pdf").write_bytes(b"%PDF-1.4")
    (orphan / "page-0.png").write_bytes(b"png")

    spawned, sent_jobs = track_fake_workers(monkeypatch)
    scenario = SessionCacheScenario(tmp_path)
    async with open_reading_session(tmp_path, monkeypatch, scenario) as (app, pilot, _timers):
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

        # Esc 返回书架：立刻关闭渲染执行器并彻底删除整个会话渲染目录。
        await pilot.press("escape")
        await wait_for_library(app, pilot, timeout=5.0)
        assert isinstance(app.screen, LibraryScreen)
        assert spawned[0].pid is None
        assert spawned[0].close_count >= 1
        _assert_disk_has_only_raw_cache(tmp_path)
        assert (tmp_path / ".cache/weread-cli/reading").is_dir()


async def test_r_force_refresh_invalidates_only_current_chapter_session_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """按 r 强刷当前章应失效该章会话渲染缓存并重新联网排版，同时保留锚点/排版设置且不影响其他已缓存章节。"""
    _, sent_jobs = track_fake_workers(monkeypatch)
    scenario = SessionCacheScenario(tmp_path)
    book = Book("reader", "1", "会话缓存测试书")
    chapter2 = Chapter("2", "第一章")
    doc2 = ChapterDocument(book, chapter2, scenario.chapter["source"], "epub")
    saved_anchor = prepare_document(doc2.source).anchor_from_source(doc2.source.index("你好"))
    scenario.store.save(doc2, saved_anchor, updated_at=100)

    async with open_reading_session(tmp_path, monkeypatch, scenario) as (app, pilot, _timers):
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
        await wait_for_library(app, pilot, timeout=5.0)
    _assert_disk_has_only_raw_cache(tmp_path)


@pytest.mark.parametrize("exit_mode", ["escape", "quit", "session_expired", "logout"])
async def test_all_reader_exit_paths_destroy_worker_and_session_render_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    exit_mode: str,
) -> None:
    """离书、正常退出、会话失效收口与退出登录四条路径均彻底关闭渲染子进程并清空所有会话 PDF/PNG。"""
    spawned, _ = track_fake_workers(monkeypatch)
    scenario = SessionCacheScenario(tmp_path)
    async with open_reading_session(tmp_path, monkeypatch, scenario) as (app, pilot, _timers):
        await wait_for_settled_page(app, pilot, chapter_uid="2")
        reader = next(screen for screen in app.screen_stack if isinstance(screen, ReaderScreen))
        assert len(spawned) == 1
        assert spawned[0].pid is not None

        if exit_mode == "escape":
            await pilot.press("escape")
            await wait_for_library(app, pilot, timeout=5.0)
            assert isinstance(app.screen, LibraryScreen)
        elif exit_mode == "quit":
            await app.action_quit()
        elif exit_mode == "session_expired":
            await app.on_session_expired(SessionExpired(reader))
            await wait_until(
                pilot,
                lambda: isinstance(app.screen, LoginScreen),
                description="会话失效切回登录屏",
            )
            assert isinstance(app.screen, LoginScreen)
        else:
            await app.logout()
            await wait_until(
                pilot,
                lambda: isinstance(app.screen, LoginScreen),
                description="退出登录切回登录屏",
            )
            assert isinstance(app.screen, LoginScreen)

        assert spawned[0].pid is None
        assert spawned[0].close_count >= 1
        _assert_disk_has_only_raw_cache(tmp_path)


async def test_idle_prefetch_prerenders_next_chapter_pdf_and_first_two_pages_for_instant_switch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """停稳后后台预取除原始缓存外还低优先级预渲染下一章临时 PDF、PageMap 与首 2 页 PNG，切入下一章与翻至次页均零重排零渲染 IPC。"""
    spawned, sent_jobs = track_fake_workers(monkeypatch)
    scenario = SessionCacheScenario(tmp_path)
    # 替换第 3 章正文为稳定 3 页，用于验证首 2 页预栅格化与第 3 页按需复用临时 PDF。
    multi_page_ch3 = (
        "<html><body>"
        "<p>下一章第零页正文</p>"
        '<p style="break-before:page">下一章第一页正文</p>'
        '<p style="break-before:page">下一章第二页正文</p>'
        "</body></html>"
    )
    from weread_cli.weread.provider import WereadProvider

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
    monkeypatch.setattr(terminal, "_terminal_colors", ("#c0caf5", "#24283b"))

    async with open_reading_session(tmp_path, monkeypatch, scenario) as (app, pilot, timers):
        ch2 = await wait_for_settled_page(app, pilot, chapter_uid="2")
        await wait_until(pilot, lambda: len(timers.pending) == 1, description="挂起第 3 章预取定时")
        assert await timers.flush(pilot) == 1
        await wait_for_workers(app, 15)

        foreground_jobs = [
            job for job in sent_jobs if job["action"] == "paginate" and not job.get("write_pdf")
        ]
        assert foreground_jobs and foreground_jobs[0].get("background") == "#24283b"

        prerender_jobs = [
            job for job in sent_jobs if job["action"] == "paginate" and job.get("write_pdf") is True
        ]
        assert len(prerender_jobs) == 1
        assert prerender_jobs[0].get("initial_pages") == [0, 1]
        assert prerender_jobs[0].get("background") == "#24283b"

        # 顺翻进入已预渲染的第 3 章：受控定时器保持第 4 章预取未触发，验证切入第 3 章及翻至第 2 页零子进程 IPC。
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
        await wait_for_workers(app, 15)
        assert ch3.current_page == 1
        assert [job["action"] for job in sent_jobs[jobs_before_switch:]] == ["rasterize"]
        assert sent_jobs[-1]["index"] == 2
        assert len(spawned) == 1

        await pilot.press("escape")
        await wait_for_library(app, pilot, timeout=5.0)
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
    from weread_cli.weread.provider import WereadProvider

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
    block_prerender = True

    async def gated_request(job: dict[str, Any]) -> None:
        """仅挂起后台预渲染任务（write_pdf=True），其余前台渲染走默认内存排版。"""
        if block_prerender and job.get("action") == "paginate" and job.get("write_pdf") is True:
            prerender_started.set()
            try:
                await asyncio.Future[None]()
            except asyncio.CancelledError:
                prerender_cancelled.set()
                raise

    async with open_reading_session(
        tmp_path,
        monkeypatch,
        scenario,
        render_worker_factory=make_render_worker_factory(on_request=gated_request),
    ) as (app, pilot, timers):
        ch2 = await wait_for_settled_page(app, pilot, chapter_uid="2")
        assert ch2.session.page_count >= 3

        # 触发后台预取并等待后台预渲染进入执行。
        await wait_until(pilot, lambda: len(timers.pending) == 1, description="挂起第 3 章预取定时")
        assert await timers.flush(pilot) == 1
        await asyncio.wait_for(prerender_started.wait(), 5)
        before_entries = set(app.task_entries.keys())
        block_prerender = False

        if action == "page_turn":
            await pilot.press("l", "l")
            await asyncio.wait_for(prerender_cancelled.wait(), 3)
            await wait_until(
                pilot,
                lambda: ch2.current_page == 2 and not ch2.rendering,
                description="翻页抢占预渲染并完成页码更新",
            )
            assert ch2.current_page == 2
        elif action == "reflow":
            await pilot.press("+")
            await asyncio.wait_for(prerender_cancelled.wait(), 3)
            await wait_until(
                pilot,
                lambda: ch2.rendered_layout == DynamicLayout(1.1, 1.6, 1.0) and not ch2.rendering,
                timeout=15.0,
                description="重排抢占预渲染并更新排版设置",
            )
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
            await wait_for_library(app, pilot, timeout=5.0)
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
    from weread_cli.core import diagnostics
    from weread_cli.rendering.graphics_render import RenderError

    scenario = SessionCacheScenario(tmp_path)
    attempted = asyncio.Event()
    allow_prerender = asyncio.Event()

    async def fail_prerender(job: dict[str, Any]) -> None:
        """在配置好诊断日志后让后台预渲染抛出携带敏感文本的 RenderError，验证静默与脱敏。"""
        if job.get("action") == "paginate" and job.get("write_pdf") is True:
            await allow_prerender.wait()
            attempted.set()
            raise RenderError("secret-prerender-payload")

    async with open_reading_session(
        tmp_path,
        monkeypatch,
        scenario,
        render_worker_factory=make_render_worker_factory(on_request=fail_prerender),
    ) as (app, pilot, timers):
        assert diagnostics.configure()
        log = tmp_path / ".local/state/weread-cli/weread.log"
        ch2 = await wait_for_settled_page(app, pilot, chapter_uid="2")
        before_entries = set(app.task_entries.keys())
        before_size = log.stat().st_size
        allow_prerender.set()
        await wait_until(pilot, lambda: len(timers.pending) == 1, description="挂起第 3 章预取定时")
        assert await timers.flush(pilot) == 1

        await asyncio.wait_for(attempted.wait(), 5)
        await wait_for_workers(app, 10)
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


async def test_chapter_switch_loads_target_without_settlement_and_reuses_session_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """切章不触发阻塞结算，直接加载目标章并落盘新章位置；切回已访章零网络且零重排命中会话缓存。"""
    _, sent_jobs = track_fake_workers(monkeypatch)
    scenario = SessionCacheScenario(tmp_path)

    async with open_reading_session(tmp_path, monkeypatch, scenario) as (app, pilot, _timers):
        ch2 = await wait_for_settled_page(app, pilot, chapter_uid="2")
        reader = next(screen for screen in app.screen_stack if isinstance(screen, ReaderScreen))
        settle_called = False

        async def forbid_settle() -> None:
            """切章不得再触发同步阻塞或本地强制结算。"""
            nonlocal settle_called
            settle_called = True
            raise AssertionError("切章不应触发 settle_local_only")

        monkeypatch.setattr(reader.coordinator, "settle_local_only", forbid_settle)
        scenario.requests.clear()

        await pilot.press("]")
        ch3 = await wait_for_settled_page(app, pilot, chapter_uid="3", exclude=ch2)
        assert not settle_called
        assert ch3.document.chapter.uid == "3"
        after_position = scenario.store.load("reader", "1")
        assert after_position is not None and after_position.chapter_uid == "3"
        ch3_body_requests = [
            endpoint for endpoint, uid in scenario.requests if uid == "3" and endpoint == "e_0"
        ]
        assert ch3_body_requests == ["e_0"]

        # 切回第 2 章：直接命中会话渲染缓存与原始阅读缓存，零正文请求、零重新排版。
        scenario.requests.clear()
        sent_jobs.clear()
        await pilot.press("[")
        ch2_again = await wait_for_settled_page(app, pilot, chapter_uid="2", exclude=ch3)
        assert not settle_called
        assert ch2_again.document.chapter.uid == "2"
        assert scenario.requests == []
        assert not any(job["action"] == "paginate" for job in sent_jobs)


@pytest.mark.parametrize("interruption", ["reselect", "leave"])
async def test_reselect_or_leave_during_chapter_load_cancels_old_target_request(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    interruption: str,
) -> None:
    """加载目标新章期间改选其他章节或按 Esc 离书时，必须立即取消旧目标章加载请求。"""
    scenario = SessionCacheScenario(tmp_path)
    ch3_started = asyncio.Event()
    ch3_cancelled = asyncio.Event()
    original_respond = scenario.respond

    async def controlled_respond(request: httpx.Request) -> httpx.Response:
        """挂起第 3 章只读请求以验证改选/离书立即取消。"""
        path = request.url.path
        if path.startswith("/web/reader/") and scenario.uids[path.rsplit("k", 1)[1]] == "3":
            ch3_started.set()
            try:
                await asyncio.Future[None]()
            except asyncio.CancelledError:
                ch3_cancelled.set()
                raise
        return await original_respond(request)

    monkeypatch.setattr(scenario, "respond", controlled_respond)

    async with open_reading_session(tmp_path, monkeypatch, scenario) as (app, pilot, _timers):
        ch2 = await wait_for_settled_page(app, pilot, chapter_uid="2")
        before_position = scenario.store.load("reader", "1")
        assert before_position is not None and before_position.chapter_uid == "2"

        await pilot.press("]")
        await asyncio.wait_for(ch3_started.wait(), 3)
        assert not ch3_cancelled.is_set()

        if interruption == "reselect":
            # 加载第 3 章期间改选第 4 章：立即取消第 3 章加载并直接切入第 4 章。
            await pilot.press("]")
            await asyncio.wait_for(ch3_cancelled.wait(), 3)
            ch4 = await wait_for_settled_page(app, pilot, chapter_uid="4", exclude=ch2)
            assert ch4.document.chapter.uid == "4"
            saved = scenario.store.load("reader", "1")
            assert saved is not None and saved.chapter_uid == "4"
        else:
            # 加载第 3 章期间按 Esc 离书：立即取消第 3 章请求，返回书架、保留旧章位置且磁盘零渲染残留。
            app.simulate_key("escape")
            await asyncio.wait_for(ch3_cancelled.wait(), 3)
            await wait_for_library(app, pilot, wait_workers=False, timeout=5.0)
            await pilot.pause()
            await wait_for_workers(app, 5.0)
            assert isinstance(app.screen, LibraryScreen)
            assert scenario.store.load("reader", "1") == before_position
            _assert_disk_has_only_raw_cache(tmp_path)


async def test_custom_font_scale_persists_across_chapter_switch_and_hits_prerendered_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """调整字号后后台预渲染按当前字号生成下一章缓存；切入下一章应保留字号并零 paginate 命中预渲染缓存。"""
    _, sent_jobs = track_fake_workers(monkeypatch)
    scenario = SessionCacheScenario(tmp_path)
    async with open_reading_session(tmp_path, monkeypatch, scenario) as (app, pilot, timers):
        ch2 = await wait_for_settled_page(app, pilot, chapter_uid="2")
        assert ch2.font_scale == pytest.approx(1.0)

        # 放大字号与字间距并等待当前章重排停稳及下一章后台预渲染完成。
        await pilot.press("+")
        await pilot.press("shift+right")
        await wait_until(
            pilot,
            lambda: (
                isinstance(app.screen, GraphicsScreen)
                and app.screen.font_scale > 1.0
                and app.screen.letter_spacing_scale > 1.0
                and not app.screen.rendering
                and app.screen.session.has_pdf
                and bool(timers.pending)
            ),
            timeout=15.0,
            description="放大字号与字间距并完成当前章重排",
        )
        enlarged_scale = ch2.font_scale
        enlarged_font_size = ch2.font_size
        enlarged_line_height = ch2.line_height
        enlarged_letter_spacing = ch2.letter_spacing_scale

        # 触发下一章预取，并等待以放大后字号与字间距执行的后台预渲染落入工作区。
        assert await timers.flush(pilot) >= 1
        await wait_until(
            pilot,
            lambda: any(
                job["action"] == "paginate"
                and job.get("write_pdf") is True
                and float(job.get("font_size", 0.0)) == pytest.approx(enlarged_font_size)
                and float(job.get("letter_spacing_scale", 0.0))
                == pytest.approx(enlarged_letter_spacing)
                for job in sent_jobs
            ),
            timeout=15.0,
            description="放大字号与字间距后的下一章后台预渲染完成",
        )
        await wait_for_workers(app, 15)

        # 切入第 3 章验证字号与字间距继承且零 paginate 命中预渲染缓存（受控定时器保持第 4 章预取未触发）。
        paginate_before = sum(1 for job in sent_jobs if job["action"] == "paginate")
        await pilot.press("]")
        ch3 = await wait_for_settled_page(app, pilot, chapter_uid="3", exclude=ch2)
        assert ch3.font_scale == pytest.approx(enlarged_scale)
        assert ch3.line_height == pytest.approx(enlarged_line_height)
        assert ch3.letter_spacing_scale == pytest.approx(enlarged_letter_spacing)
        assert ch3.session.cache_hit is True
        assert sum(1 for job in sent_jobs if job["action"] == "paginate") == paginate_before

        await pilot.press("escape")
        await wait_for_library(app, pilot, timeout=5.0)
    _assert_disk_has_only_raw_cache(tmp_path)
