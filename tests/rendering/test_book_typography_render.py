"""通过真实 WeasyPrint/PDFium 分页验证系统默认无衬线正文、四类备选字体族、5.5:1 批注色与暗底光栅化亮度校准。"""

import ctypes
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path

import pypdfium2 as pdfium  # type: ignore[import-untyped]
import pypdfium2.raw as pdfium_c  # type: ignore[import-untyped]
import pytest
from PIL import Image

from weread_cli.reading.source_positions import prepare_document
from weread_cli.rendering.color_contrast import (
    composite_over_background,
    contrast_ratio,
    relative_luminance,
)
from weread_cli.rendering.graphics_render import RenderSession, RenderWorkerProcess
from weread_cli.rendering.render_spec import PageRenderSpec

pytestmark = pytest.mark.macos_native

_DEFAULT_SANS_MARKERS = ("PingFang", "Hiragino-Sans-GB", "HiraginoSansGB", "Heiti")
_JAPANESE_FONT_MARKERS = ("HiraMin", "HiraKaku", "HiraginoMincho", "HiraginoKaku")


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


def _is_default_sans_font(font_name: str) -> bool:
    """判断嵌入字体名是否属于系统默认中文无衬线字体链。"""
    return any(marker in font_name for marker in _DEFAULT_SANS_MARKERS)


def _rgba_ink_pixels(
    image: Image.Image,
    *,
    min_alpha: int = 1,
) -> list[tuple[int, int, int, int]]:
    """提取 RGBA 图像中透明度不低于 min_alpha 的全部像素，不丢弃 alpha 通道。"""
    rgba = image.convert("RGBA")
    raw = rgba.tobytes()
    return [
        (raw[i], raw[i + 1], raw[i + 2], raw[i + 3])
        for i in range(0, len(raw), 4)
        if raw[i + 3] >= min_alpha
    ]


def _rgba_effective_luminance_gain(
    image: Image.Image,
    background_rgb: tuple[float, float, float],
    *,
    exclude_boxes: Sequence[tuple[int, int, int, int]] = (),
) -> float:
    """按 sRGB source-over 真实合成计算非排除区全部墨迹像素相对背景的 WCAG 有效发光增益总和。"""
    rgba = image.convert("RGBA")
    width, height = rgba.size
    raw = rgba.tobytes()
    bg_lum = relative_luminance(background_rgb)
    total_gain = 0.0
    for y in range(height):
        row_offset = y * width * 4
        for x in range(width):
            if any(x0 <= x < x1 and y0 <= y < y1 for x0, y0, x1, y1 in exclude_boxes):
                continue
            offset = row_offset + x * 4
            a = raw[offset + 3]
            if a == 0:
                continue
            r, g, b = raw[offset], raw[offset + 1], raw[offset + 2]
            composited = composite_over_background(
                (r / 255.0, g / 255.0, b / 255.0), a / 255.0, background_rgb
            )
            gain = relative_luminance(composited) - bg_lum
            if gain > 0.0:
                total_gain += gain
    return total_gain


def _find_nonzero_pixel_bbox(
    image: Image.Image,
    predicate: Callable[[tuple[int, int, int, int]], bool],
) -> tuple[int, int, int, int]:
    """查找满足像素谓词的区域最小包围盒 (x0, y0, x1, y1)。"""
    rgba = image.convert("RGBA")
    width, height = rgba.size
    raw = rgba.tobytes()
    xs: list[int] = []
    ys: list[int] = []
    for y in range(height):
        row_offset = y * width * 4
        for x in range(width):
            offset = row_offset + x * 4
            pixel = (raw[offset], raw[offset + 1], raw[offset + 2], raw[offset + 3])
            if predicate(pixel):
                xs.append(x)
                ys.append(y)
    assert xs and ys
    return (min(xs), min(ys), max(xs) + 1, max(ys) + 1)


@pytest.mark.asyncio(loop_scope="module")
async def test_book_annotations_render_with_system_sans_four_fallbacks_and_5_5_contrast(
    tmp_path: Path,
    native_render_worker: RenderWorkerProcess,
) -> None:
    """商业正文与尾随 serif 剥离后落入系统无衬线字体，四类备选族生效，批注在 RGBA 合成下达 5.5:1 且无 Verdana。"""
    stylesheet = """
    .content { font-family: "汉仪旗黑50S", "HYQiHei-50s", serif; font-size: 1em; text-indent: 2em; color: #2b2c2e; }
    .color-1 { font-family: "汉仪楷体", "ETrump KaiTi", "方正仿宋", "FZFSJW--GB1-0"; font-size: 1em; color: #268E47; }
    .color-5 { font-family: "汉仪楷体", "ETrump KaiTi", "方正仿宋", "FZFSJW--GB1-0"; font-size: 0.8em; color: #963993; }
    .songti { font-family: "汉仪书宋二简", serif; }
    .mono { font-family: "Menlo", monospace; }
    .ok-green { color: #4caf50; }
    """
    source = (
        '<html><body><p class="content">兄弟直骨 A1，'
        '<span class="color-5">章校小字 B2。</span>'
        "社稷是賴；"
        '<span class="color-1">賢曰胡注 C3。</span>'
        '<span class="songti">宋刻引文。</span>'
        '<span class="mono">码X9</span>'
        '<span class="ok-green">亮绿</span>'
        "</p></body></html>"
    )
    prepared = prepare_document(source)
    body_anchor = prepared.anchor_from_source(source.index("兄"))
    note_anchor = prepared.anchor_from_source(source.index("曰"))
    small_anchor = prepared.anchor_from_source(source.index("校"))

    session = RenderSession(tmp_path, worker=native_render_worker)
    try:
        count = await session.paginate(
            prepared,
            spec=PageRenderSpec(
                width=640,
                height=420,
                font_size=20,
                line_height=1.6,
                foreground="#c0caf5",
                background="#24283b",
            ),
            stylesheet=stylesheet,
            images={},
        )
        assert count == 1
        mapping = session.page_map
        assert mapping is not None

        body_cell = mapping.character_for(body_anchor)
        note_cell = mapping.character_for(note_anchor)
        small_cell = mapping.character_for(small_anchor)
        assert body_cell is not None and note_cell is not None and small_cell is not None
        # 兄为段首 ::first-letter 独立字盒，曰与校为各自 span 中间汉字，含完整默认中文基准字间距（0.16em）。
        assert body_cell.width == pytest.approx(20.0, abs=0.5)
        assert note_cell.width == pytest.approx(23.2, abs=0.5)
        assert small_cell.width == pytest.approx(18.56, abs=0.5)
        assert small_cell.width < body_cell.width
        assert small_cell.width / note_cell.width == pytest.approx(0.8, abs=0.02)
        assert prepared.source_offset(small_cell.anchor) == source.index("校")

        families = _installed_font_families()
        has_kaiti = bool(families & {"Kaiti SC", "STKaiti"})

        char_fonts = _pdf_char_fonts(await session.export_pdf())
        # 未安装商业字体及尾随 serif 均剥离，落入系统默认中文无衬线字体；无 lang 文档补齐 zh-CN 不落日文字体。
        assert _is_default_sans_font(char_fonts["兄"]), char_fonts
        assert _is_default_sans_font(char_fonts["直"]), char_fonts
        assert _is_default_sans_font(char_fonts["骨"]), char_fonts
        assert not any(
            marker in font for font in char_fonts.values() for marker in _JAPANESE_FONT_MARKERS
        ), char_fonts
        assert not any("Verdana" in font for font in char_fonts.values()), char_fonts

        if has_kaiti:
            assert "Kaiti" in char_fonts["賢"], char_fonts
            assert "Kaiti" in char_fonts["章"], char_fonts
        else:
            assert "Songti" in char_fonts["賢"], char_fonts
            assert "Songti" in char_fonts["章"], char_fonts
        assert "Songti" in char_fonts["宋"] or "STSong" in char_fonts["宋"], char_fonts
        assert "Menlo" in char_fonts["X"] and "Menlo" in char_fonts["9"], char_fonts
        # 等宽中文缺字时回落至当前正文字体（默认无衬线），而非旧硬编码 Songti SC。
        assert _is_default_sans_font(char_fonts["码"]), char_fonts

        # 使用保留 alpha 通道的 RGBA 真实合成校验正文前景色与 >= 5.5:1 有色批注。
        bg_rgb = (0x24 / 255.0, 0x28 / 255.0, 0x3B / 255.0)
        with Image.open(await session.page(0)) as page:
            assert page.mode == "RGBA"
            assert page.getchannel("A").getextrema()[0] == 0
            solid_ink = _rgba_ink_pixels(page, min_alpha=240)
            solid_rgbs = {(r, g, b) for r, g, b, _ in solid_ink}
            assert (192, 202, 245) in solid_rgbs
            assert (43, 44, 46) not in solid_rgbs
            # 绿色胡注与紫色章校均在 Tokyo Night 上自适应至色值 >= 5.5:1，且高覆盖像素在 RGBA 真实合成后保持高可读对比度。
            green_pixels = [(r, g, b, a) for r, g, b, a in solid_ink if g > r + 40 and g > b + 30]
            purple_pixels = [(r, g, b, a) for r, g, b, a in solid_ink if r > g + 40 and b > g + 40]
            assert green_pixels, solid_rgbs
            assert purple_pixels, solid_rgbs
            assert any(
                contrast_ratio((r / 255.0, g / 255.0, b / 255.0), bg_rgb) >= 5.5
                and contrast_ratio(
                    composite_over_background((r / 255.0, g / 255.0, b / 255.0), a / 255.0, bg_rgb),
                    bg_rgb,
                )
                >= 5.0
                for r, g, b, a in green_pixels
            )
            assert any(
                contrast_ratio((r / 255.0, g / 255.0, b / 255.0), bg_rgb) >= 5.5
                and contrast_ratio(
                    composite_over_background((r / 255.0, g / 255.0, b / 255.0), a / 255.0, bg_rgb),
                    bg_rgb,
                )
                >= 5.0
                for r, g, b, a in purple_pixels
            )

        # 纯黑背景下 #268E47（约 5.04:1 < 5.5）被提亮，而 #4caf50（约 7.56:1 >= 5.5）严格保留原色 (76, 175, 80)。
        await session.paginate(
            prepared,
            spec=PageRenderSpec(
                width=520,
                height=420,
                font_size=20,
                line_height=1.6,
                foreground="#c0caf5",
                background="#000000",
            ),
            stylesheet=stylesheet,
            images={},
        )
        with Image.open(await session.page(0)) as black_page:
            black_solid = {(r, g, b) for r, g, b, _ in _rgba_ink_pixels(black_page, min_alpha=240)}
            assert (76, 175, 80) in black_solid
            assert (38, 142, 71) not in black_solid
    finally:
        await session.close()


@pytest.mark.asyncio(loop_scope="module")
async def test_inline_styles_follow_font_zoom_and_user_line_height(
    tmp_path: Path,
    native_render_worker: RenderWorkerProcess,
) -> None:
    """文档内 <style> 与内联 style 的绝对像素字号应随用户字号等比缩放，原书 line-height 不覆盖用户行距且无 Verdana。"""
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
            prepared,
            spec=PageRenderSpec(width=240, height=600, font_size=20, line_height=1.2),
            stylesheet="",
            images={},
        )
        await session_loose.paginate(
            prepared,
            spec=PageRenderSpec(width=240, height=600, font_size=30, line_height=2.0),
            stylesheet="",
            images={},
        )

        assert session_tight.page_map is not None and session_loose.page_map is not None
        tight_px = session_tight.page_map.character_for(px_anchor)
        loose_px = session_loose.page_map.character_for(px_anchor)
        tight_large = session_tight.page_map.character_for(large_anchor)
        assert tight_px is not None and loose_px is not None and tight_large is not None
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
        assert not any("Verdana" in font for font in char_fonts.values()), char_fonts
    finally:
        await session_tight.close()
        await session_loose.close()


async def test_kaiti_and_fangsong_fallback_to_songti_and_body_uses_builtin_sans_without_mobile_assets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """模拟无按需下载字体的干净 macOS 环境：正文命中系统永久内置无衬线，楷体/仿宋先回退 Songti SC。"""
    system_fonts = Path("/System/Library/Fonts")
    hiragino_gb = system_fonts / "Hiragino Sans GB.ttc"
    songti = system_fonts / "Supplemental" / "Songti.ttc"
    if not hiragino_gb.exists() or not songti.exists():
        pytest.skip("当前环境缺少系统内建 Hiragino Sans GB.ttc 或 Songti.ttc")

    fonts_dir = tmp_path / "fonts"
    fonts_dir.mkdir()
    (fonts_dir / "Hiragino Sans GB.ttc").symlink_to(hiragino_gb)
    (fonts_dir / "Songti.ttc").symlink_to(songti)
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
        "<p>正文默认无衬线</p>"
        '<p class="kaiti">楷体回退</p>'
        '<p class="fangsong">仿宋回退</p>'
        "</body></html>"
    )
    prepared = prepare_document(source)
    session = RenderSession(tmp_path / "render")
    try:
        count = await session.paginate(
            prepared,
            spec=PageRenderSpec(width=360, height=400, font_size=20, line_height=1.5),
            stylesheet="",
            images={},
        )
        assert count == 1
        char_fonts = _pdf_char_fonts(await session.export_pdf())
        assert "Hiragino-Sans-GB" in char_fonts["正"] or "HiraginoSansGB" in char_fonts["正"], (
            char_fonts
        )
        assert "Songti" in char_fonts["楷"], char_fonts
        assert "Songti" in char_fonts["仿"], char_fonts
    finally:
        await session.close()


@pytest.mark.asyncio(loop_scope="module")
async def test_dark_background_calibration_boosts_text_luminance_and_protects_inline_and_form_images(
    tmp_path: Path,
    native_render_worker: RenderWorkerProcess,
) -> None:
    """暗底光栅化校准应显著提升非插图文字的 RGBA 合成有效发光量，且普通与嵌套 Form 插图像素及浅底像素完全不变。"""
    plain_img = tmp_path / "plain.png"
    form_img = tmp_path / "form.png"
    # 使用半透明图片像素验证受保护插图不会被暗底 alpha gamma 校正误提亮。
    Image.new("RGBA", (40, 40), (220, 40, 40, 128)).save(plain_img)
    Image.new("RGBA", (40, 40), (40, 180, 220, 110)).save(form_img)

    source = (
        "<html><body>"
        "<p>暗底正文亮度校准对比测试：楷书微笔画与常规正文文字。</p>"
        '<p style="opacity: 0.4; font-weight: 200;">原本半透明细体正文</p>'
        '<p><img src="plain.png" style="width: 48px; height: 48px;"></p>'
        '<svg width="80" height="80">'
        '<g opacity="0.9" transform="translate(12, 8)">'
        '<image href="form.png" width="48" height="48"/>'
        "</g></svg>"
        "</body></html>"
    )
    images = {"plain.png": plain_img, "form.png": form_img}
    prepared = prepare_document(source)

    session_baseline = RenderSession(tmp_path / "baseline", worker=native_render_worker)
    session_dark = RenderSession(tmp_path / "dark", worker=native_render_worker)
    session_light = RenderSession(tmp_path / "light", worker=native_render_worker)
    try:
        await session_baseline.paginate(
            prepared,
            spec=PageRenderSpec(
                width=420, height=440, font_size=18, foreground="#c0caf5", background=None
            ),
            stylesheet="",
            images=images,
        )
        # 防假绿：确认测试样本在 PDF 中确实生成了嵌套在 Form XObject 内的图像对象。
        with pdfium.PdfDocument(await session_baseline.export_pdf()) as pdf:
            nested_images = [
                obj
                for obj in pdf[0].get_objects(filter=[pdfium_c.FPDF_PAGEOBJ_IMAGE])
                if obj.level >= 1
            ]
            assert nested_images
        await session_dark.paginate(
            prepared,
            spec=PageRenderSpec(
                width=420, height=440, font_size=18, foreground="#c0caf5", background="#24283b"
            ),
            stylesheet="",
            images=images,
        )
        await session_light.paginate(
            prepared,
            spec=PageRenderSpec(
                width=420, height=440, font_size=18, foreground="#c0caf5", background="#f0f4f8"
            ),
            stylesheet="",
            images=images,
        )

        with (
            Image.open(await session_baseline.page(0)) as base_img,
            Image.open(await session_dark.page(0)) as dark_img,
            Image.open(await session_light.page(0)) as light_img,
        ):
            # 浅色终端背景完全跳过校准，与未传背景色逐像素完全一致。
            assert light_img.tobytes() == base_img.tobytes()

            plain_box = _find_nonzero_pixel_bbox(
                base_img, lambda px: px[3] > 0 and px[0] > 180 and px[1] < 80
            )
            form_box = _find_nonzero_pixel_bbox(
                base_img, lambda px: px[3] > 0 and px[2] > 180 and px[0] < 80
            )
            # 两处插图（直接图像对象与嵌套 Form XObject）在暗底校准前后逐像素完全不变。
            assert dark_img.crop(plain_box).tobytes() == base_img.crop(plain_box).tobytes()
            assert dark_img.crop(form_box).tobytes() == base_img.crop(form_box).tobytes()

            # 排除插图后的非插图文字区域在暗底合成后的有效发光量应显著高于未校准基线。
            bg_rgb = (0x24 / 255.0, 0x28 / 255.0, 0x3B / 255.0)
            base_gain = _rgba_effective_luminance_gain(
                base_img, bg_rgb, exclude_boxes=[plain_box, form_box]
            )
            dark_gain = _rgba_effective_luminance_gain(
                dark_img, bg_rgb, exclude_boxes=[plain_box, form_box]
            )
            assert base_gain > 0.0
            assert dark_gain > base_gain * 1.20
    finally:
        await session_baseline.close()
        await session_dark.close()
        await session_light.close()


@pytest.mark.asyncio(loop_scope="module")
async def test_dark_background_lazy_rasterize_matches_initial_frame_luminance_and_keeps_hidden_notes(
    tmp_path: Path,
    native_render_worker: RenderWorkerProcess,
) -> None:
    """暗底下延迟单页 rasterize（内存切片与导出 PDF 两种路径）与首帧像素完全一致，且 opacity:0 隐藏注释可正常提取。"""
    source = (
        "<html><body>"
        '<p>第一页正文带隐藏注释入口<a href="#note-op0">[1]</a></p>'
        '<aside id="note-op0" style="opacity: 0;">这是零透明度隐藏注释正文。</aside>'
        '<p style="break-before: page;">第二页延迟栅格化正文内容甲乙丙丁戊己庚辛。</p>'
        "</body></html>"
    )
    prepared = prepare_document(source)
    spec = PageRenderSpec(
        width=360, height=320, font_size=18, foreground="#c0caf5", background="#24283b"
    )

    session_eager = RenderSession(tmp_path / "eager", worker=native_render_worker)
    session_lazy = RenderSession(tmp_path / "lazy", worker=native_render_worker)
    try:
        assert (
            await session_eager.paginate(
                prepared, spec=spec, stylesheet="", images={}, initial_pages=[0, 1]
            )
            == 2
        )
        assert (
            await session_lazy.paginate(
                prepared, spec=spec, stylesheet="", images={}, initial_pages=[0]
            )
            == 2
        )

        # opacity: 0 隐藏语义保留，注释仍被提取为可交互弹窗。
        assert session_lazy.page_map is not None
        popup_notes = [a for a in session_lazy.page_map.annotations if a.kind == "popup"]
        assert len(popup_notes) == 1
        assert popup_notes[0].text == "这是零透明度隐藏注释正文。"

        eager_page1_bytes = (await session_eager.page(1)).read_bytes()
        # 路径 1：延迟单页走内存中已排版文档切片 rasterize_cached_page。
        assert not session_lazy.has_pdf
        lazy_cached_bytes = (await session_lazy.page(1)).read_bytes()
        with (
            Image.open(await session_eager.page(1)) as eager_img,
            Image.open(await session_lazy.page(1)) as cached_img,
        ):
            assert cached_img.tobytes() == eager_img.tobytes()

        # 路径 2：导出 chapter.pdf 后删除第 1 页位图，再走 PDF 文件延迟 rasterize。
        await session_lazy.export_pdf()
        session_lazy.page_path(1).unlink()
        assert not session_lazy.page_path(1).exists()
        await session_lazy.page(1)
        with (
            Image.open(await session_eager.page(1)) as eager_img,
            Image.open(await session_lazy.page(1)) as pdf_img,
        ):
            assert pdf_img.tobytes() == eager_img.tobytes()
        assert eager_page1_bytes and lazy_cached_bytes
    finally:
        await session_eager.close()
        await session_lazy.close()


@pytest.mark.asyncio(loop_scope="module")
async def test_pagination_allows_single_line_orphans_and_widows_without_large_bottom_gap(
    tmp_path: Path,
    native_render_worker: RenderWorkerProcess,
) -> None:
    """分页不应因默认或原书的 orphans/widows>=2 把整段短段落推至下一页而在页底留下多行大空白。"""
    p1 = "甲" * 280
    p2 = "乙" * 100
    source = f"<html><body><p>{p1}</p><p>{p2}</p></body></html>"
    # 同时模拟原书样式表显式声明 orphans/widows: 2 的常见 EPUB 场景。
    stylesheet = "p { orphans: 2; widows: 2; }"
    prepared = prepare_document(source)
    p2_first_anchor = prepared.anchor_from_source(source.index("乙"))

    height = 615
    margin_y = 24
    font_size = 28.8
    line_height = 1.8
    line_px = font_size * line_height

    # 同步覆盖默认无衬线字体（本机常见 PingFang SC，1.4em 字盒）与回退无衬线字体（macOS CI 常见 1.0em 字盒），
    # 避免页底留白断言耦合特定字体的 Pango 逻辑字盒高度。
    installed = _installed_font_families()
    font_cases: list[tuple[str, str | None]] = [("default", None)]
    compact_fallback = next(
        (name for name in ("Hiragino Sans GB", "Heiti SC", "STHeiti") if name in installed),
        None,
    )
    if compact_fallback is not None:
        font_cases.append((compact_fallback, f'"{compact_fallback}"'))

    for index, (label, font_family) in enumerate(font_cases):
        spec_kwargs: dict[str, object] = {}
        if font_family is not None:
            spec_kwargs["font_family"] = font_family
        session = RenderSession(tmp_path / f"orphans_{index}", worker=native_render_worker)
        try:
            count = await session.paginate(
                prepared,
                spec=PageRenderSpec(
                    width=1248,
                    height=height,
                    font_size=font_size,
                    line_height=line_height,
                    letter_spacing_scale=0.0,
                    margin_x=32,
                    margin_y=margin_y,
                    **spec_kwargs,  # type: ignore[arg-type]
                ),
                stylesheet=stylesheet,
                images={},
            )
            assert count == 2, label
            assert session.page_map is not None
            assert session.page_map.locate(p2_first_anchor) == 0, label
            page0_lines = session.page_map.visible_lines(0, 0, height)
            page1_lines = session.page_map.visible_lines(1, 0, height)
            assert len(page0_lines) == 9, label
            assert len(page1_lines) == 1, label
            # WeasyPrint 布局树中 TextBox.position_y 对齐 LineBox.position_y，整段行距差（line_px - TextBox.height）
            # 位于字盒下方；按末行行盒底边（line.top + line_px）度量页底剩余空间，可跨字体严格验证不足一整行。
            last_line_box_bottom = max(line.top for line in page0_lines) + line_px
            line_box_bottom_gap = (height - margin_y) - last_line_box_bottom
            assert 0 <= line_box_bottom_gap < line_px, f"{label}: gap={line_box_bottom_gap}"
        finally:
            await session.close()
