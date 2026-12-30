"""原书 CSS 字体与字号规范化单元测试。"""

import re

import pytest
import tinycss2  # type: ignore[import-untyped]
from tinycss2.color3 import parse_color  # type: ignore[import-untyped]

from weread_cli.core.config import DEFAULT_FONT_FAMILY
from weread_cli.rendering.book_style import normalize_inline_style, normalize_stylesheet
from weread_cli.rendering.color_contrast import (
    TARGET_ANNOTATION_CONTRAST,
    composite_over_background,
    contrast_ratio,
)

_DEFAULT_FALLBACK = f"'Verdana', {DEFAULT_FONT_FAMILY}"


@pytest.mark.parametrize(
    ("raw_family", "expected_family"),
    [
        ('"汉仪旗黑50S", "HYQiHei-50s"', f'"汉仪旗黑50S", "HYQiHei-50s", {_DEFAULT_FALLBACK}'),
        (
            '"汉仪楷体", "ETrump KaiTi", "方正仿宋", "FZFSJW--GB1-0"',
            "'Verdana', 'Kaiti SC', 'STKaiti', 'STFangsong', 'Songti SC', serif",
        ),
        (
            '"TimesNewRoman", "kaiti", "DK-KAITI"',
            "'Verdana', 'Kaiti SC', 'STKaiti', 'Songti SC', serif",
        ),
        (
            '"TimesNewRoman", "fangsong", "DK-FANGSONG"',
            "'Verdana', 'STFangsong', 'Songti SC', serif",
        ),
        (
            '"DK-XIHEITI", "方正兰亭刊黑_GBK"',
            f'"DK-XIHEITI", "方正兰亭刊黑_GBK", {_DEFAULT_FALLBACK}',
        ),
        ('"kt"', "'Verdana', 'Kaiti SC', 'STKaiti', 'Songti SC', serif"),
        ('"fs"', "'Verdana', 'STFangsong', 'Songti SC', serif"),
        ('"FZ-BYFANGKAN"', f'"FZ-BYFANGKAN", {_DEFAULT_FALLBACK}'),
        ('"Menlo", monospace', "'Menlo', 'Songti SC', monospace"),
        ("inherit", "inherit"),
        ("initial", "initial"),
        ("unset", "unset"),
    ],
)
def test_normalize_stylesheet_maps_book_font_families(
    raw_family: str, expected_family: str
) -> None:
    """原书仅楷体/仿宋/等宽字体被映射（楷体/仿宋前置 Verdana），其余字体声明追加本机兜底链并移除 !important，全局关键字原样透传。"""
    css = f".sample {{ font-family: {raw_family} !important; font-weight: bold; }}"
    normalized = normalize_stylesheet(css)
    assert f"font-family: {expected_family}" in normalized
    assert "!important" not in normalized
    assert "font-weight: bold" in normalized


@pytest.mark.parametrize(
    ("raw_size", "expected_size"),
    [
        ("0.8em", "0.8em"),
        ("0.8em !important", "0.8em"),
        ("1.5em", "1.5em"),
        ("1.2rem", "1.2rem"),
        ("80%", "0.8em"),
        ("16px", "1em"),
        ("20px", "1.25em"),
        ("12pt", "1em"),
        ("smaller", "0.85em"),
        ("larger", "1.2em"),
        ("0.3em", "0.75em"),
        ("8px", "0.75em"),
        ("3em", "1.8em"),
        ("48px", "1.8em"),
        ("inherit", "inherit"),
    ],
)
def test_normalize_stylesheet_normalizes_and_clamps_font_sizes(
    raw_size: str, expected_size: str
) -> None:
    """原书相对与绝对字号应归一为受钳制相对字号，并移除 !important。"""
    normalized = normalize_stylesheet(f".note {{ font-size: {raw_size}; }}")
    assert f"font-size: {expected_size}" in normalized
    assert "!important" not in normalized


def test_normalize_stylesheet_strips_line_height_and_invalid_font_size() -> None:
    """原书 line-height 与无法解析的 font-size 应被移除，@media 嵌套与隐藏规则保持不变。"""
    css = """
    @media screen {
        .note { font-size: calc(1em + 2px); line-height: 1.2em; text-indent: 2em; }
    }
    .wr-simplified { display: none !important; }
    """
    normalized = normalize_stylesheet(css)
    assert "line-height" not in normalized
    assert "font-size" not in normalized
    assert "text-indent: 2em" in normalized
    assert "@media screen" in normalized
    assert "display: none !important" in normalized


def test_normalize_inline_style_and_font_shorthand() -> None:
    """内联样式与 font 简写应拆解并规范化楷体/字号，保留非楷体/仿宋原字体并移除行距。"""
    inline = 'font: italic bold 0.8em/1.2 "汉仪楷体", serif; color: #268E47; break-before: page'
    normalized = normalize_inline_style(inline)
    assert "font-style: italic" in normalized
    assert "font-weight: bold" in normalized
    assert "font-size: 0.8em" in normalized
    assert "font-family: 'Verdana', 'Kaiti SC', 'STKaiti', 'Songti SC', serif" in normalized
    assert "line-height" not in normalized
    assert "color: #268E47" in normalized
    assert "break-before: page" in normalized

    plain = normalize_inline_style('font: 700 1em/1.4 "汉仪旗黑50S", "HYQiHei-50s"')
    assert "font-weight: 700" in plain
    assert "font-size: 1em" in plain
    assert f'font-family: "汉仪旗黑50S", "HYQiHei-50s", {_DEFAULT_FALLBACK}' in plain
    assert "line-height" not in plain
    assert normalize_inline_style("line-height: 1.4;") == ""
    assert normalize_inline_style("   ") == ""
    assert normalize_stylesheet("   ") == ""


@pytest.mark.parametrize("invalid_size", ["0px", "-1em", "0%"])
def test_normalize_stylesheet_drops_non_positive_font_sizes(invalid_size: str) -> None:
    """零或负数字号声明应被丢弃，避免产生不可见文字。"""
    normalized = normalize_stylesheet(f".bad {{ font-size: {invalid_size}; font-weight: bold; }}")
    assert "font-size" not in normalized
    assert "font-weight: bold" in normalized


def test_normalize_strips_letter_spacing_in_stylesheet_and_inline_style() -> None:
    """原书样式表与内联 style 中的 letter-spacing 均应被剥离，不阻断用户字间距设置。"""
    css = "p { letter-spacing: 0px !important; text-indent: 2em; }"
    normalized_css = normalize_stylesheet(css)
    assert "letter-spacing" not in normalized_css
    assert "text-indent: 2em" in normalized_css

    normalized_inline = normalize_inline_style("letter-spacing: 0.1em; font-weight: bold;")
    assert "letter-spacing" not in normalized_inline
    assert "font-weight: bold" in normalized_inline
    assert normalize_inline_style("letter-spacing: 0 !important;") == ""


@pytest.mark.parametrize(
    "raw_color",
    [
        "#268E47",
        "#963993",
        "#c00",
        "rgb(38, 142, 71)",
        "rgba(38, 142, 71, 0.85)",
        "hsl(140, 58%, 35%)",
        "hsla(302, 45%, 41%, 0.9)",
        "red",
        "purple",
        "inherit",
        "currentColor",
    ],
)
def test_normalize_preserves_chromatic_and_inherited_colors_without_important(
    raw_color: str,
) -> None:
    """样式表与内联样式中的有彩色及 inherit/currentColor 应原样保留并移除 !important。"""
    normalized_css = normalize_stylesheet(f".note {{ color: {raw_color} !important; }}")
    assert f"color: {raw_color}" in normalized_css
    assert "!important" not in normalized_css

    normalized_inline = normalize_inline_style(f"color: {raw_color} !important; font-weight: bold")
    assert f"color: {raw_color}" in normalized_inline
    assert "!important" not in normalized_inline
    assert "font-weight: bold" in normalized_inline


@pytest.mark.parametrize(
    "raw_color",
    [
        "#000",
        "#000000",
        "#fff",
        "#ffffff",
        "#333333",
        "#2b2c2e",
        "#f7f5f2",
        "rgb(30, 30, 30)",
        "rgb(245, 243, 240)",
        "rgba(38, 142, 71, 0)",
        "hsl(0, 0%, 20%)",
        "black",
        "white",
        "gray",
        "grey",
        "darkgray",
        "transparent",
        "initial",
        "unset",
        "var(--body-color)",
    ],
)
def test_normalize_strips_achromatic_transparent_and_reset_colors(raw_color: str) -> None:
    """黑/白/灰/近灰无彩色、透明色、重置关键字及无法解析的 color 声明应被剥离。"""
    normalized_css = normalize_stylesheet(
        f".body {{ color: {raw_color} !important; text-indent: 2em; }}"
    )
    assert "color:" not in normalized_css
    assert "text-indent: 2em" in normalized_css

    normalized_inline = normalize_inline_style(f"color: {raw_color}; font-weight: bold")
    assert "color:" not in normalized_inline
    assert "font-weight: bold" in normalized_inline
    assert normalize_inline_style(f"color: {raw_color} !important;") == ""


def _extract_css_color(css_text: str) -> str:
    """从规范化后的 CSS 声明片段中提取 color 属性值。"""
    match = re.search(r"color:\s*([^;\}]+)", css_text)
    assert match is not None, css_text
    return match.group(1).strip()


def _parse_srgb_and_alpha(color_value: str) -> tuple[tuple[float, float, float], float]:
    """用 tinycss2 解析 CSS 颜色字符串，返回 (sRGB 浮点元组, alpha)。"""
    tokens = tinycss2.parse_component_value_list(color_value)
    meaningful = [token for token in tokens if token.type not in ("whitespace", "comment")]
    assert len(meaningful) == 1
    parsed = parse_color(meaningful[0])
    assert parsed is not None and not isinstance(parsed, str)
    return (float(parsed.red), float(parsed.green), float(parsed.blue)), float(parsed.alpha)


@pytest.mark.parametrize(
    ("background", "raw_color"),
    [
        ("#24283b", "#268E47"),
        ("#24283b", "#963993"),
        ("#24283b", "rgb(38, 142, 71)"),
        ("#24283b", "rgba(38, 142, 71, 0.8)"),
        ("#24283b", "hsl(302, 45%, 41%)"),
        ("#24283b", "hsla(302, 45%, 41%, 0.4)"),
        ("#24283b", "purple"),
        ("#ffffff", "#f0e040"),
        ("#ffffff", "#7fd8f0"),
    ],
)
def test_normalize_adapts_low_contrast_chromatic_colors_for_background(
    background: str, raw_color: str
) -> None:
    """提供终端 background 时，低对比度有彩色在样式表与内联 style 中均被调整至 >= 4.5:1 并去 !important。"""
    bg_rgb, _ = _parse_srgb_and_alpha(background)

    normalized_css = normalize_stylesheet(
        f".note {{ color: {raw_color} !important; }}", background=background
    )
    assert "!important" not in normalized_css
    css_color = _extract_css_color(normalized_css)
    css_rgb, css_alpha = _parse_srgb_and_alpha(css_color)
    assert (
        contrast_ratio(composite_over_background(css_rgb, css_alpha, bg_rgb), bg_rgb)
        >= TARGET_ANNOTATION_CONTRAST
    )

    normalized_inline = normalize_inline_style(
        f"color: {raw_color} !important; font-weight: bold", background=background
    )
    assert "!important" not in normalized_inline
    assert "font-weight: bold" in normalized_inline
    assert _extract_css_color(normalized_inline) == css_color


def test_normalize_with_background_preserves_compliant_colors_and_keeps_achromatic_stripping() -> (
    None
):
    """带 background 时已达标有彩色原样保留，无彩色依旧先剥离，inherit/currentColor 与非法背景安全处理。"""
    # 对比度已达标时严格保留原 CSS token。
    assert "color: #268E47" in normalize_stylesheet(
        ".ok { color: #268E47 !important; }", background="#000000"
    )
    assert "color: #963993" in normalize_inline_style("color: #963993", background="#ffffff")

    # 无彩色在任何背景下依然被剥离回落终端前景色；inherit/currentColor 原样透传。
    assert "color:" not in normalize_stylesheet(".body { color: #2b2c2e; }", background="#24283b")
    assert "color:" not in normalize_inline_style("color: #f5f5f5;", background="#ffffff")
    assert "color: inherit" in normalize_stylesheet(".a { color: inherit; }", background="#24283b")
    assert "color: currentColor" in normalize_inline_style(
        "color: currentColor", background="#24283b"
    )

    # 空串、非法背景或透明背景降级为不调色，保留原始有彩色。
    for invalid_bg in ("", "not-a-color", "transparent", "rgba(0, 0, 0, 0)"):
        assert "color: #963993" in normalize_stylesheet(
            ".note { color: #963993; }", background=invalid_bg
        )
