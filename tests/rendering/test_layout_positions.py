"""以最终 PDF 的实际文本验证私有布局接口契约及锚点重排。"""

from pathlib import Path

import pypdfium2 as pdfium  # type: ignore[import-untyped]
import pytest

from weread_tui.rendering.graphics_render import RenderSession
from weread_tui.reading.source_positions import prepare_document


@pytest.mark.parametrize("font_size", [16, 20, 28])
@pytest.mark.parametrize("line_height", [1.2, 1.6, 2.0])
async def test_long_paragraph_anchor_matches_actual_pdf_page(tmp_path: Path, font_size: int, line_height: float) -> None:
    """tmp_path 隔离会话；font_size/line_height 变化后锚点仍位于包含它的真实 PDF 页。"""
    before = "重复句中文 English 与组合 e\u0301、emoji 😀👩‍💻。" * 35
    after = "这是同段后面的重复句，重复句。" * 35
    source = f"<p>{before}锚{after}</p><p>下一段<em>强调 &amp; 实体 &#x1f600;</em></p>"
    prepared = prepare_document(source)
    anchor = prepared.anchor_from_source(source.index("锚"))
    session = RenderSession(tmp_path)
    try:
        count = await session.paginate(prepared, stylesheet="", images={}, width=320, height=400,
                                       font_size=font_size, line_height=line_height)
        assert count >= 3
        assert session.page_map is not None
        mapped_page = session.page_map.locate(anchor)
        actual_pages = []
        with pdfium.PdfDocument(session.directory / "chapter.pdf") as document:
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


async def test_preserved_txt_spaces_remain_addressable(tmp_path: Path) -> None:
    """tmp_path 隔离排版；pre-wrap 的行首空格不被误当作已折叠空白。"""
    prepared = prepare_document("  A\n  B", "txt")
    anchor = prepared.anchor_from_source(0)
    assert anchor.text_offset == 0
    assert prepared.source_offset(anchor) == 0
    session = RenderSession(tmp_path)
    try:
        await session.paginate(prepared, stylesheet="", images={}, width=320, height=400)
        assert session.page_map is not None
        assert session.page_map.locate(anchor) == 0
    finally:
        await session.close()


@pytest.mark.parametrize("alternative", ["A", "缺失图片替代文字" * 20])
async def test_missing_image_alternative_preserves_object_anchor(tmp_path: Path, alternative: str) -> None:
    """alternative 换行也只映射图片对象，后续正文保持可定位。"""
    prepared = prepare_document(f'<img src="missing.png" alt="{alternative}"><p>正文</p>')
    session = RenderSession(tmp_path)
    try:
        await session.paginate(prepared, stylesheet="", images={}, width=320, height=400)
        assert session.page_map is not None
        images = [span for span in session.page_map.spans if span.run_id.startswith("i")]
        assert images and all(span.start == 0 and span.end == 1 for span in images)
        assert all(not span.cells and span.nonblank_characters == 0 for span in images)
        assert any(span.nonblank_characters for span in session.page_map.spans)
    finally:
        await session.close()


@pytest.mark.parametrize("style", ["visibility:hidden", "opacity:0", "display:none"])
@pytest.mark.parametrize("loaded", [False, True])
async def test_hidden_image_does_not_match_alt_as_body(tmp_path: Path, style: str, loaded: bool) -> None:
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
    session = RenderSession(tmp_path)
    try:
        await session.paginate(prepared, stylesheet="", images=images, width=320, height=400)
        assert session.page_map is not None
        assert session.page_map.locate(anchor) == 0
        assert not any(span.run_id.startswith("i") for span in session.page_map.spans)
        assert prepared.source_offset(anchor) == source.index("后续正文")
    finally:
        await session.close()


async def test_missing_image_has_short_placeholder_and_stable_following_anchor(tmp_path: Path) -> None:
    """tmp_path 隔离真实分页；长 alt 不撑页，重排后正文源坐标保持不变。"""
    source = f'<img src="missing.png" alt="{"很长的替代文字" * 2000}"><p>后续正文</p>'
    prepared = prepare_document(source)
    anchor = prepared.anchor_from_source(source.index("后续正文"))
    session = RenderSession(tmp_path)
    try:
        for width in (320, 400):
            assert await session.paginate(prepared, stylesheet="", images={}, width=width, height=400) == 1
            assert session.page_map is not None
            placeholders = [span for span in session.page_map.spans if span.image_kind == "placeholder"]
            assert placeholders
            assert all(not span.cells and span.nonblank_characters == 0 for span in placeholders)
            assert not session.page_map.readable_images(0, 0, 400)
            assert session.page_map.locate(anchor) == 0
            assert prepared.source_offset(anchor) == source.index("后续正文")
        with pdfium.PdfDocument(session.directory / "chapter.pdf") as document:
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


async def test_loaded_image_is_readable_only_in_its_actual_viewport(tmp_path: Path) -> None:
    """tmp_path 提供真实缓存图片，成功 ReplacedBox 不产生文字光标或占位身份。"""
    from PIL import Image

    path = tmp_path / "image.png"
    Image.new("RGB", (80, 80), "red").save(path)
    prepared = prepare_document('<img src="image.png" alt="替代文字"><img src="missing.png">')
    session = RenderSession(tmp_path)
    try:
        await session.paginate(prepared, stylesheet="", images={"image.png": path}, width=320, height=400)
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
