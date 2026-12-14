"""通过 RenderWorker 内存适配器验证会话渲染缓存策略，并保留 1 条真实子进程集成冒烟。"""

import asyncio
from pathlib import Path
from typing import Any

import pytest
from PIL import Image
from support.fake_render_worker import FakeRenderWorker

from weread_cli.reading.source_positions import prepare_document
from weread_cli.rendering.graphics_render import RenderError, RenderSession
from weread_cli.rendering.session_render_cache import (
    SessionRenderWorkspace,
    build_render_fingerprint,
)


@pytest.mark.macos_native
async def test_workspace_cleans_orphan_dirs_warms_worker_and_destroys_all_artifacts_on_close(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真实子进程集成冒烟：清理孤立残留目录、预热并复用单原生子进程完成分页归档，关闭后零残留。"""
    render_root = tmp_path / "render"
    render_root.mkdir()

    # 模拟历史异常退出遗留的孤立会话与分页目录（含 PDF 与 PNG）。
    stale_session = render_root / "session-999999-stale"
    stale_session.mkdir()
    (stale_session / "chapter.pdf").write_bytes(b"%PDF-1.4")
    (stale_session / "page-0.png").write_bytes(b"png")

    stale_pages = render_root / "pages-legacy"
    stale_pages.mkdir()
    (stale_pages / "chapter.pdf").write_bytes(b"%PDF-1.4")

    spawn = asyncio.create_subprocess_exec
    spawned: list[asyncio.subprocess.Process] = []

    async def tracked_spawn(*command: str, **options: Any) -> asyncio.subprocess.Process:
        """记录真实渲染子进程创建。"""
        process = await spawn(*command, **options)
        spawned.append(process)
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", tracked_spawn)

    active_other = SessionRenderWorkspace(render_root)
    assert not stale_session.exists()
    assert not stale_pages.exists()
    assert active_other.directory.is_dir()

    workspace = SessionRenderWorkspace(render_root)
    prepared = prepare_document("<html><body><p>原生会话缓存冒烟正文。</p></body></html>")
    session = RenderSession(render_root, workspace=workspace)
    try:
        # 新建工作区不得误删同进程中仍活跃的另一个工作区。
        assert active_other.directory.is_dir()
        assert workspace.directory.is_dir()

        await workspace.warm_up()
        assert len(spawned) == 1
        assert workspace.worker.pid == spawned[0].pid
        assert spawned[0].returncode is None

        assert (
            await session.paginate(
                prepared,
                stylesheet="",
                images={},
                width=320,
                height=400,
                book_id="b1",
                chapter_uid="c1",
            )
            == 1
        )
        assert (await session.export_pdf()).is_file()
        assert (await session.page(0)).is_file()
        assert len(spawned) == 1
    finally:
        await session.close()
        await workspace.close()
        await active_other.close()

    assert workspace.closed is True
    assert workspace.worker.pid is None
    assert spawned[0].returncode == 0
    assert not workspace.directory.exists()
    assert not active_other.directory.exists()
    assert list(render_root.rglob("*.pdf")) == []
    assert list(render_root.rglob("*.png")) == []


async def test_render_session_reuses_workspace_entry_pdf_pngs_and_pagemap_without_repaginating(
    tmp_path: Path,
) -> None:
    """命中会话渲染缓存时跳过 paginate，直接复用 PageMap、chapter.pdf 与已有 PNG，并支持按需栅格化未生成页。"""
    worker = FakeRenderWorker()
    source = (
        "<html><body>"
        "<p>首页正文</p>"
        '<p style="break-before:page">次页正文</p>'
        '<p style="break-before:page">末页正文</p>'
        "</body></html>"
    )
    prepared = prepare_document(source)
    workspace = SessionRenderWorkspace(tmp_path / "render", worker=worker)
    first = RenderSession(tmp_path / "render", workspace=workspace)
    second = RenderSession(tmp_path / "render", workspace=workspace)
    try:
        assert (
            await first.paginate(
                prepared,
                stylesheet="",
                images={},
                width=320,
                height=400,
                font_size=20,
                line_height=1.6,
                foreground="#000000",
                book_id="b1",
                chapter_uid="c2",
            )
            == 3
        )
        await first.export_pdf()
        first_page_map = first.page_map
        assert first_page_map is not None
        assert (await first.page(0)).is_file()
        assert (await first.page(1)).is_file()
        first_dir = first.directory
        await first.close()
        # 单章会话目录关闭后立即清理，不影响工作区内的会话缓存条目。
        assert not first_dir.exists()

        jobs_before_hit = len(worker.jobs)
        assert (
            await second.paginate(
                prepared,
                stylesheet="",
                images={},
                width=320,
                height=400,
                font_size=20,
                line_height=1.6,
                foreground="#000000",
                book_id="b1",
                chapter_uid="c2",
            )
            == 3
        )
        assert second.has_pdf
        assert second.page_map == first_page_map
        # 复用已生成的第 0、1 页位图时不应产生任何执行器任务。
        page0 = await second.page(0)
        page1 = await second.page(1)
        assert page0.is_file() and page1.is_file()
        assert len(worker.jobs) == jobs_before_hit

        # 未生成过的第 2 页直接由复用 chapter.pdf 栅格化，无需重新 paginate。
        page2 = await second.page(2)
        assert page2.is_file()
        assert [job["action"] for job in worker.jobs[jobs_before_hit:]] == ["rasterize"]
    finally:
        await first.close()
        await second.close()
        await workspace.close()
    assert list((tmp_path / "render").rglob("*.pdf")) == []
    assert list((tmp_path / "render").rglob("*.png")) == []


async def test_workspace_fingerprint_distinguishes_all_layout_inputs_and_invalidates_chapter(
    tmp_path: Path,
) -> None:
    """正文版本、样式、插图、像素视口、字号、行距、前景色或章节变化均不误命中；invalidate_chapter 主动失效。"""
    worker = FakeRenderWorker()
    img_path = tmp_path / "pic.png"
    Image.new("RGB", (8, 8), "red").save(img_path, format="PNG")
    prepared_a = prepare_document('<html><body><p>甲章正文</p><img src="pic.png"/></body></html>')
    prepared_b = prepare_document(
        '<html><body><p>甲章新版正文</p><img src="pic.png"/></body></html>'
    )
    workspace = SessionRenderWorkspace(tmp_path / "render", max_entries=16, worker=worker)

    async def render_once(
        *,
        prepared: Any = prepared_a,
        stylesheet: str = "p { text-indent: 1em; }",
        images: dict[str, Path] | None = None,
        width: int = 320,
        height: int = 400,
        font_size: float = 20.0,
        line_height: float = 1.6,
        letter_spacing_scale: float = 1.0,
        foreground: str = "#000000",
        chapter_uid: str = "c2",
    ) -> int:
        """执行一次 paginate + export_pdf 并返回本次新增的 paginate 次数。"""
        before = sum(1 for job in worker.jobs if job["action"] == "paginate")
        session = RenderSession(tmp_path / "render", workspace=workspace)
        try:
            await session.paginate(
                prepared,
                stylesheet=stylesheet,
                images={"pic.png": img_path} if images is None else images,
                width=width,
                height=height,
                font_size=font_size,
                line_height=line_height,
                letter_spacing_scale=letter_spacing_scale,
                foreground=foreground,
                book_id="b1",
                chapter_uid=chapter_uid,
            )
            await session.export_pdf()
        finally:
            await session.close()
        return sum(1 for job in worker.jobs if job["action"] == "paginate") - before

    try:
        assert await render_once() == 1
        assert await render_once() == 0
        # 每个指纹维度变化都必须触发重新排版。
        assert await render_once(prepared=prepared_b) == 1
        assert await render_once(stylesheet="p { text-indent: 2em; }") == 1
        assert await render_once(images={}) == 1
        assert await render_once(width=360) == 1
        assert await render_once(height=440) == 1
        assert await render_once(font_size=22.0) == 1
        assert await render_once(line_height=1.8) == 1
        assert await render_once(letter_spacing_scale=1.4) == 1
        assert await render_once(letter_spacing_scale=1.4) == 0
        assert await render_once(foreground="#ffffff") == 1
        assert await render_once(chapter_uid="c3") == 1

        # 替换图片文件内容后同样必须区分插图摘要。
        Image.new("RGB", (8, 8), "blue").save(img_path, format="PNG")
        assert await render_once() == 1
        assert await render_once(chapter_uid="c3", images={}) == 1
        assert await render_once(chapter_uid="c3", images={}) == 0

        # invalidate_chapter 清除该章全部排版条目但不影响其他章。
        removed = workspace.invalidate_chapter("b1", "c2")
        assert removed >= 2
        assert await render_once(chapter_uid="c3", images={}) == 0
        assert await render_once(chapter_uid="c2") == 1
    finally:
        await workspace.close()


async def test_workspace_lru_evicts_least_recently_used_entry_beyond_capacity_six(
    tmp_path: Path,
) -> None:
    """默认上限 6 条目：访问旧条目刷新活跃度，写入第 7 条时淘汰最久未用条目并删除其临时目录。"""
    worker = FakeRenderWorker()
    workspace = SessionRenderWorkspace(tmp_path / "render", worker=worker)
    assert workspace.max_entries == 6
    docs = [prepare_document(f"<html><body><p>第 {i} 章正文</p></body></html>") for i in range(7)]

    async def render_chapter(index: int) -> int:
        """排版并归档第 index 章，返回本次新增的 paginate 次数。"""
        before = sum(1 for job in worker.jobs if job["action"] == "paginate")
        session = RenderSession(tmp_path / "render", workspace=workspace)
        try:
            await session.paginate(
                docs[index],
                stylesheet="",
                images={},
                width=320,
                height=400,
                book_id="b1",
                chapter_uid=f"c{index}",
            )
            await session.export_pdf()
        finally:
            await session.close()
        return sum(1 for job in worker.jobs if job["action"] == "paginate") - before

    try:
        for index in range(6):
            assert await render_chapter(index) == 1
        assert workspace.entry_count == 6

        # 再次访问 c0 使其变为最近使用，此时 c1 成为最久未用条目。
        assert await render_chapter(0) == 0

        # 写入第 7 章 c6 后应保持 6 条上限，c1 被淘汰且磁盘条目目录同步减少。
        assert await render_chapter(6) == 1
        assert workspace.entry_count == 6
        assert len(list((workspace.directory / "entries").iterdir())) == 6

        assert await render_chapter(0) == 0
        assert await render_chapter(1) == 1
    finally:
        await workspace.close()


async def test_workspace_prerender_caches_pdf_first_two_pages_and_pagemap_for_zero_ipc_hit(
    tmp_path: Path,
) -> None:
    """后台预渲染写入完整 chapter.pdf、首 2 页 PNG 与 PageMap；随后打开该章零执行器任务命中。"""
    worker = FakeRenderWorker()
    three_pages = prepare_document(
        "<html><body>"
        "<p>预渲染首页</p>"
        '<p style="break-before:page">预渲染次页</p>'
        '<p style="break-before:page">预渲染末页</p>'
        "</body></html>"
    )
    single_page = prepare_document("<html><body><p>单页预渲染</p></body></html>")
    workspace = SessionRenderWorkspace(tmp_path / "render", worker=worker)
    session = RenderSession(tmp_path / "render", workspace=workspace)
    single_session = RenderSession(tmp_path / "render", workspace=workspace)
    try:
        assert (
            await workspace.prerender_chapter(
                three_pages,
                book_id="b1",
                chapter_uid="c3",
                stylesheet="",
                images={},
                width=320,
                height=400,
                font_size=20,
                line_height=1.6,
                foreground="#000000",
            )
            is True
        )
        assert (
            await workspace.prerender_chapter(
                single_page,
                book_id="b1",
                chapter_uid="c4",
                stylesheet="",
                images={},
                width=320,
                height=400,
                font_size=20,
                line_height=1.6,
                foreground="#000000",
            )
            is True
        )

        jobs_after_prerender = len(worker.jobs)
        assert (
            await session.paginate(
                three_pages,
                stylesheet="",
                images={},
                width=320,
                height=400,
                font_size=20,
                line_height=1.6,
                foreground="#000000",
                book_id="b1",
                chapter_uid="c3",
            )
            == 3
        )
        assert session.cache_hit is True
        assert session.has_pdf is True
        assert session.page_map is not None
        assert (await session.page(0)).is_file()
        assert (await session.page(1)).is_file()
        assert len(worker.jobs) == jobs_after_prerender

        assert (
            await single_session.paginate(
                single_page,
                stylesheet="",
                images={},
                width=320,
                height=400,
                font_size=20,
                line_height=1.6,
                foreground="#000000",
                book_id="b1",
                chapter_uid="c4",
            )
            == 1
        )
        assert single_session.cache_hit is True
        assert (await single_session.page(0)).is_file()
        assert len(worker.jobs) == jobs_after_prerender

        # 第 3 页未预栅格化，应直接复用预渲染的 chapter.pdf 仅发 1 次 rasterize。
        assert (await session.page(2)).is_file()
        assert [job["action"] for job in worker.jobs[jobs_after_prerender:]] == ["rasterize"]
    finally:
        await session.close()
        await single_session.close()
        await workspace.close()


async def test_foreground_render_preempts_in_flight_background_prerender_and_handles_failure_silently(
    tmp_path: Path,
) -> None:
    """前台排版必须立即抢占取消进行中的后台预渲染；预渲染失败应静默返回 False 且不破坏后续前台渲染。"""
    slow_started = asyncio.Event()
    slow_cancelled = asyncio.Event()
    mode = "slow"

    async def scripted_request(job: dict[str, Any]) -> None:
        """按 mode 模拟挂起的后台预渲染、异常失败与正常内存排版。"""
        if mode == "slow":
            slow_started.set()
            try:
                await asyncio.Future[None]()
            except asyncio.CancelledError:
                slow_cancelled.set()
                raise
        if mode == "fail":
            raise RenderError("模拟后台预渲染故障")

    worker = FakeRenderWorker(on_request=scripted_request)
    workspace = SessionRenderWorkspace(tmp_path / "render", worker=worker)
    bg_doc = prepare_document("<html><body><p>后台预渲染下一章</p></body></html>")
    fg_doc = prepare_document("<html><body><p>前台立即排版当前章</p></body></html>")
    session = RenderSession(tmp_path / "render", workspace=workspace)
    try:
        bg_task = asyncio.create_task(
            workspace.prerender_chapter(
                bg_doc,
                book_id="b1",
                chapter_uid="c3",
                stylesheet="",
                images={},
                width=320,
                height=400,
            )
        )
        await asyncio.wait_for(slow_started.wait(), timeout=5)

        # 前台立即发起排版：抢占取消后台预渲染并恢复正常执行前台任务。
        mode = "normal"
        assert (
            await session.paginate(
                fg_doc,
                stylesheet="",
                images={},
                width=320,
                height=400,
                book_id="b1",
                chapter_uid="c2",
            )
            == 1
        )
        with pytest.raises(asyncio.CancelledError):
            await bg_task
        assert slow_cancelled.is_set()
        bg_fp = build_render_fingerprint(
            revision=bg_doc.revision,
            stylesheet="",
            images={},
            width=320,
            height=400,
            font_size=20,
            line_height=1.6,
            foreground="#000000",
            book_id="b1",
            chapter_uid="c3",
        )
        assert not workspace.has_entry(bg_fp)

        # 后台预渲染遇执行器异常时静默返回 False，不影响工作区后续前台渲染。
        await workspace.worker.close()
        mode = "fail"
        ok = await workspace.prerender_chapter(
            bg_doc,
            book_id="b1",
            chapter_uid="c3",
            stylesheet="",
            images={},
            width=320,
            height=400,
        )
        assert ok is False
        assert not workspace.has_entry(bg_fp)

        mode = "normal"
        assert (
            await session.paginate(
                bg_doc,
                stylesheet="",
                images={},
                width=320,
                height=400,
                book_id="b1",
                chapter_uid="c3",
            )
            == 1
        )
    finally:
        await session.close()
        await workspace.close()


async def test_closing_render_session_while_shared_worker_is_writing_reaps_inflight_task_before_cleanup(
    tmp_path: Path,
) -> None:
    """共享执行器正在向单章会话目录写文件时关闭该 RenderSession，应先取消在途任务再删目录，不抛 OSError。"""
    writing_started = asyncio.Event()
    mode = "writer"

    async def scripted_request(job: dict[str, Any]) -> None:
        """首次任务在目标目录写入临时文件后挂起等待取消，后续恢复正常排版。"""
        if mode == "writer":
            target = Path(str(job["directory"]))
            (target / "page-0.tmp").write_bytes(b"x")
            writing_started.set()
            await asyncio.Future[None]()

    worker = FakeRenderWorker(on_request=scripted_request)
    workspace = SessionRenderWorkspace(tmp_path / "render", worker=worker)
    session = RenderSession(tmp_path / "render", workspace=workspace)
    next_session = RenderSession(tmp_path / "render", workspace=workspace)
    try:
        inflight = asyncio.create_task(
            session.paginate("<p>正文</p>", stylesheet="", images={}, width=320, height=400)
        )
        await asyncio.wait_for(writing_started.wait(), timeout=5)

        session_dir = session.directory
        await session.close()
        assert not session_dir.exists()
        with pytest.raises(asyncio.CancelledError):
            await inflight

        # 共享工作区在单章会话异常收口后仍可透明恢复继续服务后续章节。
        mode = "normal"
        assert (
            await next_session.paginate(
                "<p>后续章</p>", stylesheet="", images={}, width=320, height=400
            )
            == 1
        )
    finally:
        await next_session.close()
        await workspace.close()


async def test_render_session_recovers_missing_pdf_when_worker_restarts_before_export(
    tmp_path: Path,
) -> None:
    """chapter.pdf 尚未归档时若执行器重启导致内存文档丢失，翻页与 export_pdf 应透明重建 PDF 并写入工作区缓存。"""
    worker = FakeRenderWorker()
    source = (
        "<html><body>"
        "<p>恢复测试第零页</p>"
        '<p style="break-before:page">恢复测试第一页</p>'
        '<p style="break-before:page">恢复测试第二页</p>'
        "</body></html>"
    )
    prepared = prepare_document(source)
    workspace = SessionRenderWorkspace(tmp_path / "render", worker=worker)
    session = RenderSession(tmp_path / "render", workspace=workspace)
    reuse_session = RenderSession(tmp_path / "render", workspace=workspace)
    try:
        assert (
            await session.paginate(
                prepared,
                stylesheet="",
                images={},
                width=320,
                height=400,
                font_size=20,
                line_height=1.6,
                foreground="#000000",
                book_id="b1",
                chapter_uid="c2",
            )
            == 3
        )
        assert not session.has_pdf
        assert (await session.page(0)).is_file()

        # 模拟后台 export_pdf 尚未完成时执行器被关闭/重启，内存已排版文档丢失。
        await workspace.worker.close()

        # 访问未生成过的第 2 页与随后执行 export_pdf 均不得抛 RenderError，且应自动补齐 chapter.pdf。
        page2 = await session.page(2)
        assert page2.is_file()
        assert session.has_pdf is True
        await session.export_pdf()
        assert session.has_pdf is True
        await session.close()

        # 重建并同步进工作区后，新会话打开同一章应直接命中会话缓存且零 paginate。
        paginate_before = sum(1 for job in worker.jobs if job["action"] == "paginate")
        assert (
            await reuse_session.paginate(
                prepared,
                stylesheet="",
                images={},
                width=320,
                height=400,
                font_size=20,
                line_height=1.6,
                foreground="#000000",
                book_id="b1",
                chapter_uid="c2",
            )
            == 3
        )
        assert reuse_session.cache_hit is True
        assert sum(1 for job in worker.jobs if job["action"] == "paginate") == paginate_before
    finally:
        await session.close()
        await reuse_session.close()
        await workspace.close()


async def test_prerender_chapter_distinguishes_letter_spacing_scale(
    tmp_path: Path,
) -> None:
    """后台预渲染按阅读字间距倍率索引，前台同倍率命中零重排、不同倍率不误命中。"""
    worker = FakeRenderWorker()
    prepared = prepare_document("<html><body><p>预渲染字间距测试正文。</p></body></html>")
    workspace = SessionRenderWorkspace(tmp_path / "render", worker=worker)
    matched = RenderSession(tmp_path / "render", workspace=workspace)
    mismatched = RenderSession(tmp_path / "render", workspace=workspace)
    try:
        ok = await workspace.prerender_chapter(
            prepared,
            book_id="b1",
            chapter_uid="c5",
            stylesheet="",
            images={},
            width=320,
            height=400,
            font_size=20.0,
            line_height=1.6,
            letter_spacing_scale=1.4,
            foreground="#000000",
        )
        assert ok is True
        paginate_before = sum(1 for job in worker.jobs if job["action"] == "paginate")
        await matched.paginate(
            prepared,
            stylesheet="",
            images={},
            width=320,
            height=400,
            font_size=20.0,
            line_height=1.6,
            letter_spacing_scale=1.4,
            foreground="#000000",
            book_id="b1",
            chapter_uid="c5",
        )
        assert matched.cache_hit is True
        assert sum(1 for job in worker.jobs if job["action"] == "paginate") == paginate_before

        await mismatched.paginate(
            prepared,
            stylesheet="",
            images={},
            width=320,
            height=400,
            font_size=20.0,
            line_height=1.6,
            letter_spacing_scale=1.0,
            foreground="#000000",
            book_id="b1",
            chapter_uid="c5",
        )
        assert mismatched.cache_hit is False
        assert sum(1 for job in worker.jobs if job["action"] == "paginate") == paginate_before + 1
    finally:
        await matched.close()
        await mismatched.close()
        await workspace.close()


async def test_static_layout_config_affects_fingerprint_jobs_and_net_viewport(
    tmp_path: Path,
) -> None:
    """页边距与正文字体进入渲染指纹与 paginate 载荷，并在净内容区不足 96px 时拒绝渲染。"""
    worker = FakeRenderWorker()
    prepared = prepare_document("<html><body><p>静态排版参数测试正文。</p></body></html>")
    workspace = SessionRenderWorkspace(tmp_path / "render", worker=worker)
    first = RenderSession(tmp_path / "render", workspace=workspace)
    second = RenderSession(tmp_path / "render", workspace=workspace)
    third = RenderSession(tmp_path / "render", workspace=workspace)
    try:
        fp_base = build_render_fingerprint(
            revision=prepared.revision,
            stylesheet="",
            images={},
            width=400,
            height=400,
            font_size=20.0,
            line_height=1.6,
            foreground="#000000",
            margin_y=24,
            margin_x=32,
            font_family="'Songti SC', serif",
        )
        fp_margin = build_render_fingerprint(
            revision=prepared.revision,
            stylesheet="",
            images={},
            width=400,
            height=400,
            font_size=20.0,
            line_height=1.6,
            foreground="#000000",
            margin_y=40,
            margin_x=32,
            font_family="'Songti SC', serif",
        )
        fp_font = build_render_fingerprint(
            revision=prepared.revision,
            stylesheet="",
            images={},
            width=400,
            height=400,
            font_size=20.0,
            line_height=1.6,
            foreground="#000000",
            margin_y=24,
            margin_x=32,
            font_family="'PingFang SC', sans-serif",
        )
        assert len({fp_base, fp_margin, fp_font}) == 3

        ok = await workspace.prerender_chapter(
            prepared,
            book_id="b1",
            chapter_uid="c6",
            stylesheet="",
            images={},
            width=400,
            height=400,
            margin_y=40,
            margin_x=48,
            font_family="'PingFang SC', sans-serif",
        )
        assert ok is True
        paginate_job = next(job for job in worker.jobs if job["action"] == "paginate")
        assert paginate_job["margin_y"] == 40
        assert paginate_job["margin_x"] == 48
        assert paginate_job["font_family"] == "'PingFang SC', sans-serif"

        await first.paginate(
            prepared,
            stylesheet="",
            images={},
            width=400,
            height=400,
            margin_y=40,
            margin_x=48,
            font_family="'PingFang SC', sans-serif",
            book_id="b1",
            chapter_uid="c6",
        )
        assert first.cache_hit is True

        await second.paginate(
            prepared,
            stylesheet="",
            images={},
            width=400,
            height=400,
            margin_y=24,
            margin_x=48,
            font_family="'PingFang SC', sans-serif",
            book_id="b1",
            chapter_uid="c6",
        )
        assert second.cache_hit is False

        # 窗口 240px 扣除左右边距 2*80=160px 后净宽仅 80px (<96px)，预渲染跳过且前台报错。
        skipped = await workspace.prerender_chapter(
            prepared,
            book_id="b1",
            chapter_uid="c7",
            stylesheet="",
            images={},
            width=240,
            height=400,
            margin_x=80,
        )
        assert skipped is False
        with pytest.raises(RenderError):
            await third.paginate(
                prepared,
                stylesheet="",
                images={},
                width=240,
                height=400,
                margin_x=80,
                book_id="b1",
                chapter_uid="c7",
            )
    finally:
        await first.close()
        await second.close()
        await third.close()
        await workspace.close()


async def test_workspace_fingerprint_and_jobs_propagate_and_isolate_background(
    tmp_path: Path,
) -> None:
    """build_render_fingerprint 区分 background；不同背景不误命中旧缓存，paginate 与 prerender 均透传 background。"""
    fp_dark = build_render_fingerprint(
        revision="rev1",
        stylesheet="",
        images={},
        width=320,
        height=400,
        font_size=20,
        line_height=1.6,
        foreground="#c0caf5",
        background="#24283b",
    )
    fp_light = build_render_fingerprint(
        revision="rev1",
        stylesheet="",
        images={},
        width=320,
        height=400,
        font_size=20,
        line_height=1.6,
        foreground="#c0caf5",
        background="#ffffff",
    )
    assert fp_dark != fp_light
    assert fp_dark.background == "#24283b"

    worker = FakeRenderWorker()
    workspace = SessionRenderWorkspace(tmp_path / "render", worker=worker)
    prepared = prepare_document("<html><body><p>背景隔离正文</p></body></html>")
    first = RenderSession(tmp_path / "render", workspace=workspace)
    second = RenderSession(tmp_path / "render", workspace=workspace)
    third = RenderSession(tmp_path / "render", workspace=workspace)
    try:
        # 后台预渲染带深色背景，job 载荷携带 background，后续同背景前台渲染应命中缓存。
        ok = await workspace.prerender_chapter(
            prepared,
            book_id="b1",
            chapter_uid="c8",
            stylesheet="",
            images={},
            width=320,
            height=400,
            foreground="#c0caf5",
            background="#24283b",
        )
        assert ok is True
        prerender_job = next(job for job in worker.jobs if job["action"] == "paginate")
        assert prerender_job.get("background") == "#24283b"

        await first.paginate(
            prepared,
            stylesheet="",
            images={},
            width=320,
            height=400,
            foreground="#c0caf5",
            background="#24283b",
            book_id="b1",
            chapter_uid="c8",
        )
        assert first.cache_hit is True

        # 仅切换 background 为浅色：不得误命中深色缓存，且新 paginate 载荷写入新 background。
        await second.paginate(
            prepared,
            stylesheet="",
            images={},
            width=320,
            height=400,
            foreground="#c0caf5",
            background="#ffffff",
            book_id="b1",
            chapter_uid="c8",
        )
        assert second.cache_hit is False
        await second.export_pdf()
        paginate_jobs = [job for job in worker.jobs if job["action"] == "paginate"]
        assert len(paginate_jobs) == 2
        assert paginate_jobs[-1].get("background") == "#ffffff"

        # 再次使用相同浅色背景应命中新条目。
        await third.paginate(
            prepared,
            stylesheet="",
            images={},
            width=320,
            height=400,
            foreground="#c0caf5",
            background="#ffffff",
            book_id="b1",
            chapter_uid="c8",
        )
        assert third.cache_hit is True
    finally:
        await first.close()
        await second.close()
        await third.close()
        await workspace.close()
