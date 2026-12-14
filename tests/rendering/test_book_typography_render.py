"""通过真实 WeasyPrint/PDFium 分页验证原书字体映射、正文还原、相对字号、行距与单色透明约束。"""

import ctypes
import subprocess
from pathlib import Path

import pypdfium2 as pdfium  # type: ignore[import-untyped]
import pypdfium2.raw as pdfium_c  # type: ignore[import-untyped]
import pytest
from PIL import Image

from weread_cli.reading.source_positions import prepare_document
from weread_cli.rendering.color_contrast import TARGET_ANNOTATION_CONTRAST, contrast_ratio
from weread_cli.rendering.graphics_render import RenderSession, RenderWorkerProcess

pytestmark = pytest.mark.macos_native


def _installed_font_families() -> set[str]:
    """查询当前系统 Fontconfig 可见字族名集合，区分按需下载字体与回退断言。"""
    result = subprocess.run(
        ["fc-list", ":", "family"],
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    if result.returncode != 0:
        return set()
    families: set[str] = set()
    for line in result.stdout.splitlines():
        for name in line.split(","):
            cleaned = name.strip()
            if cleaned:
                families.add(cleaned)
    return families


def _pdf_char_fonts(pdf_path: Path) -> dict[str, str]:
    """通过 PDFium 读取 PDF 首页每个字符实际使用的字体名。"""
    result: dict[str, str] = {}
    with pdfium.PdfDocument(pdf_path) as document:
        page = document[0]
        text = page.get_textpage()
        try:
            content = text.get_text_range()
            flags = ctypes.c_int()
            for index, character in enumerate(content):
                length = pdfium_c.FPDFText_GetFontInfo(
                    text.raw, index, None, 0, ctypes.byref(flags)
                )
                if length > 1:
                    buffer = ctypes.create_string_buffer(length)
                    pdfium_c.FPDFText_GetFontInfo(
                        text.raw, index, buffer, length, ctypes.byref(flags)
                    )
                    result[character] = buffer.value.decode("latin1")
        finally:
            text.close()
            page.close()
    return result


@pytest.mark.asyncio(loop_scope="module")
async def test_book_annotations_render_with_mapped_fonts_relative_sizes_and_annotation_colors(
    tmp_path: Path,
    native_render_worker: RenderWorkerProcess,
) -> None:
    """《资治通鉴》式批注应保留正文清晰黑体、胡注/章校楷体与原书批注彩色，同时将写死的无彩色正文回落为终端前景色。"""
    stylesheet = """
    .content { font-family: "汉仪旗黑50S", "HYQiHei-50s"; font-size: 1em; text-indent: 2em; color: #2b2c2e; }
    .color-1 { font-family: "汉仪楷体", "ETrump KaiTi", "方正仿宋", "FZFSJW--GB1-0"; font-size: 1em; color: #268E47; }
    .color-5 { font-family: "汉仪楷体", "ETrump KaiTi", "方正仿宋", "FZFSJW--GB1-0"; font-size: 0.8em; color: #963993; }
    """
    source = (
        '<html><body><p class="content">兄弟忠孝 A1，'
        '<span class="color-5">章校小字 B2。</span>'
        "社稷是賴；"
        '<span class="color-1">賢曰胡注 C3。</span>'
        "</p></body></html>"
    )
    prepared = prepare_document(source)
    body_anchor = prepared.anchor_from_source(source.index("兄"))
    note_anchor = prepared.anchor_from_source(source.index("賢"))
    small_anchor = prepared.anchor_from_source(source.index("章"))

    session = RenderSession(tmp_path, worker=native_render_worker)
    try:
        count = await session.paginate(
            prepared,
            stylesheet=stylesheet,
            images={},
            width=480,
            height=400,
            font_size=20,
            line_height=1.6,
            foreground="#c0caf5",
            background="#24283b",
        )
        assert count == 1
        mapping = session.page_map
        assert mapping is not None

        body_cell = mapping.character_for(body_anchor)
        note_cell = mapping.character_for(note_anchor)
        small_cell = mapping.character_for(small_anchor)
        assert body_cell is not None and note_cell is not None and small_cell is not None
        # 兄为段首 ::first-letter 独立字盒，賢与章为各 span 首字含半份默认中文基准字间距（0.08em）。
        assert body_cell.width == pytest.approx(20.0, abs=0.5)
        assert note_cell.width == pytest.approx(21.6, abs=0.5)
        assert small_cell.width == pytest.approx(17.28, abs=0.5)
        assert small_cell.width < body_cell.width
        assert small_cell.width / note_cell.width == pytest.approx(0.8, abs=0.02)
        assert prepared.source_offset(small_cell.anchor) == source.index("章")

        families = _installed_font_families()
        has_kaiti = bool(families & {"Kaiti SC", "STKaiti"})
        has_sans_cjk = bool(families & {"PingFang SC", "STHeiti", "Hiragino Sans GB"})

        char_fonts = _pdf_char_fonts(await session.export_pdf())
        if has_sans_cjk:
            assert "Songti" not in char_fonts["兄"] and "Kaiti" not in char_fonts["兄"], char_fonts
        else:
            assert char_fonts["兄"] and "Kaiti" not in char_fonts["兄"], char_fonts
        assert "Verdana" in char_fonts["A"] and "Verdana" in char_fonts["1"], char_fonts
        if has_kaiti:
            assert "Kaiti" in char_fonts["賢"], char_fonts
            assert "Kaiti" in char_fonts["章"], char_fonts
        else:
            assert "Songti" in char_fonts["賢"], char_fonts
            assert "Songti" in char_fonts["章"], char_fonts
        assert "Verdana" in char_fonts["C"] and "Verdana" in char_fonts["3"], char_fonts
        assert "Verdana" in char_fonts["B"] and "Verdana" in char_fonts["2"], char_fonts

        with Image.open(await session.page(0)) as page:
            assert page.getchannel("A").getextrema()[0] == 0
            data = page.convert("RGB").tobytes()
            colors = set(zip(data[0::3], data[1::3], data[2::3], strict=True))
            assert (192, 202, 245) in colors
            # 在 Tokyo Night (#24283b) 深底上，胡注绿与章校紫自适应提亮至 >= 4.5:1 且保持绿/紫区分。
            adapted_green = (62, 162, 89)
            adapted_purple = (204, 107, 199)
            assert adapted_green in colors
            assert adapted_purple in colors
            bg_rgb = (0x24 / 255.0, 0x28 / 255.0, 0x3B / 255.0)
            assert (
                contrast_ratio(
                    (adapted_green[0] / 255.0, adapted_green[1] / 255.0, adapted_green[2] / 255.0),
                    bg_rgb,
                )
                >= TARGET_ANNOTATION_CONTRAST
            )
            assert (
                contrast_ratio(
                    (
                        adapted_purple[0] / 255.0,
                        adapted_purple[1] / 255.0,
                        adapted_purple[2] / 255.0,
                    ),
                    bg_rgb,
                )
                >= TARGET_ANNOTATION_CONTRAST
            )
            assert (43, 44, 46) not in colors

        # 纯黑背景下 #268E47 原对比度已达标，应严格保留原始像素 (38, 142, 71)。
        await session.paginate(
            prepared,
            stylesheet=stylesheet,
            images={},
            width=480,
            height=400,
            font_size=20,
            line_height=1.6,
            foreground="#c0caf5",
            background="#000000",
        )
        with Image.open(await session.page(0)) as black_page:
            black_data = black_page.convert("RGB").tobytes()
            black_colors = set(
                zip(black_data[0::3], black_data[1::3], black_data[2::3], strict=True)
            )
            assert (38, 142, 71) in black_colors
    finally:
        await session.close()


@pytest.mark.asyncio(loop_scope="module")
async def test_inline_styles_follow_font_zoom_and_user_line_height(
    tmp_path: Path,
    native_render_worker: RenderWorkerProcess,
) -> None:
    """文档内 <style> 与内联 style 的绝对像素字号应随用户字号等比缩放，且原书 line-height 不覆盖用户行距。"""
    source = (
        "<html><head><style>"
        "p { line-height: 1.0 !important; }"
        '.px-note { font-family: "DK-FANGSONG"; font-size: 12px; }'
        "</style></head><body>"
        "<p>第一行正文内容测试换行距离用字甲乙丙丁戊己庚辛壬癸</p>"
        '<p class="px-note">仿宋小字 D4</p>'
        '<p><span style="font-size: 24px; line-height: 1.0;">大号内联</span></p>'
        "</body></html>"
    )
    prepared = prepare_document(source)
    px_anchor = prepared.anchor_from_source(source.index("仿"))
    large_anchor = prepared.anchor_from_source(source.index("大"))

    session_tight = RenderSession(tmp_path / "tight", worker=native_render_worker)
    session_loose = RenderSession(tmp_path / "loose", worker=native_render_worker)
    try:
        await session_tight.paginate(
            prepared, stylesheet="", images={}, width=240, height=600, font_size=20, line_height=1.2
        )
        await session_loose.paginate(
            prepared, stylesheet="", images={}, width=240, height=600, font_size=30, line_height=2.0
        )

        assert session_tight.page_map is not None and session_loose.page_map is not None
        tight_px = session_tight.page_map.character_for(px_anchor)
        loose_px = session_loose.page_map.character_for(px_anchor)
        tight_large = session_tight.page_map.character_for(large_anchor)
        assert tight_px is not None and loose_px is not None and tight_large is not None
        # 12px -> 0.75em，随 20px -> 30px 等比放大 1.5 倍；24px -> 1.5em。
        assert tight_px.width == pytest.approx(15.0, abs=0.5)
        assert loose_px.width == pytest.approx(22.5, abs=0.5)
        assert tight_large.width == pytest.approx(30.0, abs=0.5)

        tight_lines = session_tight.page_map.visible_lines(0, 0, 600)
        loose_lines = session_loose.page_map.visible_lines(0, 0, 600)
        assert len(tight_lines) >= 2 and len(loose_lines) >= 2
        assert (loose_lines[1].top - loose_lines[0].top) > (
            tight_lines[1].top - tight_lines[0].top
        ) * 1.5

        families = _installed_font_families()
        char_fonts = _pdf_char_fonts(await session_tight.export_pdf())
        if "STFangsong" in families:
            assert "Fangsong" in char_fonts["仿"] or "FANGSO" in char_fonts["仿"].upper(), (
                char_fonts
            )
        else:
            assert "Songti" in char_fonts["仿"], char_fonts
        assert "Verdana" in char_fonts["D"] and "Verdana" in char_fonts["4"], char_fonts
    finally:
        await session_tight.close()
        await session_loose.close()


async def test_kaiti_and_fangsong_fallback_to_songti_when_mobile_assets_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """模拟无按需下载字体的干净 macOS 环境，楷体与仿宋映射应平滑回退到 Songti SC。"""
    supplemental = Path("/System/Library/Fonts/Supplemental")
    if not (supplemental / "Songti.ttc").exists() or not (supplemental / "Verdana.ttf").exists():
        pytest.skip("当前环境缺少系统内建 Songti.ttc 或 Verdana.ttf")

    fonts_dir = tmp_path / "fonts"
    fonts_dir.mkdir()
    (fonts_dir / "Songti.ttc").symlink_to(supplemental / "Songti.ttc")
    (fonts_dir / "Verdana.ttf").symlink_to(supplemental / "Verdana.ttf")
    cache_dir = tmp_path / "fc-cache"
    cache_dir.mkdir()
    fonts_conf = tmp_path / "fonts.conf"
    fonts_conf.write_text(
        f"<fontconfig><dir>{fonts_dir}</dir><cachedir>{cache_dir}</cachedir></fontconfig>",
        encoding="utf-8",
    )
    monkeypatch.setenv("FONTCONFIG_FILE", str(fonts_conf))

    source = (
        "<html><head><style>"
        '.kaiti { font-family: "汉仪楷体"; }'
        '.fangsong { font-family: "DK-FANGSONG"; }'
        "</style></head><body>"
        '<p class="kaiti">楷体回退 A1</p>'
        '<p class="fangsong">仿宋回退 B2</p>'
        "</body></html>"
    )
    prepared = prepare_document(source)
    session = RenderSession(tmp_path / "render")
    try:
        count = await session.paginate(
            prepared, stylesheet="", images={}, width=360, height=400, font_size=20, line_height=1.5
        )
        assert count == 1
        char_fonts = _pdf_char_fonts(await session.export_pdf())
        assert "Songti" in char_fonts["楷"], char_fonts
        assert "Songti" in char_fonts["仿"], char_fonts
        assert "Verdana" in char_fonts["A"] and "Verdana" in char_fonts["B"], char_fonts
    finally:
        await session.close()
