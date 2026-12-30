"""以最终 PDF 的实际文本验证私有布局接口契约及锚点重排。"""

from pathlib import Path

import pypdfium2 as pdfium  # type: ignore[import-untyped]
import pytest

from weread_cli.reading.source_positions import prepare_document
from weread_cli.reading.text_selection import (
    TextSelectionSession,
    build_selection_snapshot,
    extract_text,
)
from weread_cli.rendering.graphics_render import RenderSession, RenderWorkerProcess
from weread_cli.rendering.render_spec import PageRenderSpec

pytestmark = [pytest.mark.macos_native, pytest.mark.asyncio(loop_scope="module")]


@pytest.mark.parametrize(("font_size", "line_height"), [(16, 1.2), (20, 1.6), (28, 2.0)])
async def test_long_paragraph_anchor_matches_actual_pdf_page(
    tmp_path: Path,
    native_render_worker: RenderWorkerProcess,
    font_size: int,
    line_height: float,
) -> None:
    """tmp_path 隔离会话；3 组代表性字号/行距变化后锚点仍位于包含它的真实 PDF 页。"""
    before = "重复句中文 English 与组合 e\u0301、emoji 😀👩‍💻。" * 35
    after = "这是同段后面的重复句，重复句。" * 35
    source = f"<p>{before}锚{after}</p><p>下一段<em>强调 &amp; 实体 &#x1f600;</em></p>"
    prepared = prepare_document(source)
    anchor = prepared.anchor_from_source(source.index("锚"))
    session = RenderSession(tmp_path, worker=native_render_worker)
    try:
        count = await session.paginate(
            prepared,
            spec=PageRenderSpec(
                width=320, height=400, font_size=font_size, line_height=line_height
            ),
            stylesheet="",
            images={},
        )
        assert count >= 3
        assert session.page_map is not None
        mapped_page = session.page_map.locate(anchor)
        actual_pages = []
        with pdfium.PdfDocument(await session.export_pdf()) as document:
            for index in range(len(document)):
                page = document[index]
                text = page.get_textpage()
                try:
                    if "锚" in text.get_text_range():
                        actual_pages.append(index)
                finally:
                    text.close()
                    page.close()
        assert actual_pages == [mapped_page]
        assert prepared.source_offset(anchor) == source.index("锚")
    finally:
        await session.close()


@pytest.mark.parametrize("letter_spacing_scale", [0.0, 1.0, 2.0])
async def test_long_paragraph_anchor_matches_pdf_page_across_letter_spacing(
    tmp_path: Path,
    native_render_worker: RenderWorkerProcess,
    letter_spacing_scale: float,
) -> None:
    """阅读字间距倍率变化后，中英混排长段中的阅读锚点仍精准落在包含它的真实 PDF 页。"""
    before = "重复句中文——English，测试与组合 e\u0301。" * 30
    after = "同段后续正文，Python 3 与排版。" * 30
    source = f"<p>{before}锚{after}</p>"
    prepared = prepare_document(source)
    anchor = prepared.anchor_from_source(source.index("锚"))
    session = RenderSession(tmp_path, worker=native_render_worker)
    try:
        count = await session.paginate(
            prepared,
            spec=PageRenderSpec(
                width=320,
                height=400,
                font_size=20,
                line_height=1.6,
                letter_spacing_scale=letter_spacing_scale,
            ),
            stylesheet="",
            images={},
        )
        assert count >= 2
        assert session.page_map is not None
        mapped_page = session.page_map.locate(anchor)
        actual_pages = []
        with pdfium.PdfDocument(await session.export_pdf()) as document:
            for index in range(len(document)):
                page = document[index]
                text = page.get_textpage()
                try:
                    if "锚" in text.get_text_range():
                        actual_pages.append(index)
                finally:
                    text.close()
                    page.close()
        assert actual_pages == [mapped_page]
        assert prepared.source_offset(anchor) == source.index("锚")
    finally:
        await session.close()


async def test_preserved_txt_spaces_remain_addressable(
    tmp_path: Path,
    native_render_worker: RenderWorkerProcess,
) -> None:
    """tmp_path 隔离排版；pre-wrap 的行首空格不被误当作已折叠空白。"""
    prepared = prepare_document("  A\n  B", "txt")
    anchor = prepared.anchor_from_source(0)
    assert anchor.text_offset == 0
    assert prepared.source_offset(anchor) == 0
    session = RenderSession(tmp_path, worker=native_render_worker)
    try:
        await session.paginate(
            prepared, spec=PageRenderSpec(width=320, height=400), stylesheet="", images={}
        )
        assert session.page_map is not None
        assert session.page_map.locate(anchor) == 0
    finally:
        await session.close()


@pytest.mark.parametrize("alternative", ["A", "缺失图片替代文字" * 20])
async def test_missing_image_alternative_preserves_object_anchor(
    tmp_path: Path,
    native_render_worker: RenderWorkerProcess,
    alternative: str,
) -> None:
    """alternative 换行也只映射图片对象，后续正文保持可定位。"""
    prepared = prepare_document(f'<img src="missing.png" alt="{alternative}"><p>正文</p>')
    session = RenderSession(tmp_path, worker=native_render_worker)
    try:
        await session.paginate(
            prepared, spec=PageRenderSpec(width=320, height=400), stylesheet="", images={}
        )
        assert session.page_map is not None
        images = [span for span in session.page_map.spans if span.run_id.startswith("i")]
        assert images and all(span.start == 0 and span.end == 1 for span in images)
        assert all(not span.cells and span.nonblank_characters == 0 for span in images)
        assert any(span.nonblank_characters for span in session.page_map.spans)
    finally:
        await session.close()


@pytest.mark.parametrize("style", ["visibility:hidden", "opacity:0", "display:none"])
@pytest.mark.parametrize("loaded", [False, True])
async def test_hidden_image_does_not_match_alt_as_body(
    tmp_path: Path,
    native_render_worker: RenderWorkerProcess,
    style: str,
    loaded: bool,
) -> None:
    """style/loaded 覆盖隐藏成功图片、缺图及长 alt，后续正文保持源位置。"""
    from PIL import Image

    images = {}
    if loaded:
        path = tmp_path / "cached.png"
        Image.new("RGB", (80, 80), "red").save(path)
        images["missing.png"] = path
    source = f'<div style="{style}"><img src="missing.png" alt="{"长替代文字" * 200}"></div><p>后续正文</p>'
    prepared = prepare_document(source)
    anchor = prepared.anchor_from_source(source.index("后续正文"))
    session = RenderSession(tmp_path, worker=native_render_worker)
    try:
        await session.paginate(
            prepared, spec=PageRenderSpec(width=320, height=400), stylesheet="", images=images
        )
        assert session.page_map is not None
        assert session.page_map.locate(anchor) == 0
        assert not any(span.run_id.startswith("i") for span in session.page_map.spans)
        assert prepared.source_offset(anchor) == source.index("后续正文")
    finally:
        await session.close()


async def test_missing_image_has_short_placeholder_and_stable_following_anchor(
    tmp_path: Path,
    native_render_worker: RenderWorkerProcess,
) -> None:
    """tmp_path 隔离真实分页；长 alt 不撑页，重排后正文源坐标保持不变。"""
    source = f'<img src="missing.png" alt="{"很长的替代文字" * 2000}"><p>后续正文</p>'
    prepared = prepare_document(source)
    anchor = prepared.anchor_from_source(source.index("后续正文"))
    session = RenderSession(tmp_path, worker=native_render_worker)
    try:
        for width in (320, 400):
            assert (
                await session.paginate(
                    prepared,
                    spec=PageRenderSpec(width=width, height=400),
                    stylesheet="",
                    images={},
                )
                == 1
            )
            assert session.page_map is not None
            placeholders = [
                span for span in session.page_map.spans if span.image_kind == "placeholder"
            ]
            assert placeholders
            assert all(not span.cells and span.nonblank_characters == 0 for span in placeholders)
            assert not session.page_map.readable_images(0, 0, 400)
            assert session.page_map.locate(anchor) == 0
            assert prepared.source_offset(anchor) == source.index("后续正文")
        with pdfium.PdfDocument(await session.export_pdf()) as document:
            page = document[0]
            text = page.get_textpage()
            try:
                assert "图片未加载" in text.get_text_range()
                assert "很长的替代文字" not in text.get_text_range()
            finally:
                text.close()
                page.close()
    finally:
        await session.close()


async def test_loaded_image_is_readable_only_in_its_actual_viewport(
    tmp_path: Path,
    native_render_worker: RenderWorkerProcess,
) -> None:
    """tmp_path 提供真实缓存图片，成功 ReplacedBox 不产生文字光标或占位身份。"""
    from PIL import Image

    path = tmp_path / "image.png"
    Image.new("RGB", (80, 80), "red").save(path)
    prepared = prepare_document('<img src="image.png" alt="替代文字"><img src="missing.png">')
    session = RenderSession(tmp_path, worker=native_render_worker)
    try:
        await session.paginate(
            prepared,
            spec=PageRenderSpec(width=320, height=400),
            stylesheet="",
            images={"image.png": path},
        )
        assert session.page_map is not None
        images = session.page_map.readable_images(0, 0, 400)
        assert len(images) == 1
        image = images[0]
        assert image.run_id.startswith("i") and not image.cells and image.nonblank_characters == 0
        assert session.page_map.readable_images(0, image.top, image.bottom) == images
        assert not session.page_map.readable_images(0, image.bottom, image.bottom + 1)
        assert not session.page_map.readable_images(1, 0, 400)
        assert any(span.image_kind == "placeholder" for span in session.page_map.spans)
    finally:
        await session.close()


async def test_xhtml_self_closing_title_does_not_swallow_body(
    tmp_path: Path,
    native_render_worker: RenderWorkerProcess,
) -> None:
    """XHTML 的 <title/> 在 HTML5 排版中不得吞掉正文，正文与图片锚点均可定位。"""
    source = (
        '<?xml version="1.0" encoding="UTF-8" standalone="no" ?>'
        '<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.1//EN" "http://www.w3.org/TR/xhtml11/DTD/xhtml11.dtd">'
        '<html xmlns="http://www.w3.org/1999/xhtml">'
        '<head><title/><link href="../Styles/stylesheets.css" rel="stylesheet" type="text/css"/></head>'
        '<body><div class="sep"/><p>正文首句</p><img src="missing.png" alt="配图"/></body></html>'
    )
    prepared = prepare_document(source)
    anchor = prepared.anchor_from_source(source.index("正文首句"))
    session = RenderSession(tmp_path, worker=native_render_worker)
    try:
        count = await session.paginate(
            prepared, spec=PageRenderSpec(width=320, height=400), stylesheet="", images={}
        )
        assert count == 1
        assert session.page_map is not None
        assert session.page_map.locate(anchor) == 0
        assert prepared.source_offset(anchor) == source.index("正文首句")
        assert any(span.run_id.startswith("i") for span in session.page_map.spans)
    finally:
        await session.close()


async def test_nonempty_source_producing_zero_spans_fails_explicitly(
    tmp_path: Path,
    native_render_worker: RenderWorkerProcess,
) -> None:
    """原文存在正文片段却生成零可见 span 时，必须显式报错而非静默展示白页。"""
    from weread_cli.rendering.graphics_render import RenderError

    prepared = prepare_document("<html><body><p>全部被隐藏的正文</p></body></html>")
    session = RenderSession(tmp_path, worker=native_render_worker)
    try:
        with pytest.raises(RenderError, match="图形排版失败"):
            await session.paginate(
                prepared,
                spec=PageRenderSpec(width=320, height=400),
                stylesheet="body { display: none; }",
                images={},
            )
    finally:
        await session.close()


async def test_native_glyph_boxes_restore_mixed_cjk_english_br_and_footnote_selection(
    tmp_path: Path,
    native_render_worker: RenderWorkerProcess,
) -> None:
    """真实 WeasyPrint/Pango 契约：多段中英混排、软折行、<br> 硬换行与图片型脚注的字素盒及选区文本完全还原。"""
    source = (
        "<html><body>"
        "<p>中文长句在窄版心内自动软折行拼接，"
        "English words wrap smoothly across lines"
        '<img alt="行内脚注说明" class="qqreader-footnote" src="../Images/note.png"/>'
        "尾句收束。</p>"
        "<p>春眠不觉晓<br/>处处闻啼鸟</p>"
        '<p><img src="missing.png" alt="配图"/></p>'
        "</body></html>"
    )
    prepared = prepare_document(source, "epub")
    session = RenderSession(tmp_path, worker=native_render_worker)
    try:
        count = await session.paginate(
            prepared,
            spec=PageRenderSpec(width=260, height=520, font_size=18, line_height=1.5),
            stylesheet="",
            images={},
        )
        assert count == 1
        assert session.page_map is not None

        snapshot = build_selection_snapshot(prepared, session.page_map, [(0, 0.0, 520.0)])
        assert snapshot.pages == (0,)
        assert len(snapshot.lines) >= 4
        assert all(glyph.width > 0 and glyph.height > 0 for glyph in snapshot.glyphs)

        expected_p1 = (
            "中文长句在窄版心内自动软折行拼接，English words wrap smoothly across lines尾句收束。"
        )
        expected_p2 = "春眠不觉晓\n处处闻啼鸟"
        assert (
            extract_text(snapshot, 0, len(snapshot.glyphs) - 1) == f"{expected_p1}\n{expected_p2}"
        )

        selection = TextSelectionSession()
        assert selection.enter_cursor(snapshot)
        assert selection.yank_paragraph_text() == expected_p1
        assert selection.move_paragraph_forward() is True
        assert selection.yank_paragraph_text() == expected_p2
    finally:
        await session.close()
