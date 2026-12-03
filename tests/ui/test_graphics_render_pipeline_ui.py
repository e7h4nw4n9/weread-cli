"""验证图形阅读页的长驻子进程、目标页直出、首帧免防抖与并发资源加载行为。"""

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from textual.app import App

from weread_tui.account.credentials import Credentials
from weread_tui.core.models import Book, Chapter, ChapterDocument
from weread_tui.reading.reading_resume import ResumePoint
from weread_tui.reading.source_positions import prepare_document
from weread_tui.rendering.graphics_render import RenderWorkerProcess
from weread_tui.terminal.terminal import TerminalCapabilities
from weread_tui.ui.graphics_screen import GraphicsScreen
from weread_tui.weread.chapter_protocol import ContentError
from weread_tui.weread.provider import WereadProvider
from weread_tui.weread.resources import ImageResources
from weread_tui.weread.web_reader import WebSessionExpired


def _multi_page_document() -> ChapterDocument:
    """构造稳定分为 4 页的测试章节文档。"""
    source = (
        "<html><body>"
        "<p>第零页开头正文</p>"
        '<p style="break-before:page">第一页中段正文</p>'
        '<p style="break-before:page">第二页目标锚点正文</p>'
        '<p style="break-before:page">第三页末尾正文</p>'
        "</body></html>"
    )
    return ChapterDocument(Book("reader", "1", "测试书"), Chapter("2", "多页章"), source, "epub")


def _empty_stylesheet_provider(tmp_path: Path) -> WereadProvider:
    """创建原书无额外 CSS 的测试数据提供者，仅保留真实协议路径。"""

    def respond(request: httpx.Request) -> httpx.Response:
        """返回最小网页阅读页状态与空样式。"""
        if request.method == "GET":
            state = {
                "reader": {
                    "psvts": "state",
                    "bookInfo": {"bookId": "1"},
                    "currentChapter": {"chapterUid": 2},
                }
            }
            return httpx.Response(
                200, text=f"<script>window.__INITIAL_STATE__={json.dumps(state)};</script>"
            )
        return httpx.Response(200, json={})

    return WereadProvider(
        Credentials(vid="reader", skey="session"),
        httpx.MockTransport(respond),
        tmp_path / "resources",
    )


def _track_worker_jobs(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[list[asyncio.subprocess.Process], list[dict[str, Any]]]:
    """在真实子进程管道边界记录启动次数及逐行发送的渲染任务。"""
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
                """解析逐行 JSON 请求供测试观测行为边界。"""
                for raw in data.splitlines():
                    if raw.strip():
                        sent_jobs.append(json.loads(raw))
                original_write(data)

            monkeypatch.setattr(stdin, "write", record_write)
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", tracked_spawn)
    return spawned, sent_jobs


async def test_mid_chapter_anchor_renders_target_page_directly_without_wasting_first_page(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """中后段续读打开图形页时，首帧直出目标页不浪费首页出图，同进程完成归档与后续翻页。"""
    spawned, sent_jobs = _track_worker_jobs(monkeypatch)
    document = _multi_page_document()
    prepared = prepare_document(document.source, document.format)
    anchor = prepared.anchor_from_source(document.source.index("目标锚点"))
    resume = ResumePoint(anchor, 100.0, "local", "")
    provider = _empty_stylesheet_provider(tmp_path)

    first_frame_snapshot: dict[str, Any] = {}
    app = App[None]()
    async with app.run_test(size=(80, 30)) as pilot:

        def on_ready() -> None:
            """在首帧完成上屏瞬间采样已生成的位图与已发出的子进程动作。"""
            first_frame_snapshot["actions"] = [job["action"] for job in sent_jobs]
            first_frame_snapshot["page"] = screen.current_page
            first_frame_snapshot["has_page_0"] = (screen.session.directory / "page-0.png").exists()
            first_frame_snapshot["has_target_page"] = (
                screen.session.directory / "page-2.png"
            ).is_file()

        screen = GraphicsScreen(
            provider,
            document,
            TerminalCapabilities(8, 16, True),
            resume=resume,
            reading_ready=on_ready,
        )
        await app.push_screen(screen)
        await pilot.pause()
        await asyncio.wait_for(app.workers.wait_for_complete(), timeout=15)

        assert first_frame_snapshot["page"] == 2
        assert first_frame_snapshot["has_target_page"] is True
        assert first_frame_snapshot["has_page_0"] is False
        # 首帧直出目标页，未在首帧前因缺页额外发起 rasterize 请求。
        assert first_frame_snapshot["actions"] == ["paginate"]
        # 首帧上屏后后台已归档完整 chapter.pdf，且全程仅启动 1 个长驻渲染子进程。
        assert screen.session.has_pdf
        assert len(spawned) == 1

        # 翻页回看首页也继续复用同一个长驻进程。
        await pilot.press("h", "h")
        await asyncio.wait_for(app.workers.wait_for_complete(), timeout=15)
        assert screen.current_page == 0
        assert len(spawned) == 1

        await pilot.press("escape")
        await pilot.pause()
    assert len(spawned) == 1
    assert spawned[0].returncode == 0


async def test_landing_end_renders_last_page_directly_and_turns_back_with_same_worker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """以章末落点打开图形页时首帧直出末页不生成无关首页，向前回翻复用同一长驻进程。"""
    spawned, sent_jobs = _track_worker_jobs(monkeypatch)
    document = _multi_page_document()
    provider = _empty_stylesheet_provider(tmp_path)

    first_frame_snapshot: dict[str, Any] = {}
    app = App[None]()
    async with app.run_test(size=(80, 30)) as pilot:

        def on_ready() -> None:
            """采样章末落点首帧上屏瞬间的状态。"""
            first_frame_snapshot["actions"] = [job["action"] for job in sent_jobs]
            first_frame_snapshot["page"] = screen.current_page
            first_frame_snapshot["has_page_0"] = (screen.session.directory / "page-0.png").exists()
            first_frame_snapshot["has_last_page"] = (
                screen.session.directory / "page-3.png"
            ).is_file()

        screen = GraphicsScreen(
            provider,
            document,
            TerminalCapabilities(8, 16, True),
            from_start=True,
            landing="end",
            reading_ready=on_ready,
        )
        await app.push_screen(screen)
        await pilot.pause()
        await asyncio.wait_for(app.workers.wait_for_complete(), timeout=15)

        assert first_frame_snapshot["page"] == 3
        assert first_frame_snapshot["has_last_page"] is True
        assert first_frame_snapshot["has_page_0"] is False
        assert first_frame_snapshot["actions"] == ["paginate"]
        assert screen.session.has_pdf

        await pilot.press("h", "h")
        await asyncio.wait_for(app.workers.wait_for_complete(), timeout=15)
        assert screen.current_page == 1
        assert len(spawned) == 1

        await pilot.press("escape")
        await pilot.pause()
    assert spawned[0].returncode == 0


async def test_shared_worker_passed_to_graphics_screen_survives_unmount(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """外部传入共享长驻子进程句柄时，关闭单章图形页不得销毁该共享进程，供跨章复用。"""
    spawned, _ = _track_worker_jobs(monkeypatch)
    document = _multi_page_document()
    provider = _empty_stylesheet_provider(tmp_path)
    shared_worker = RenderWorkerProcess()

    app = App[None]()
    try:
        async with app.run_test(size=(80, 30)) as pilot:
            screen = GraphicsScreen(
                provider,
                document,
                TerminalCapabilities(8, 16, True),
                worker=shared_worker,
            )
            await app.push_screen(screen)
            await pilot.pause()
            await asyncio.wait_for(app.workers.wait_for_complete(), timeout=15)
            assert len(spawned) == 1
            assert shared_worker.pid == spawned[0].pid

            await pilot.press("escape")
            await pilot.pause()
            # 共享进程归外部管理，离页后保持存活。
            assert shared_worker.pid == spawned[0].pid
            assert spawned[0].returncode is None
    finally:
        await shared_worker.close()
    assert spawned[0].returncode == 0


async def test_first_render_skips_debounce_while_reflow_preserves_debounce(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """首次进入章节零防抖立即启动排版；已有显示内容后的连续重排保留 120ms 防抖合并输入。"""
    spawned, sent_jobs = _track_worker_jobs(monkeypatch)
    real_sleep = asyncio.sleep
    debounce_sleeps: list[float] = []

    async def tracked_sleep(delay: float, result: Any = None) -> Any:
        """记录所有防抖时长调用并委托真实异步休眠。"""
        if delay >= 0.1:
            debounce_sleeps.append(delay)
        return await real_sleep(delay, result)

    monkeypatch.setattr(asyncio, "sleep", tracked_sleep)
    document = _multi_page_document()
    provider = _empty_stylesheet_provider(tmp_path)

    app = App[None]()
    async with app.run_test(size=(80, 30)) as pilot:
        screen = GraphicsScreen(provider, document, TerminalCapabilities(8, 16, True))
        await app.push_screen(screen)
        await pilot.pause()
        await asyncio.wait_for(app.workers.wait_for_complete(), timeout=15)

        assert screen.has_displayed_content is True
        # 首次进入章节不得经历 120ms 防抖等待。
        assert not debounce_sleeps

        paginate_before = sum(1 for job in sent_jobs if job["action"] == "paginate")
        for key in ("plus", "plus", "minus", "plus"):
            app.simulate_key(key)
        await pilot.pause()
        await asyncio.wait_for(app.workers.wait_for_complete(), timeout=15)

        # 已有显示内容后的重排保留 120ms 防抖，并将连续输入合并为一次最终排版。
        assert any(abs(delay - 0.12) < 1e-6 for delay in debounce_sleeps)
        assert screen.rendered_settings == (1.2, 1.6, 1.0)
        paginate_after = sum(1 for job in sent_jobs if job["action"] == "paginate")
        assert paginate_after - paginate_before == 1
        assert len(spawned) == 1

        await pilot.press("escape")
        await pilot.pause()
    assert spawned[0].returncode == 0


async def test_images_and_stylesheet_are_fetched_concurrently(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """排版前并发获取正文插图与原书样式，双方应同时启动而非串行等待。"""
    images_started = asyncio.Event()
    stylesheet_started = asyncio.Event()
    provider = _empty_stylesheet_provider(tmp_path)

    async def concurrent_images(document: ChapterDocument) -> ImageResources:
        """进入后等待样式请求同时启动，若串行则会超时失败。"""
        images_started.set()
        await asyncio.wait_for(stylesheet_started.wait(), timeout=1.5)
        return ImageResources()

    async def concurrent_stylesheet(
        document: ChapterDocument, *, prefer_cache: bool = False
    ) -> str:
        """进入后等待插图请求同时启动，若串行则会超时失败。"""
        stylesheet_started.set()
        await asyncio.wait_for(images_started.wait(), timeout=1.5)
        return "p { text-indent: 2em; }"

    monkeypatch.setattr(provider, "get_images", concurrent_images)
    monkeypatch.setattr(provider, "get_stylesheet", concurrent_stylesheet)

    document = _multi_page_document()
    app = App[None]()
    async with app.run_test(size=(80, 30)) as pilot:
        screen = GraphicsScreen(provider, document, TerminalCapabilities(8, 16, True))
        await app.push_screen(screen)
        await pilot.pause()
        await asyncio.wait_for(app.workers.wait_for_complete(), timeout=15)

        assert images_started.is_set() and stylesheet_started.is_set()
        assert screen.stylesheet == "p { text-indent: 2em; }"
        assert screen.picture.image is not None
        await pilot.press("escape")


@pytest.mark.parametrize(
    "scenario", ["stylesheet_failed", "images_missing", "both_degraded", "session_expired"]
)
async def test_concurrent_asset_fetch_preserves_single_side_degradation_semantics(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
) -> None:
    """并发准备插图与样式时，单边失败、双边降级与会话过期语义应保持与原契约一致。"""
    images_started = asyncio.Event()
    stylesheet_started = asyncio.Event()
    provider = _empty_stylesheet_provider(tmp_path)
    expired: list[bool] = []

    async def fake_images(document: ChapterDocument) -> ImageResources:
        """根据 scenario 返回正常资源或缺图结果。"""
        images_started.set()
        await asyncio.wait_for(stylesheet_started.wait(), timeout=1.5)
        if scenario in ("images_missing", "both_degraded"):
            return ImageResources(missing=["missing.png"], warning="1 张图片不可用")
        return ImageResources()

    async def fake_stylesheet(document: ChapterDocument, *, prefer_cache: bool = False) -> str:
        """根据 scenario 返回正常样式、ContentError 降级或 WebSessionExpired。"""
        stylesheet_started.set()
        await asyncio.wait_for(images_started.wait(), timeout=1.5)
        if scenario in ("stylesheet_failed", "both_degraded"):
            raise ContentError("样式暂不可用")
        if scenario == "session_expired":
            raise WebSessionExpired("网页会话已失效")
        return "p { text-indent: 1em; }"

    monkeypatch.setattr(provider, "get_images", fake_images)
    monkeypatch.setattr(provider, "get_stylesheet", fake_stylesheet)

    document = _multi_page_document()
    app = App[None]()
    async with app.run_test(size=(80, 30)) as pilot:
        screen = GraphicsScreen(
            provider,
            document,
            TerminalCapabilities(8, 16, True),
            session_expired=lambda: expired.append(True),
        )
        await app.push_screen(screen)
        await pilot.pause()
        await asyncio.wait_for(app.workers.wait_for_complete(), timeout=15)

        assert images_started.is_set() and stylesheet_started.is_set()
        if scenario == "session_expired":
            assert expired == [True]
            assert screen.picture.image is None
        else:
            assert not expired
            assert screen.picture.image is not None
            assert screen.resources is not None
            if scenario in ("stylesheet_failed", "both_degraded"):
                assert screen.stylesheet == "" and screen.stylesheet_failed is True
            else:
                assert (
                    screen.stylesheet == "p { text-indent: 1em; }"
                    and screen.stylesheet_failed is False
                )
            if scenario in ("images_missing", "both_degraded"):
                assert screen.resources.missing == ["missing.png"]
            else:
                assert not screen.resources.missing
        await pilot.press("escape")
