"""通过真实 PDF/PNG 验证终端配色和最终布局的行数据。"""

from pathlib import Path

import pytest
from PIL import Image

from weread_cli.reading.source_positions import prepare_document
from weread_cli.rendering.color_contrast import composite_over_background, contrast_ratio
from weread_cli.rendering.graphics_render import RenderSession, RenderWorkerProcess
from weread_cli.rendering.render_spec import PageRenderSpec

pytestmark = [pytest.mark.macos_native, pytest.mark.asyncio(loop_scope="module")]


@pytest.mark.parametrize(
    "foreground,background,paper,ink,expected_preserved,expected_adapted_absent",
    [
        ("#c0caf5", "#24283b", (36, 40, 59), (192, 202, 245), (240, 224, 64), (38, 142, 71)),
        ("#203040", "#f0f4f8", (240, 244, 248), (32, 48, 64), (150, 57, 147), (240, 224, 64)),
    ],
)
async def test_page_uses_terminal_colors_and_keeps_images_unchanged(
    tmp_path: Path,
    native_render_worker: RenderWorkerProcess,
    foreground: str,
    background: str,
    paper: tuple[int, int, int],
    ink: tuple[int, int, int],
    expected_preserved: tuple[int, int, int],
    expected_adapted_absent: tuple[int, int, int],
) -> None:
    """tmp_path 隔离原图；深浅终端下无彩色回落 ink，达标有彩色保原色、低对比有彩色自适应达标且背景全透明。"""
    picture = tmp_path / "red.png"
    Image.new("RGB", (32, 32), "red").save(picture)
    session = RenderSession(tmp_path / "render", worker=native_render_worker)
    try:
        await session.paginate(
            prepare_document(
                '<p style="color:#222222;background:yellow">中文甲乙</p>'
                '<p style="color:#f5f5f5">浅灰正文<a href="#note">未着色链接</a><mark>标记</mark></p>'
                '<p style="color:#268E47;background:yellow">绿批注'
                '<span style="color:#963993">紫批注</span>'
                '<span style="color:#f0e040">亮黄批注</span></p>'
                '<img src="red.png">'
            ),
            spec=PageRenderSpec(
                width=320, height=400, foreground=foreground, background=background
            ),
            stylesheet="",
            images={"red.png": picture},
        )
        with Image.open(await session.page(0)) as page:
            assert page.mode == "RGBA"
            assert page.getchannel("A").getextrema()[0] == 0
            raw = page.tobytes()
            visible_rgba = [
                (raw[i], raw[i + 1], raw[i + 2], raw[i + 3])
                for i in range(0, len(raw), 4)
                if raw[i + 3] > 0
            ]
            solid_colors = {(r, g, b) for r, g, b, a in visible_rgba if a >= 240}
            assert ink in solid_colors
            assert expected_preserved in solid_colors
            assert expected_adapted_absent not in solid_colors
            assert (255, 0, 0) in solid_colors
            assert (34, 34, 34) not in solid_colors
            assert (245, 245, 245) not in solid_colors
            assert (255, 255, 0) not in solid_colors
            assert (0, 0, 255) not in solid_colors
            # 浅底下的 #f0e040 与深底下的 #268E47 在真实 RGBA 合成下均满足 >= 5.5:1 的高对比度。
            bg_rgb = (paper[0] / 255.0, paper[1] / 255.0, paper[2] / 255.0)
            assert any(
                contrast_ratio(
                    composite_over_background((r / 255.0, g / 255.0, b / 255.0), a / 255.0, bg_rgb),
                    bg_rgb,
                )
                >= 5.5
                and max(r, g, b) - min(r, g, b) > 30
                and (r, g, b) not in (ink, (255, 0, 0), expected_preserved)
                for r, g, b, a in visible_rgba
                if a >= 240
            )
    finally:
        await session.close()


async def test_visible_lines_match_final_layout_and_count_only_nonblank_characters(
    tmp_path: Path,
    native_render_worker: RenderWorkerProcess,
) -> None:
    """合并同一行的不同源片段；可见行统计不能把空格当阅读字符。"""
    import pypdfium2 as pdfium  # type: ignore[import-untyped]

    source = "<p>甲 乙<span>丙</span></p><p>丁戊</p>"
    prepared = prepare_document(source)
    session = RenderSession(tmp_path, worker=native_render_worker)
    try:
        await session.paginate(
            prepared, spec=PageRenderSpec(width=320, height=400), stylesheet="", images={}
        )
        mapping = session.page_map
        assert mapping is not None
        lines = mapping.visible_lines(0, 0, 400)
        assert [line.nonblank_characters for line in lines] == [3, 2]
        assert [prepared.source_offset(line.anchor) for line in lines] == [
            source.index("甲"),
            source.index("丁"),
        ]
        assert 0 < lines[0].top < lines[0].bottom <= lines[1].top < lines[1].bottom < 400
        assert mapping.visible_lines(0, lines[1].top, lines[1].bottom) == [lines[1]]
        with pdfium.PdfDocument(await session.export_pdf()) as pdf:
            page = pdf[0]
            text = page.get_textpage()
            try:
                assert "".join(text.get_text_range().split()) == "甲乙丙丁戊"
            finally:
                text.close()
                page.close()
    finally:
        await session.close()


async def test_viewport_showing_only_inline_image_does_not_count_text_below_it(
    tmp_path: Path,
    native_render_worker: RenderWorkerProcess,
) -> None:
    """同行高图上半部分可见时，不能把下方尚未露出的文字计为可见字符。"""
    picture = tmp_path / "tall.png"
    Image.new("RGB", (32, 160), "red").save(picture)
    session = RenderSession(tmp_path / "render", worker=native_render_worker)
    try:
        await session.paginate(
            prepare_document('<p><img src="tall.png">甲乙</p>'),
            spec=PageRenderSpec(width=320, height=400),
            stylesheet="",
            images={"tall.png": picture},
        )
        mapping = session.page_map
        assert mapping is not None
        image = next(span for span in mapping.spans if span.run_id.startswith("i"))
        text = next(span for span in mapping.spans if span.nonblank_characters)
        assert text.top > image.top + 80
        lines = mapping.visible_lines(0, image.top + 4, image.top + 20)
        assert lines and sum(line.nonblank_characters for line in lines) == 0
    finally:
        await session.close()


@pytest.mark.parametrize(
    ("foreground", "background"), [("#c0caf5", "#24283b"), ("#203040", "#f0f4f8")]
)
async def test_inline_svg_keeps_its_original_current_color(
    tmp_path: Path,
    native_render_worker: RenderWorkerProcess,
    foreground: str,
    background: str,
) -> None:
    """深浅终端配色下，SVG 插图的 currentColor 属于原图，不应被书页文字配色或背景自适应重写。"""
    session = RenderSession(tmp_path, worker=native_render_worker)
    try:
        await session.paginate(
            '<svg width="32" height="32" style="color:red"><rect width="32" height="32" fill="currentColor"/></svg>',
            spec=PageRenderSpec(
                width=320, height=400, foreground=foreground, background=background
            ),
            stylesheet="",
            images={},
        )
        with Image.open(await session.page(0)) as page:
            assert page.convert("RGB").getpixel((50, 50)) == (255, 0, 0)
    finally:
        await session.close()


async def test_character_cells_follow_native_graphemes_and_original_source(
    tmp_path: Path,
    native_render_worker: RenderWorkerProcess,
) -> None:
    """逐字光标使用原生字符矩形，组合字符不拆开，重复文字/实体仍有独立源身份。"""
    prepared = prepare_document("<p>甲乙 e\u0301 😀 &amp;甲</p>")
    session = RenderSession(tmp_path, worker=native_render_worker)
    try:
        await session.paginate(
            prepared, spec=PageRenderSpec(width=320, height=400), stylesheet="", images={}
        )
        mapping = session.page_map
        assert mapping is not None
        cells = mapping.characters
        texts = [
            prepared.runs[cell.anchor.run_id].text[cell.anchor.text_offset : cell.end]
            for cell in cells
        ]
        assert texts == ["甲", "乙", " ", "e\u0301", " ", "😀", " ", "&", "甲"]
        assert cells[0].x < cells[1].x < cells[2].x
        assert all(cell.height > 0 for cell in cells)
        assert cells[0].anchor != cells[-1].anchor
        assert prepared.source_offset(cells[-2].anchor) == "<p>甲乙 e\u0301 😀 &amp;甲</p>".index(
            "&amp;"
        )
    finally:
        await session.close()


async def test_native_cursor_rectangles_contain_the_actual_pdf_characters(
    tmp_path: Path,
    native_render_worker: RenderWorkerProcess,
) -> None:
    """Pango 矩形必须包住 PDF 中实际绘制的字，不只验证元数据自洽。"""
    import pypdfium2 as pdfium

    session = RenderSession(tmp_path, worker=native_render_worker)
    try:
        await session.paginate(
            prepare_document("<p>甲乙</p>"),
            spec=PageRenderSpec(width=320, height=400),
            stylesheet="",
            images={},
        )
        assert session.page_map is not None
        with pdfium.PdfDocument(await session.export_pdf()) as pdf:
            page = pdf[0]
            text = page.get_textpage()
            try:
                for index, cell in enumerate(session.page_map.characters):
                    left, bottom, right, top = text.get_charbox(index)
                    assert cell.x - 1 <= left * 4 / 3 <= right * 4 / 3 <= cell.x + cell.width + 1
                    assert cell.top - 1 <= (page.get_height() - top) * 4 / 3
                    assert (page.get_height() - bottom) * 4 / 3 <= cell.top + cell.height + 1
            finally:
                text.close()
                page.close()
    finally:
        await session.close()


@pytest.mark.parametrize("cell_width", [8, 12, 20])
@pytest.mark.parametrize("zoom", [1.0, 1.1])
async def test_cjk_size_matches_terminal_grid(
    tmp_path: Path,
    native_render_worker: RenderWorkerProcess,
    cell_width: int,
    zoom: float,
) -> None:
    """cell_width/zoom 确定字号，零字间距下真实字素宽度与终端列数对应，默认倍率下包含中文字间距。"""
    font_size = 1.8 * cell_width * zoom
    session = RenderSession(tmp_path, worker=native_render_worker)
    try:
        await session.paginate(
            prepare_document("<p>甲乙丙丁</p>"),
            spec=PageRenderSpec(
                width=600, height=400, font_size=font_size, letter_spacing_scale=0.0
            ),
            stylesheet="",
            images={},
        )
        assert session.page_map is not None
        for cell in session.page_map.characters:
            assert cell.width == pytest.approx(font_size, abs=0.01)

        await session.paginate(
            prepare_document("<p>甲乙丙丁</p>"),
            spec=PageRenderSpec(width=600, height=400, font_size=font_size),
            stylesheet="",
            images={},
        )
        assert session.page_map is not None
        # 默认 1.0 倍阅读字间距下，中间汉字「丙」字素宽度应包含完整 0.16em 中文基准字间距。
        assert session.page_map.characters[2].width == pytest.approx(font_size * 1.16, abs=0.02)
    finally:
        await session.close()
