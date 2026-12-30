"""Seam 1 跨平台测试：验证不可变动态排版、单页渲染规格、缓存指纹与原始页图路径契约。"""

import ast
import inspect
from dataclasses import FrozenInstanceError, replace
from pathlib import Path

import pytest
from PIL import Image
from support.fake_render_worker import FakeRenderWorker

from weread_cli.core.config import (
    DEFAULT_FONT_FAMILY,
    DEFAULT_FONT_SCALE,
    DEFAULT_LETTER_SPACING_SCALE,
    DEFAULT_LINE_HEIGHT,
    DEFAULT_MARGIN_X,
    DEFAULT_MARGIN_Y,
    ReaderConfig,
)
from weread_cli.reading.source_positions import prepare_document
from weread_cli.rendering import graphics_render, session_render_cache
from weread_cli.rendering.graphics_render import RenderSession, RenderWorker
from weread_cli.rendering.render_spec import (
    DynamicLayout,
    PageRenderSpec,
    build_page_map,
    build_paginate_job,
    iter_raw_page_images,
    page_image_path,
    raw_page_image_index,
)
from weread_cli.rendering.session_render_cache import SessionRenderWorkspace
from weread_cli.rendering.terminal_image import prepare_sixel


def test_dynamic_layout_defaults_immutability_and_pixel_conversion() -> None:
    """DynamicLayout 不可变、支持从 ReaderConfig 构造，并封装 1.8 倍单元格像素字号换算。"""
    default = DynamicLayout()
    assert default == DynamicLayout(
        font_scale=DEFAULT_FONT_SCALE,
        line_height=DEFAULT_LINE_HEIGHT,
        letter_spacing_scale=DEFAULT_LETTER_SPACING_SCALE,
    )
    assert default.font_size_px(10) == pytest.approx(18.0)

    configured = DynamicLayout.from_reader_config(
        ReaderConfig(font_scale=1.2, line_height=1.8, letter_spacing_scale=0.6)
    )
    assert configured == DynamicLayout(1.2, 1.8, 0.6)
    assert configured.font_size_px(8) == pytest.approx(1.8 * 8 * 1.2)

    with pytest.raises(FrozenInstanceError):
        configured.font_scale = 2.0  # type: ignore[misc]


def test_dynamic_layout_step_adjustments_bounds_and_default_matching() -> None:
    """步进调节保留一位小数、拒绝非法下界且保留运行期无上限能力；matches 支持浮点容差比较。"""
    layout = DynamicLayout(1.0, 1.6, 0.2)
    assert layout.adjust_font_scale(0.1) == DynamicLayout(1.1, 1.6, 0.2)
    assert layout.adjust_font_scale(2.0) == DynamicLayout(3.0, 1.6, 0.2)
    assert layout.adjust_line_height(0.2) == DynamicLayout(1.0, 1.8, 0.2)
    assert layout.adjust_line_height(3.0) == DynamicLayout(1.0, 4.6, 0.2)
    assert layout.adjust_letter_spacing(-0.2) == DynamicLayout(1.0, 1.6, 0.0)
    assert layout.adjust_letter_spacing(2.8) == DynamicLayout(1.0, 1.6, 3.0)

    with pytest.raises(ValueError, match="字号倍率必须大于零"):
        DynamicLayout(0.1, 1.6, 1.0).adjust_font_scale(-0.1)
    with pytest.raises(ValueError, match="行距必须大于零"):
        DynamicLayout(1.0, 0.2, 1.0).adjust_line_height(-0.2)
    with pytest.raises(ValueError, match="字间距倍率不能小于零"):
        DynamicLayout(1.0, 1.6, 0.0).adjust_letter_spacing(-0.2)
    with pytest.raises(ValueError, match="字号倍率必须大于零"):
        DynamicLayout(0.0, 1.6, 1.0)
    with pytest.raises(ValueError, match="行距必须大于零"):
        DynamicLayout(1.0, -0.5, 1.0)
    with pytest.raises(ValueError, match="字间距倍率不能小于零"):
        DynamicLayout(1.0, 1.6, -0.1)

    config = ReaderConfig(font_scale=1.2, line_height=1.8, letter_spacing_scale=0.6)
    assert DynamicLayout(1.2000001, 1.8, 0.6).matches(config)
    assert not DynamicLayout(1.3, 1.8, 0.6).matches(config)
    assert DEFAULT_MARGIN_X == 32 and DEFAULT_MARGIN_Y == 24 and DEFAULT_FONT_FAMILY


def test_page_render_spec_viewport_validation_and_fingerprint_isolation(tmp_path: Path) -> None:
    """PageRenderSpec 不可变，集中校验最小净视口并隔离字体、背景、边距与资源变化。"""
    base = PageRenderSpec(width=400, height=500, foreground="#c0caf5", background="#24283b")
    assert base.has_sufficient_viewport()
    assert not PageRenderSpec(width=240, height=400, margin_x=80).has_sufficient_viewport()
    assert not PageRenderSpec(width=159, height=400).has_sufficient_viewport()

    with pytest.raises(FrozenInstanceError):
        base.width = 600  # type: ignore[misc]

    img = tmp_path / "pic.png"
    Image.new("RGB", (4, 4), "red").save(img, format="PNG")
    fp_base = base.fingerprint(
        revision="rev1",
        stylesheet="p { color: red; }",
        images={"pic.png": img},
        book_id="b1",
        chapter_uid="c1",
    )
    variants = [
        replace(base, width=420),
        replace(base, height=520),
        replace(base, font_size=22.0),
        replace(base, line_height=1.8),
        replace(base, letter_spacing_scale=1.4),
        replace(base, foreground="#ffffff"),
        replace(base, background="#ffffff"),
        replace(base, background=None),
        replace(base, margin_y=36),
        replace(base, margin_x=48),
        replace(base, font_family="'PingFang SC', sans-serif"),
    ]
    fingerprints = {fp_base} | {
        spec.fingerprint(
            revision="rev1",
            stylesheet="p { color: red; }",
            images={"pic.png": img},
            book_id="b1",
            chapter_uid="c1",
        )
        for spec in variants
    }
    assert len(fingerprints) == 1 + len(variants)


def test_page_render_spec_paginate_job_omits_dead_cell_height_and_preserves_contract(
    tmp_path: Path,
) -> None:
    """分页任务载荷不再包含死参数 cell_height，按需携带 columns、background 与 target_anchor。"""
    prepared = prepare_document("<p>测试正文内容</p>")
    anchor = prepared.anchor_from_source(3)
    img = tmp_path / "a.png"
    spec = PageRenderSpec(
        width=480,
        height=640,
        font_size=18.0,
        line_height=1.8,
        letter_spacing_scale=1.2,
        foreground="#c0caf5",
        background="#24283b",
        margin_y=30,
        margin_x=40,
        font_family="'PingFang SC', sans-serif",
    )
    job = build_paginate_job(
        prepared,
        spec=spec,
        stylesheet="p {}",
        images={"a.png": img},
        target_anchor=anchor,
        landing="end",
        initial_pages=[0, 1],
        columns=2,
        write_pdf=True,
    )
    assert "cell_height" not in job
    assert job["action"] == "paginate"
    assert job["width"] == 480 and job["height"] == 640
    assert job["font_size"] == 18.0 and job["line_height"] == 1.8
    assert job["letter_spacing_scale"] == 1.2
    assert job["foreground"] == "#c0caf5" and job["background"] == "#24283b"
    assert job["margin_y"] == 30 and job["margin_x"] == 40
    assert job["font_family"] == "'PingFang SC', sans-serif"
    assert job["columns"] == 2
    assert job["write_pdf"] is True
    assert job["initial_pages"] == [0, 1]
    assert job["target_anchor"] == {"run_id": anchor.run_id, "text_offset": anchor.text_offset}
    assert "runs" in job

    minimal_job = PageRenderSpec(width=320, height=400).paginate_job(
        "<p>纯文本</p>",
        stylesheet="",
        images={},
    )
    assert "cell_height" not in minimal_job
    assert "background" not in minimal_job
    assert "columns" not in minimal_job
    assert "runs" not in minimal_job

    page_map = build_page_map(
        prepared.revision,
        {
            "spans": [],
            "annotations": [],
            "cross_chapter_pages": [1],
        },
    )
    assert page_map.revision == prepared.revision
    assert page_map.cross_chapter_pages == (1,)


def test_raw_page_image_path_contract_excludes_sixel_and_non_page_files(tmp_path: Path) -> None:
    """原始页图路径匹配严格只识别 page-<整数>.png，彻底忽略 Sixel 衍生图与无关文件。"""
    p0 = page_image_path(tmp_path, 0)
    p12 = page_image_path(tmp_path, 12)
    p0.write_bytes(b"raw0")
    p12.write_bytes(b"raw12")
    (tmp_path / "page-0-sixel-320x400-24283b.png").write_bytes(b"legacy-sixel")
    (tmp_path / "sixel-page-0-320x400-24283b.png").write_bytes(b"new-sixel")
    (tmp_path / "page-notes.png").write_bytes(b"other")
    (tmp_path / "chapter.pdf").write_bytes(b"%PDF")

    assert p0.name == "page-0.png"
    assert raw_page_image_index(p0) == 0
    assert raw_page_image_index(p12) == 12
    assert raw_page_image_index(tmp_path / "page-0-sixel-320x400-24283b.png") is None
    assert raw_page_image_index(tmp_path / "sixel-page-0-320x400-24283b.png") is None
    assert raw_page_image_index(tmp_path / "page-notes.png") is None

    found = sorted(iter_raw_page_images(tmp_path))
    assert found == [(0, p0), (12, p12)]


def test_session_cache_and_render_session_have_unidirectional_dependencies() -> None:
    """会话渲染缓存绝不反向导入 graphics_render，且两者均无函数内循环延迟导入；RenderWorker 保持五成员协议。"""
    cache_source = Path(inspect.getsourcefile(session_render_cache) or "").read_text("utf-8")
    session_source = Path(inspect.getsourcefile(graphics_render) or "").read_text("utf-8")
    cache_tree = ast.parse(cache_source)
    session_tree = ast.parse(session_source)

    cache_imports: list[str] = []
    for node in ast.walk(cache_tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            cache_imports.append(node.module)
        elif isinstance(node, ast.Import):
            cache_imports.extend(alias.name for alias in node.names)
    assert not any("graphics_render" in name for name in cache_imports)

    for tree in (cache_tree, session_tree):
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                local_imports = [
                    child
                    for child in ast.walk(node)
                    if isinstance(child, (ast.Import, ast.ImportFrom))
                ]
                assert local_imports == []

    # 活跃渲染目录登记表归属会话缓存模块，而非错位留在 graphics_render。
    assert session_render_cache.is_active_render_dir.__module__ == session_render_cache.__name__

    protocol_members = {
        name
        for name, value in RenderWorker.__dict__.items()
        if not name.startswith("_") and (callable(value) or isinstance(value, property))
    }
    assert protocol_members == {"pid", "warm_up", "request", "cancel_directory", "close"}


async def test_render_session_spec_cache_sharing_page_path_background_and_sixel_isolation(
    tmp_path: Path,
) -> None:
    """验证单/双页共享缓存、page_path 查询、延迟 rasterize 透传可选 background 与 Sixel 衍生图隔离。"""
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
    single_spec = PageRenderSpec(
        width=360,
        height=440,
        font_size=18.0,
        line_height=1.6,
        foreground="#c0caf5",
        background="#24283b",
    )
    first = RenderSession(tmp_path / "render", workspace=workspace)
    second = RenderSession(tmp_path / "render", workspace=workspace)
    no_bg = RenderSession(tmp_path / "render", workspace=workspace)
    try:
        assert (
            await first.paginate(
                prepared,
                spec=single_spec,
                stylesheet="",
                images={},
                columns=1,
                book_id="b1",
                chapter_uid="c1",
            )
            == 3
        )
        assert first.page_path(0) == first.directory / "page-0.png"
        page0 = await first.page(0)
        assert page0 == first.page_path(0)

        # 延迟栅格化第 1 页时必须携带 spec.background。
        page1 = await first.page(1)
        assert page1 == first.page_path(1)
        rasterize_jobs = [job for job in worker.jobs if job["action"] == "rasterize"]
        assert len(rasterize_jobs) == 1
        assert rasterize_jobs[0]["index"] == 1
        assert rasterize_jobs[0].get("background") == "#24283b"

        # 构造 Sixel 衍生图与无关 page-*.png，归档缓存时绝不吞入衍生图，keep_pages 精准清理且不崩溃。
        sixel0 = prepare_sixel(page0, (120, 160), "#24283b")
        sixel1 = prepare_sixel(page1, (120, 160), "#24283b")
        unrelated = first.directory / "page-extra.png"
        unrelated.write_bytes(b"unrelated")

        await first.export_pdf()
        entry = workspace.get(
            single_spec.fingerprint(
                revision=prepared.revision,
                stylesheet="",
                images={},
                book_id="b1",
                chapter_uid="c1",
            )
        )
        assert entry is not None
        archived_names = {path.name for path in entry.directory.iterdir()}
        assert "chapter.pdf" in archived_names
        assert "page-0.png" in archived_names
        assert "page-1.png" in archived_names
        assert sixel0.name not in archived_names
        assert sixel1.name not in archived_names
        assert unrelated.name not in archived_names

        first.keep_pages({0})
        assert page0.is_file() and sixel0.is_file()
        assert not page1.exists() and not sixel1.exists()
        assert unrelated.is_file()

        # 双页对开复用同一单页规格：必须直接命中会话缓存（零 paginate），且延迟栅格化第 2 页仍带 background。
        paginate_before = sum(1 for job in worker.jobs if job["action"] == "paginate")
        assert (
            await second.paginate(
                prepared,
                spec=single_spec,
                stylesheet="",
                images={},
                columns=2,
                book_id="b1",
                chapter_uid="c1",
            )
            == 3
        )
        assert second.cache_hit is True
        assert sum(1 for job in worker.jobs if job["action"] == "paginate") == paginate_before

        page2 = await second.page(2)
        assert page2 == second.page_path(2)
        last_rasterize = [job for job in worker.jobs if job["action"] == "rasterize"][-1]
        assert last_rasterize["index"] == 2
        assert last_rasterize.get("background") == "#24283b"

        # 未指定 background 时，延迟 rasterize 载荷省略 background 以保持向后兼容。
        plain_spec = PageRenderSpec(width=360, height=440)
        assert (
            await no_bg.paginate(
                prepared,
                spec=plain_spec,
                stylesheet="",
                images={},
                book_id="b1",
                chapter_uid="c2",
            )
            == 3
        )
        await no_bg.page(2)
        plain_rasterize = [job for job in worker.jobs if job["action"] == "rasterize"][-1]
        assert "background" not in plain_rasterize
    finally:
        await first.close()
        await second.close()
        await no_bg.close()
        await workspace.close()
