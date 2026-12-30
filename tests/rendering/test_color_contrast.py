"""WCAG 2.1 对比度与 OKLCH 感知色彩自适应模块单元测试。"""

import math

import pytest

from weread_cli.rendering.color_contrast import (
    TARGET_ANNOTATION_CONTRAST,
    adapt_color_for_background,
    composite_over_background,
    contrast_ratio,
    format_adapted_color,
    gamut_map_oklch,
    parse_background_rgb,
    relative_luminance,
    srgb_to_oklch,
)


def _hex_to_rgb(hex_color: str) -> tuple[float, float, float]:
    """将 #rrggbb 十六进制色值转换为 0.0–1.0 浮点 sRGB 元组。"""
    cleaned = hex_color.lstrip("#")
    return (
        int(cleaned[0:2], 16) / 255.0,
        int(cleaned[2:4], 16) / 255.0,
        int(cleaned[4:6], 16) / 255.0,
    )


def _hue_diff_degrees(first: float, second: float) -> float:
    """计算两个弧度色相角之间的最小夹角（单位：度）。"""
    diff = abs(math.degrees(first - second)) % 360.0
    return min(diff, 360.0 - diff)


def test_wcag_relative_luminance_and_contrast_ratio_benchmarks() -> None:
    """WCAG 2.1 相对亮度与对比度基准值：黑白 21:1、同色 1:1、已知色对精确匹配。"""
    assert relative_luminance((0.0, 0.0, 0.0)) == pytest.approx(0.0, abs=1e-9)
    assert relative_luminance((1.0, 1.0, 1.0)) == pytest.approx(1.0, abs=1e-9)
    assert contrast_ratio((1.0, 1.0, 1.0), (0.0, 0.0, 0.0)) == pytest.approx(21.0, abs=1e-6)
    assert contrast_ratio((0.0, 0.0, 0.0), (1.0, 1.0, 1.0)) == pytest.approx(21.0, abs=1e-6)
    assert contrast_ratio((0.5, 0.2, 0.8), (0.5, 0.2, 0.8)) == pytest.approx(1.0, abs=1e-9)
    # 已知对照：《资治通鉴》胡注绿 #268E47 与章校紫 #963993 在 Tokyo Night #24283b 上对比度。
    tokyo_night = _hex_to_rgb("#24283b")
    assert contrast_ratio(_hex_to_rgb("#268E47"), tokyo_night) == pytest.approx(3.50, abs=0.02)
    assert contrast_ratio(_hex_to_rgb("#963993"), tokyo_night) == pytest.approx(2.29, abs=0.02)


@pytest.mark.parametrize(
    ("bg_hex", "fg_hex"),
    [
        ("#24283b", "#268E47"),
        ("#24283b", "#963993"),
        ("#24283b", "#1a3c7c"),
        ("#24283b", "#8b0000"),
        ("#24283b", "#6e2c00"),
        ("#000000", "#268E47"),
        ("#000000", "#1a3c7c"),
        ("#000000", "#8b0000"),
        ("#002b36", "#268E47"),
        ("#002b36", "#963993"),
        ("#ffffff", "#f0e040"),
        ("#ffffff", "#7fd8f0"),
        ("#fdf6e3", "#f0e040"),
        ("#fdf6e3", "#7fd8f0"),
    ],
)
def test_adapt_color_meets_target_contrast_and_preserves_oklch_hue(
    bg_hex: str, fg_hex: str
) -> None:
    """深浅终端背景下，低对比度批注色调整后的 8-bit 最终色严格 >= 5.5:1 且保持 OKLCH 色相角。"""
    bg = _hex_to_rgb(bg_hex)
    fg = _hex_to_rgb(fg_hex)
    assert pytest.approx(5.5) == TARGET_ANNOTATION_CONTRAST
    assert contrast_ratio(fg, bg) < 5.5

    adapted = adapt_color_for_background(*fg, 1.0, bg)
    assert adapted is not None
    rgb_8bit, alpha = adapted
    assert alpha == 1.0
    final_rgb = (rgb_8bit[0] / 255.0, rgb_8bit[1] / 255.0, rgb_8bit[2] / 255.0)
    assert contrast_ratio(final_rgb, bg) >= 5.5

    _, _, orig_hue = srgb_to_oklch(fg)
    _, new_chroma, new_hue = srgb_to_oklch(final_rgb)
    assert new_chroma > 0.02
    # 8-bit 量化在边界处可能产生极小离散误差，但色相绝不跨色系漂移。
    assert _hue_diff_degrees(orig_hue, new_hue) < 3.0


def test_adapt_color_returns_none_when_contrast_already_meets_target() -> None:
    """原对比度已达 5.5:1 标准时返回 None，不改写原始批注色。"""
    # 纯黑背景下 #4caf50 对比度约 7.72:1；白底背景下 #963993 对比度约 6.32:1。
    assert adapt_color_for_background(*_hex_to_rgb("#4caf50"), 1.0, _hex_to_rgb("#000000")) is None
    assert adapt_color_for_background(*_hex_to_rgb("#963993"), 1.0, _hex_to_rgb("#ffffff")) is None


def test_adapt_color_handles_translucent_colors_by_preserving_alpha_first_then_minimally_raising() -> (
    None
):
    """半透明有彩色优先保持原 alpha 仅调亮度；极限亮度仍不达标时最小幅度提升 alpha 且保持色相。"""
    bg = _hex_to_rgb("#24283b")
    fg = _hex_to_rgb("#268E47")
    _, _, orig_hue = srgb_to_oklch(fg)

    # alpha=0.8 时仅调亮度即可达标，应保持 alpha=0.8 不变。
    mild = adapt_color_for_background(*fg, 0.8, bg)
    assert mild is not None
    mild_rgb, mild_alpha = mild
    assert mild_alpha == pytest.approx(0.8)
    mild_composited = composite_over_background(
        (mild_rgb[0] / 255.0, mild_rgb[1] / 255.0, mild_rgb[2] / 255.0), mild_alpha, bg
    )
    assert contrast_ratio(mild_composited, bg) >= TARGET_ANNOTATION_CONTRAST
    assert format_adapted_color(mild_rgb, mild_alpha).startswith("rgba(")

    # 高精度 alpha（>3 位小数）在序列化为 3 位小数后仍严格不跌破 4.5:1。
    precise = adapt_color_for_background(*fg, 0.8004, bg)
    assert precise is not None
    precise_rgb, precise_alpha = precise
    assert precise_alpha == pytest.approx(0.8)
    precise_composited = composite_over_background(
        (precise_rgb[0] / 255.0, precise_rgb[1] / 255.0, precise_rgb[2] / 255.0),
        round(precise_alpha, 3),
        bg,
    )
    assert contrast_ratio(precise_composited, bg) >= TARGET_ANNOTATION_CONTRAST

    # alpha=0.3 时即便纯白合成后对比度也不足 4.5:1，应最小幅度提升 alpha 并保留绿色色相而非坍缩为纯白。
    faint = adapt_color_for_background(*fg, 0.3, bg)
    assert faint is not None
    faint_rgb, faint_alpha = faint
    assert 0.3 < faint_alpha <= 1.0
    faint_srgb = (faint_rgb[0] / 255.0, faint_rgb[1] / 255.0, faint_rgb[2] / 255.0)
    faint_composited = composite_over_background(faint_srgb, faint_alpha, bg)
    assert contrast_ratio(faint_composited, bg) >= TARGET_ANNOTATION_CONTRAST
    _, faint_chroma, faint_hue = srgb_to_oklch(faint_srgb)
    assert faint_chroma > 0.05
    assert _hue_diff_degrees(orig_hue, faint_hue) < 3.0


def test_adapt_color_degrades_gracefully_for_impossible_custom_target() -> None:
    """中灰背景搭配物理不可达的超高目标对比度时，优雅返回可达最高对比度色且不抛错。"""
    mid_gray = _hex_to_rgb("#808080")
    fg = _hex_to_rgb("#268E47")
    adapted = adapt_color_for_background(*fg, 0.5, mid_gray, target_contrast=15.0)
    assert adapted is not None
    rgb_8bit, alpha = adapted
    assert alpha == 1.0
    assert rgb_8bit in ((0, 0, 0), (255, 255, 255))
    assert format_adapted_color(rgb_8bit, alpha) in ("#000000", "#ffffff")


def test_gamut_map_oklch_clamps_to_valid_srgb_unit_cube() -> None:
    """超出 sRGB 色域的高饱和 OKLCH 坐标经色域映射后应严格落入 [0, 1] 区间。"""
    mapped = gamut_map_oklch(0.7, 0.4, 2.5)
    assert all(0.0 <= channel <= 1.0 for channel in mapped)
    assert gamut_map_oklch(0.0, 0.2, 1.0) == (0.0, 0.0, 0.0)
    assert gamut_map_oklch(1.0, 0.2, 1.0) == (1.0, 1.0, 1.0)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("#000", (0.0, 0.0, 0.0)),
        ("#fff", (1.0, 1.0, 1.0)),
        ("  #24283b  ", (0x24 / 255.0, 0x28 / 255.0, 0x3B / 255.0)),
        ("rgb(36, 40, 59)", (36 / 255.0, 40 / 255.0, 59 / 255.0)),
        ("rgba(36, 40, 59, 0.5)", (36 / 255.0, 40 / 255.0, 59 / 255.0)),
        ("white", (1.0, 1.0, 1.0)),
        (None, None),
        ("", None),
        ("   ", None),
        ("transparent", None),
        ("rgba(0, 0, 0, 0)", None),
        ("not-a-color", None),
        ("#fff #000", None),
    ],
)
def test_parse_background_rgb_supports_hex_fast_path_and_css_colors(
    raw: str | None, expected: tuple[float, float, float] | None
) -> None:
    """共享背景色解析支持 #rgb/#rrggbb 快速路径与 CSS 颜色语法，缺省、全透明或无效值返回 None。"""
    parsed = parse_background_rgb(raw)
    if expected is None:
        assert parsed is None
    else:
        assert parsed == pytest.approx(expected, abs=1e-6)
