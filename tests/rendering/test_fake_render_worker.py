"""验证确定性内存渲染适配器 FakeRenderWorker 的完整契约与故障拦截能力。"""

import asyncio
from pathlib import Path
from typing import Any

import pytest
from PIL import Image
from support.fake_render_worker import FakeRenderWorker

from weread_cli.core.positions import PositionError
from weread_cli.reading.source_positions import prepare_document
from weread_cli.rendering.graphics_render import RenderError, RenderSession
from weread_cli.rendering.render_spec import PageRenderSpec
from weread_cli.rendering.session_render_cache import SessionRenderWorkspace


async def test_fake_worker_supports_paginate_export_rasterize_and_exact_png_dimensions(
    tmp_path: Path,
) -> None:
    """FakeRenderWorker 支持三动作、延迟写 PDF、按需栅格化与精确像素尺寸 PNG。"""
    worker = FakeRenderWorker()
    assert worker.pid is None
    await worker.warm_up()
    first_pid = worker.pid
    assert isinstance(first_pid, int) and first_pid > 0

    source = (
        "<p>第一页内容，测试精确像素与锚点定位。</p>"
        '<div style="break-before: page;"></div>'
        "<p>第二页内容，测试强制分页与延迟归档。</p>"
        '<div style="page-break-before: always;"></div>'
        "<p>第三页内容，测试归档后脱离内存令牌栅格化。</p>"
    )
    prepared = prepare_document(source)
    session = RenderSession(tmp_path, worker=worker)
    try:
        count = await session.paginate(
            prepared,
            spec=PageRenderSpec(width=480, height=640, font_size=14.4, line_height=1.6),
            stylesheet="",
            images={},
            write_pdf=False,
        )
        assert count == 3
        assert not session.has_pdf
        assert session.doc_token is not None
        assert session.page_map is not None
        assert session.page_map.locate(prepared.anchor_from_source(source.index("第一页"))) == 0
        assert session.page_map.locate(prepared.anchor_from_source(source.index("第二页"))) == 1
        assert session.page_map.locate(prepared.anchor_from_source(source.index("第三页"))) == 2
        assert session.page_map.characters[0].width == pytest.approx(14.4, abs=0.01)

        page0 = await session.page(0)
        with Image.open(page0) as image:
            assert image.size == (480, 640)

        # 未归档 chapter.pdf 时仍可通过内存 doc_token 栅格化第 1 页。
        page1 = await session.page(1)
        with Image.open(page1) as image:
            assert image.size == (480, 640)
        assert not session.has_pdf

        pdf_path = await session.export_pdf()
        assert pdf_path.is_file() and pdf_path.read_bytes().startswith(b"%PDF-1.4")

        # 关闭重建 worker 后，已落盘 chapter.pdf 仍可离线栅格化第 2 页。
        await worker.close()
        assert worker.pid is None
        session.doc_token = None
        page2 = await session.page(2)
        with Image.open(page2) as image:
            assert image.size == (480, 640)
        assert [job["action"] for job in worker.jobs] == [
            "paginate",
            "rasterize",
            "export_pdf",
            "rasterize",
        ]
    finally:
        await session.close()
        await worker.close()


async def test_fake_worker_pagination_responds_to_viewport_font_line_height_and_letter_spacing(
    tmp_path: Path,
) -> None:
    """视口、字号、行距与阅读字间距倍率变化会确定性改变分页、PageSpan 与字素坐标。"""
    worker = FakeRenderWorker()
    paragraph = "中英混排 English 排版测试与组合 e\u0301。" * 60
    source = f"<p>{paragraph}</p>"
    prepared = prepare_document(source)
    combining_anchor = prepared.anchor_from_source(source.index("e\u0301"))

    async def paginate_with(**kwargs: Any) -> tuple[int, float, float]:
        """以 kwargs 排版并返回 (总页数, 第 2 个字素 x 坐标, 末行位置)。"""
        session = RenderSession(tmp_path, worker=worker)
        try:
            count = await session.paginate(
                prepared,
                spec=PageRenderSpec(
                    width=kwargs.get("width", 360),
                    height=kwargs.get("height", 420),
                    font_size=kwargs.get("font_size", 16.0),
                    line_height=kwargs.get("line_height", 1.5),
                    letter_spacing_scale=kwargs.get("letter_spacing_scale", 1.0),
                ),
                stylesheet="",
                images={},
            )
            assert session.page_map is not None
            assert session.page_map.character_for(combining_anchor) is not None
            second_x = session.page_map.characters[1].x
            return count, second_x, session.page_map.characters[-1].top
        finally:
            await session.close()

    base_count, base_x, _ = await paginate_with()
    large_font_count, _, _ = await paginate_with(font_size=26.0)
    tall_line_count, _, _ = await paginate_with(line_height=2.2)
    narrow_count, _, _ = await paginate_with(width=240, height=300)
    zero_spacing_count, zero_x, _ = await paginate_with(letter_spacing_scale=0.0)
    wide_spacing_count, wide_x, _ = await paginate_with(letter_spacing_scale=2.5)

    assert large_font_count > base_count
    assert tall_line_count > base_count
    assert narrow_count > base_count
    assert zero_x < base_x < wide_x
    assert wide_spacing_count >= zero_spacing_count
    await worker.close()


async def test_fake_worker_handles_annotations_footnotes_hidden_nodes_and_missing_images(
    tmp_path: Path,
) -> None:
    """FakeRenderWorker 正确识别脚注标记、章内与跨章注释、隐藏节点与缺图占位。"""
    worker = FakeRenderWorker()
    present_image = tmp_path / "ok.png"
    Image.new("RGB", (16, 16), "red").save(present_image, format="PNG")
    source = (
        "<h1>样式表隐藏标题</h1>"
        '<p style="display: none;">隐藏定位段落</p>'
        "<p>正文前"
        '<img alt="行内脚注弹窗" class="qqreader-footnote" src="../Images/note.png"/>'
        '<a href="#note-1"><sup>[1]</sup></a>'
        '<a href="#hidden-note"><sup>[2]</sup></a>'
        '<a href="../Text/ch01.xhtml#same-id"><sup>[3]</sup></a>'
        '<a href="../Text/other.xhtml#cross"><sup>[4]</sup></a>'
        '<a href="https://example.invalid"><sup>[5]</sup></a>'
        '<img alt="   " class="qqreader-footnote" src="../Images/empty.png"/>'
        '<a href="#note-1"><img alt="嵌套去重" class="qqreader-footnote" src="../Images/n2.png"/></a>'
        "</p>"
        '<p><img src="../Images/ok.png"/><img src="../Images/missing.png"/></p>'
        '<div style="page-break-before: always;"></div>'
        '<p id="note-1">1. 章尾注释。</p>'
        '<p><a id="same-id"></a>2. 同章相对路径目标。</p>'
        '<aside id="hidden-note" style="display: none;">隐藏 EPUB3 注释正文</aside>'
    )
    prepared = prepare_document(source)
    css_hidden_anchor = prepared.anchor_from_source(source.index("样式表隐藏标题"))
    hidden_anchor = prepared.anchor_from_source(source.index("隐藏定位段落"))
    visible_anchor = prepared.anchor_from_source(source.index("正文前"))

    session = RenderSession(tmp_path, worker=worker)
    try:
        count = await session.paginate(
            prepared,
            spec=PageRenderSpec(width=400, height=400),
            stylesheet="h1 { display: none; }",
            images={"../Images/ok.png": present_image},
        )
        assert count >= 2
        assert session.page_map is not None
        assert session.page_map.locate(visible_anchor) == 0
        with pytest.raises(PositionError):
            session.page_map.locate(css_hidden_anchor)
        with pytest.raises(PositionError):
            session.page_map.locate(hidden_anchor)

        readable = session.page_map.readable_images(0, 0, 400)
        assert len(readable) == 1
        assert readable[0].image_kind == "image"
        placeholders = [span for span in session.page_map.spans if span.image_kind == "placeholder"]
        assert len(placeholders) == 1

        annotations = session.page_map.annotations
        assert [item.kind for item in annotations] == ["popup", "jump", "popup", "jump", "popup"]
        assert [item.text for item in annotations if item.kind == "popup"] == [
            "行内脚注弹窗",
            "隐藏 EPUB3 注释正文",
            "嵌套去重",
        ]
        jumps = [item for item in annotations if item.kind == "jump"]
        assert all(item.page == 0 and item.target_page == 1 for item in jumps)
        assert jumps[0].target_top is not None and jumps[1].target_top is not None
        assert jumps[0].target_top < jumps[1].target_top
        assert 0 in session.page_map.cross_chapter_pages
    finally:
        await session.close()
        await worker.close()


async def test_fake_worker_supports_fault_injection_and_cancel_directory(tmp_path: Path) -> None:
    """FakeRenderWorker 支持自定义故障拦截、异步阻塞与按目录取消在途请求。"""
    started = asyncio.Event()
    release = asyncio.Event()
    fail_once = True

    async def hook(job: dict[str, Any]) -> dict[str, Any] | None:
        """首次 paginate 注入故障，后续导出阻塞等待取消。"""
        nonlocal fail_once
        if job["action"] == "paginate" and fail_once:
            fail_once = False
            raise RenderError("模拟排版故障")
        if job["action"] == "export_pdf":
            started.set()
            await release.wait()
        return None

    worker = FakeRenderWorker(on_request=hook)
    workspace = SessionRenderWorkspace(tmp_path / "render", worker=worker)
    prepared = prepare_document("<p>可恢复正文。</p>")
    session = RenderSession(tmp_path / "render", workspace=workspace)
    try:
        spec = PageRenderSpec(width=320, height=400)
        with pytest.raises(RenderError, match="模拟排版故障"):
            await session.paginate(prepared, spec=spec, stylesheet="", images={})

        count = await session.paginate(prepared, spec=spec, stylesheet="", images={})
        assert count == 1

        export_task = asyncio.create_task(session.export_pdf())
        await asyncio.wait_for(started.wait(), timeout=2)
        await session.close()
        with pytest.raises(asyncio.CancelledError):
            await export_task
        assert not session.directory.exists()

        # 直接关闭执行器也必须中止在途阻塞任务并释放锁，与生产子进程强杀行为一致。
        direct_started = asyncio.Event()

        async def block_forever(job: dict[str, Any]) -> None:
            """阻塞请求以验证 close() 会主动取消在途任务。"""
            direct_started.set()
            await asyncio.Future[None]()

        direct_worker = FakeRenderWorker(on_request=block_forever)
        inflight = asyncio.create_task(
            direct_worker.request({"action": "export_pdf", "directory": str(tmp_path)})
        )
        await asyncio.wait_for(direct_started.wait(), timeout=2)
        await direct_worker.close()
        with pytest.raises(asyncio.CancelledError):
            await inflight
        assert direct_worker.pid is None
    finally:
        release.set()
        await workspace.close()
