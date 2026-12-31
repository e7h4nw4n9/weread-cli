"""原书排版样式规范化统一入口、四类语义备选族、字重/透明度规整与 5.5:1 批注自适应单元测试。"""

import re
import xml.etree.ElementTree as ET

import pytest
import tinycss2  # type: ignore[import-untyped]
from tinycss2.color3 import parse_color  # type: ignore[import-untyped]

from weread_cli.rendering.book_style import (
    normalize_book_document,
    normalize_inline_style,
    normalize_stylesheet,
)
from weread_cli.rendering.color_contrast import composite_over_background, contrast_ratio

_DEFAULT_BODY_CHAIN = "'PingFang SC', 'Hiragino Sans GB', 'Heiti SC'"


@pytest.mark.parametrize(
    ("raw_family", "expected_family"),
    [
        (
            '"汉仪楷体", "ETrump KaiTi", "方正仿宋", "FZFSJW--GB1-0"',
            f"'Kaiti SC', 'STKaiti', 'STFangsong', 'Songti SC', {_DEFAULT_BODY_CHAIN}, serif",
        ),
        (
            '"TimesNewRoman", "kaiti", "DK-KAITI"',
            f"'Kaiti SC', 'STKaiti', 'Songti SC', {_DEFAULT_BODY_CHAIN}, serif",
        ),
        (
            '"TimesNewRoman", "fangsong", "DK-FANGSONG"',
            f"'STFangsong', 'Songti SC', {_DEFAULT_BODY_CHAIN}, serif",
        ),
        ('"kt"', f"'Kaiti SC', 'STKaiti', 'Songti SC', {_DEFAULT_BODY_CHAIN}, serif"),
        ('"fs"', f"'STFangsong', 'Songti SC', {_DEFAULT_BODY_CHAIN}, serif"),
        (
            '"汉仪书宋二简", serif',
            f"'Songti SC', 'STSong', {_DEFAULT_BODY_CHAIN}, serif",
        ),
        (
            '"SimSun", "STSong", serif',
            f"'Songti SC', 'STSong', {_DEFAULT_BODY_CHAIN}, serif",
        ),
        (
            '"Source Han Serif SC"',
            f"'Songti SC', 'STSong', {_DEFAULT_BODY_CHAIN}, serif",
        ),
        (
            '"Hiragino Mincho ProN"',
            f"'Songti SC', 'STSong', {_DEFAULT_BODY_CHAIN}, serif",
        ),
        ("serif", f"'Songti SC', 'STSong', {_DEFAULT_BODY_CHAIN}, serif"),
        ('"Menlo", monospace', f"'Menlo', {_DEFAULT_BODY_CHAIN}, monospace"),
        ('"Courier New", monospace', f"'Menlo', {_DEFAULT_BODY_CHAIN}, monospace"),
        ("inherit", "inherit"),
        ("initial", "initial"),
        ("unset", "unset"),
    ],
)
def test_normalize_stylesheet_maps_four_semantic_font_families(
    raw_family: str, expected_family: str
) -> None:
    """原书仅映射楷体/仿宋/宋体/等宽四类备选族，无 Verdana 前置并统一兜底当前正文字体，全局关键字原样透传。"""
    css = f".sample {{ font-family: {raw_family} !important; font-weight: bold; }}"
    normalized = normalize_stylesheet(css)
    assert f"font-family: {expected_family}" in normalized
    assert "Verdana" not in normalized
    assert "!important" not in normalized
    assert "font-weight: bold" in normalized


@pytest.mark.parametrize(
    "raw_family",
    [
        '"汉仪旗黑50S", "HYQiHei-50s"',
        '"DK-XIHEITI", "方正兰亭刊黑_GBK"',
        '"FZ-BYFANGKAN"',
        '"汉仪旗黑50S", "HYQiHei-50s", serif',
        '"TimesNewRoman", serif',
        '"方正兰亭黑", sans-serif',
        "sans-serif",
    ],
)
def test_normalize_stylesheet_strips_unrecognized_and_trailing_serif_commercial_fonts(
    raw_family: str,
) -> None:
    """未识别商业字体及未知商业字体尾随通用 serif 声明应直接剥离以继承正文默认无衬线字体。"""
    normalized = normalize_stylesheet(
        f".body {{ font-family: {raw_family} !important; text-indent: 2em; }}"
    )
    assert "font-family" not in normalized
    assert "text-indent: 2em" in normalized


def test_normalize_stylesheet_propagates_custom_body_font_into_all_four_fallbacks() -> None:
    """自定义正文字体应透传为楷体、仿宋、宋体与等宽四类备选族的最终中文兜底，不硬编码默认字体。"""
    custom_font = "'Noto Serif CJK SC', serif"
    css = """
    .kt { font-family: "汉仪楷体"; }
    .fs { font-family: "DK-FANGSONG"; }
    .st { font-family: "方正书宋"; }
    .code { font-family: monospace; }
    """
    normalized = normalize_stylesheet(css, fallback_font_family=custom_font)
    assert (
        ".kt { font-family: 'Kaiti SC', 'STKaiti', 'Songti SC', 'Noto Serif CJK SC', serif; }"
        in normalized
    )
    assert ".fs { font-family: 'STFangsong', 'Songti SC', 'Noto Serif CJK SC', serif; }" in (
        normalized
    )
    assert ".st { font-family: 'Songti SC', 'STSong', 'Noto Serif CJK SC', serif; }" in normalized
    assert ".code { font-family: 'Menlo', 'Noto Serif CJK SC', monospace; }" in normalized
    assert "PingFang SC" not in normalized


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


@pytest.mark.parametrize(
    ("raw_weight", "expected_weight"),
    [
        ("100", "400"),
        ("200", "400"),
        ("300 !important", "400"),
        ("350", "400"),
        ("lighter", "normal"),
        ("lighter !important", "normal"),
        ("400", "400"),
        ("500", "500"),
        ("700 !important", "700"),
        ("bold", "bold"),
        ("bolder", "bolder"),
        ("normal", "normal"),
        ("inherit", "inherit"),
    ],
)
def test_normalize_clamps_thin_font_weights_and_preserves_regular_and_bold(
    raw_weight: str, expected_weight: str
) -> None:
    """原书样式中 <400 或 lighter 的细字重应钳制为正常字重，常规与加粗字重保持原样。"""
    normalized_css = normalize_stylesheet(f".txt {{ font-weight: {raw_weight}; }}")
    assert f"font-weight: {expected_weight}" in normalized_css
    assert "!important" not in normalized_css

    normalized_inline = normalize_inline_style(f"font-weight: {raw_weight};")
    assert normalized_inline == f"font-weight: {expected_weight}"


@pytest.mark.parametrize("translucent", ["0.5", "0.75 !important", "0.99", "50%", "0.01"])
def test_normalize_strips_translucent_opacity(translucent: str) -> None:
    """原书 0 < opacity < 1 半透明声明在样式表与内联样式中均应直接剥离。"""
    normalized_css = normalize_stylesheet(f".fade {{ opacity: {translucent}; text-indent: 2em; }}")
    assert "opacity" not in normalized_css
    assert "text-indent: 2em" in normalized_css

    normalized_inline = normalize_inline_style(f"opacity: {translucent}; font-weight: bold;")
    assert "opacity" not in normalized_inline
    assert "font-weight: bold" in normalized_inline


@pytest.mark.parametrize("preserved", ["0", "0.0", "0%", "0 !important", "1", "100%", "inherit"])
def test_normalize_preserves_zero_and_opaque_opacity(preserved: str) -> None:
    """opacity: 0 隐藏语义与 >= 1 / inherit 声明应保留，不影响可交互注释提取。"""
    normalized_css = normalize_stylesheet(f".hidden {{ opacity: {preserved}; }}")
    assert f"opacity: {preserved}" in normalized_css

    normalized_inline = normalize_inline_style(f"opacity: {preserved};")
    assert f"opacity: {preserved}" in normalized_inline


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
    """内联样式与 font 简写应拆解并规范化楷体/字号、钳制细字重、剥离未识别商业字体与行距。"""
    inline = 'font: italic lighter 0.8em/1.2 "汉仪楷体", serif; color: #268E47; break-before: page'
    normalized = normalize_inline_style(inline)
    assert "font-style: italic" in normalized
    assert "font-weight: normal" in normalized
    assert "font-size: 0.8em" in normalized
    assert (
        f"font-family: 'Kaiti SC', 'STKaiti', 'Songti SC', {_DEFAULT_BODY_CHAIN}, serif"
        in normalized
    )
    assert "Verdana" not in normalized
    assert "line-height" not in normalized
    assert "color: #268E47" in normalized
    assert "break-before: page" in normalized

    thin_commercial = normalize_inline_style('font: 300 1em/1.4 "汉仪旗黑50S", "HYQiHei-50s"')
    assert "font-weight: 400" in thin_commercial
    assert "font-size: 1em" in thin_commercial
    assert "font-family" not in thin_commercial
    assert "line-height" not in thin_commercial

    bold_commercial = normalize_inline_style('font: 700 1em/1.4 "汉仪旗黑50S", serif')
    assert "font-weight: 700" in bold_commercial
    assert "font-size: 1em" in bold_commercial
    assert "font-family" not in bold_commercial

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
        ("#000000", "#268E47"),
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
    """提供终端 background 时，低对比度有彩色在样式表与内联 style 中均被调整至 >= 5.5:1 并去 !important。"""
    bg_rgb, _ = _parse_srgb_and_alpha(background)

    normalized_css = normalize_stylesheet(
        f".note {{ color: {raw_color} !important; }}", background=background
    )
    assert "!important" not in normalized_css
    css_color = _extract_css_color(normalized_css)
    css_rgb, css_alpha = _parse_srgb_and_alpha(css_color)
    assert contrast_ratio(composite_over_background(css_rgb, css_alpha, bg_rgb), bg_rgb) >= 5.5

    normalized_inline = normalize_inline_style(
        f"color: {raw_color} !important; font-weight: bold", background=background
    )
    assert "!important" not in normalized_inline
    assert "font-weight: bold" in normalized_inline
    assert _extract_css_color(normalized_inline) == css_color


def test_normalize_with_background_preserves_compliant_colors_and_keeps_achromatic_stripping() -> (
    None
):
    """带 background 时已达 5.5:1 标准的彩色原样保留，无彩色依旧先剥离，inherit/currentColor 与非法背景安全处理。"""
    assert "color: #4caf50" in normalize_stylesheet(
        ".ok { color: #4caf50 !important; }", background="#000000"
    )
    assert "color: #963993" in normalize_inline_style("color: #963993", background="#ffffff")

    assert "color:" not in normalize_stylesheet(".body { color: #2b2c2e; }", background="#24283b")
    assert "color:" not in normalize_inline_style("color: #f5f5f5;", background="#ffffff")
    assert "color: inherit" in normalize_stylesheet(".a { color: inherit; }", background="#24283b")
    assert "color: currentColor" in normalize_inline_style(
        "color: currentColor", background="#24283b"
    )

    for invalid_bg in ("", "not-a-color", "transparent", "rgba(0, 0, 0, 0)"):
        assert "color: #963993" in normalize_stylesheet(
            ".note { color: #963993; }", background=invalid_bg
        )


def test_normalize_book_document_unifies_lang_dom_svg_skip_external_css_and_ua_reset() -> None:
    """统一入口应补齐 lang='zh-CN'、规范化 <style>/内联/外部样式表、跳过 <svg> 子树并返回链接/高亮重置样式。"""
    root = ET.fromstring(
        "<html><head><style>"
        '.commercial { font-family: "汉仪旗黑50S", serif; font-weight: 300; opacity: 0.6; }'
        '.kaiti { font-family: "汉仪楷体"; color: #268E47; }'
        "</style></head><body>"
        '<p style="opacity: 0.7; font-weight: lighter; color: #333333;">正文</p>'
        '<aside id="hidden" style="opacity: 0;">隐藏注释</aside>'
        '<svg style="color: #222222; opacity: 0.5;"><text style="font-weight: 200; opacity: 0.4;">图</text></svg>'
        "</body></html>"
    )
    root.append(ET.Comment("xml comment"))
    external_css = '.code { font-family: "Menlo", monospace; color: #963993; }'

    styles = normalize_book_document(
        root,
        external_css,
        background="#24283b",
        font_family="'Hiragino Sans GB', sans-serif",
    )

    assert root.get("lang") == "zh-CN"
    assert ":link" in styles.ua_reset_stylesheet and "mark" in styles.ua_reset_stylesheet
    assert "color: inherit" in styles.ua_reset_stylesheet
    assert "font-family: 'Menlo', 'Hiragino Sans GB', monospace" in styles.book_stylesheet
    ext_color = _extract_css_color(styles.book_stylesheet)
    ext_rgb, ext_alpha = _parse_srgb_and_alpha(ext_color)
    bg_rgb, _ = _parse_srgb_and_alpha("#24283b")
    assert contrast_ratio(composite_over_background(ext_rgb, ext_alpha, bg_rgb), bg_rgb) >= 5.5

    style_node = root.find("./head/style")
    assert style_node is not None and style_node.text is not None
    assert "汉仪旗黑" not in style_node.text
    assert "font-weight: 400" in style_node.text
    assert "opacity" not in style_node.text
    assert "font-family: 'Kaiti SC', 'STKaiti', 'Songti SC', 'Hiragino Sans GB', serif" in (
        style_node.text
    )

    p_node = root.find("./body/p")
    assert p_node is not None
    assert p_node.get("style") == "font-weight: normal"

    aside_node = root.find("./body/aside")
    assert aside_node is not None
    assert aside_node.get("style") == "opacity: 0"

    svg_node = root.find("./body/svg")
    svg_text = root.find("./body/svg/text")
    assert svg_node is not None and svg_node.get("style") == "color: #222222; opacity: 0.5;"
    assert svg_text is not None and svg_text.get("style") == "font-weight: 200; opacity: 0.4;"


def test_normalize_book_document_preserves_explicit_lang_attribute() -> None:
    """文档已显式声明非空 lang 或 xml:lang 属性时不覆写，仅在缺失或空白时补齐 zh-CN。"""
    explicit = ET.fromstring('<html lang="zh-TW"><body><p>繁體</p></body></html>')
    normalize_book_document(explicit, "")
    assert explicit.get("lang") == "zh-TW"

    blank_lang = ET.fromstring('<html lang="   "><body><p>空白语言</p></body></html>')
    normalize_book_document(blank_lang, "")
    assert blank_lang.get("lang") == "zh-CN"

    xml_lang = ET.fromstring(
        '<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="en"><body><p>English</p></body></html>'
    )
    normalize_book_document(xml_lang, "")
    assert xml_lang.get("lang") is None
