"""基于 tinycss2 规范化原书 CSS 中的字体族、字号与批注文字颜色、剥离原书行距与字间距，保留语义区分并确保本机可控排版。"""

import re
from collections.abc import Iterable
from typing import Any

import tinycss2  # type: ignore[import-untyped]
from tinycss2.color3 import parse_color  # type: ignore[import-untyped]

from weread_cli.core.config import DEFAULT_FONT_FAMILY
from weread_cli.rendering.color_contrast import adapt_color_for_background, format_adapted_color

_KAITI_KEYWORDS = ("楷", "kaiti", "kaishu", "xiukai", "xingkai", "jinkai")
_KAITI_ALIASES = frozenset({"kt", "xk"})
_FANGSONG_KEYWORDS = ("仿宋", "fangsong", "fzfs")
_FANGSONG_ALIASES = frozenset({"fs"})
_MONOSPACE_KEYWORDS = ("monospace", "menlo", "monaco", "courier", "consolas")

MIN_RELATIVE_FONT_SIZE = 0.75
MAX_RELATIVE_FONT_SIZE = 1.8
BASE_PIXEL_FONT_SIZE = 16.0
BASE_POINT_FONT_SIZE = 12.0
# RGB 通道极差（0.0–1.0）不超过该阈值视为无彩色（覆盖黑白灰及微偏冷暖纸面灰），剥离以继承终端前景色。
ACHROMATIC_CHROMA_THRESHOLD = 0.08

_FONT_SIZE_KEYWORDS = {
    "xx-small": "0.75em",
    "x-small": "0.75em",
    "small": "0.85em",
    "smaller": "0.85em",
    "medium": "1em",
    "large": "1.2em",
    "larger": "1.2em",
    "x-large": "1.5em",
    "xx-large": "1.8em",
}
_PASSTHROUGH_KEYWORDS = frozenset({"inherit", "initial", "unset"})
_COLOR_PASSTHROUGH_KEYWORDS = frozenset({"inherit", "currentcolor"})
_COLOR_STRIP_KEYWORDS = frozenset({"initial", "unset", "transparent"})
_FONT_STYLE_KEYWORDS = frozenset({"italic", "oblique"})
_FONT_WEIGHT_KEYWORDS = frozenset({"bold", "bolder", "lighter"})


def _expand_font_shorthand(
    tokens: list[Any], *, fallback_font_family: str = DEFAULT_FONT_FAMILY
) -> list[str]:
    """拆解 CSS font 简写 tokens 为规范化后的独立声明，并丢弃其中的 line-height。"""
    meaningful = [
        (raw_index, token)
        for raw_index, token in enumerate(tokens)
        if token.type not in ("whitespace", "comment")
    ]
    size_index = -1
    normalized_size: str | None = None
    for index, (_, token) in enumerate(meaningful):
        # 仅在找到 font-size 之前跳过 font-style / font-weight / font-variant 修饰词。
        if token.type == "ident" and token.lower_value in (
            "normal",
            "small-caps",
            *_FONT_STYLE_KEYWORDS,
            *_FONT_WEIGHT_KEYWORDS,
        ):
            continue
        # 裸数字为数值字重（如 400/700），位于 font-size 之前。
        if token.type == "number":
            continue
        candidate = _normalize_font_size_tokens([token])
        if candidate is not None:
            size_index = index
            normalized_size = candidate
            break
    if size_index < 0 or normalized_size is None:
        return []

    declarations: list[str] = []
    for _, token in meaningful[:size_index]:
        if token.type == "ident":
            keyword = str(token.lower_value)
            if keyword in _FONT_STYLE_KEYWORDS:
                declarations.append(f"font-style: {keyword}")
            elif keyword == "small-caps":
                declarations.append("font-variant: small-caps")
            elif keyword in _FONT_WEIGHT_KEYWORDS:
                declarations.append(f"font-weight: {keyword}")
        elif token.type == "number" and token.is_integer and 100 <= token.int_value <= 900:
            declarations.append(f"font-weight: {token.int_value}")

    declarations.append(f"font-size: {normalized_size}")
    family_start = size_index + 1
    # CSS font 简写中紧跟在字号后的 "/ <line-height>" 整体跳过，由 body 统一继承用户行距。
    if (
        family_start < len(meaningful)
        and meaningful[family_start][1].type == "literal"
        and meaningful[family_start][1].value == "/"
    ):
        family_start += 2
    if family_start < len(meaningful):
        declaration = _normalize_font_family_declaration(
            tokens[meaningful[family_start][0] :],
            fallback_font_family=fallback_font_family,
        )
        if declaration is not None:
            declarations.append(declaration)
    return declarations


def _format_relative_size(value: float, unit: str = "em") -> str:
    """将相对字号倍数 value 钳制到可读范围并附带 unit。"""
    clamped = max(MIN_RELATIVE_FONT_SIZE, min(MAX_RELATIVE_FONT_SIZE, value))
    return f"{clamped:.4g}{unit}"


def _normalize_font_size_tokens(tokens: Iterable[Any]) -> str | None:
    """将 font-size token 列表归一为受钳制相对字号；无法识别时返回 None。"""
    meaningful = [token for token in tokens if token.type not in ("whitespace", "comment")]
    if len(meaningful) != 1:
        return None
    token = meaningful[0]
    if token.type == "dimension":
        if token.value <= 0:
            return None
        unit = token.lower_unit
        if unit in ("em", "rem"):
            return _format_relative_size(float(token.value), unit)
        if unit == "px":
            return _format_relative_size(float(token.value) / BASE_PIXEL_FONT_SIZE)
        if unit == "pt":
            return _format_relative_size(float(token.value) / BASE_POINT_FONT_SIZE)
        return None
    if token.type == "percentage":
        if token.value <= 0:
            return None
        return _format_relative_size(float(token.value) / 100.0)
    if token.type == "ident":
        keyword = str(token.lower_value)
        if keyword in _PASSTHROUGH_KEYWORDS:
            return keyword
        return _FONT_SIZE_KEYWORDS.get(keyword)
    return None


def _classify_family_name(name: str) -> str | None:
    """将单个字体名归类为 kaiti、fangsong 或 monospace；其他返回 None。"""
    cleaned = name.strip().strip("\"'").casefold()
    if not cleaned:
        return None
    compact = re.sub(r"[\s_-]+", "", cleaned)
    if compact in _KAITI_ALIASES or any(keyword in compact for keyword in _KAITI_KEYWORDS):
        return "kaiti"
    if compact in _FANGSONG_ALIASES or any(keyword in compact for keyword in _FANGSONG_KEYWORDS):
        return "fangsong"
    if any(keyword in compact for keyword in _MONOSPACE_KEYWORDS):
        return "monospace"
    return None


def _split_family_names(tokens: Iterable[Any]) -> list[str]:
    """把 font-family 的 CSS token 列表按逗号拆分为字体名列表。"""
    names: list[str] = []
    current: list[str] = []
    for token in tokens:
        if token.type == "literal" and token.value == ",":
            joined = "".join(current).strip()
            if joined:
                names.append(joined)
            current = []
        elif token.type == "string":
            current.append(token.value)
        elif token.type in ("ident", "whitespace"):
            current.append(token.value if token.type == "ident" else " ")
    joined = "".join(current).strip()
    if joined:
        names.append(joined)
    return names


def _normalize_font_family_tokens(tokens: Iterable[Any]) -> str | None:
    """按 tokens 声明优先级仅映射楷体、仿宋与等宽字体，其余返回 None 以保留原声明。"""
    categories: list[str] = []
    for name in _split_family_names(tokens):
        category = _classify_family_name(name)
        if category is not None and category not in categories:
            categories.append(category)

    if not categories:
        return None
    if categories[0] == "monospace":
        return "'Menlo', 'Songti SC', monospace"

    # 前置 Verdana 保持批注内英文与数字清晰宽大，中文字形落入楷体/仿宋并以 Songti SC 兜底。
    resolved: list[str] = ["'Verdana'"]
    for category in categories:
        if category == "kaiti":
            resolved.extend(("'Kaiti SC'", "'STKaiti'"))
        elif category == "fangsong":
            resolved.append("'STFangsong'")
    resolved.extend(("'Songti SC'", "serif"))
    return ", ".join(resolved)


def _normalize_font_family_declaration(
    tokens: list[Any], *, fallback_font_family: str = DEFAULT_FONT_FAMILY
) -> str | None:
    """将 font-family 的 tokens 规整为声明字符串；未命中映射时保留原字体列表并追加本机兜底链。"""
    mapped = _normalize_font_family_tokens(tokens)
    if mapped is not None:
        return f"font-family: {mapped}"
    value = tinycss2.serialize(tokens).strip()
    if not value:
        return None
    if value.casefold() in _PASSTHROUGH_KEYWORDS:
        return f"font-family: {value}"
    fallback = fallback_font_family.strip()
    if fallback:
        if "verdana" not in fallback.casefold():
            fallback = f"'Verdana', {fallback}"
        if fallback.casefold() not in value.casefold():
            value = f"{value}, {fallback}"
    return f"font-family: {value}"


def _parse_background_rgb(background: str | None) -> tuple[float, float, float] | None:
    """将终端背景色字符串 background 解析为 0.0–1.0 sRGB 元组；无效或全透明返回 None。"""
    if background is None or not background.strip():
        return None
    tokens = tinycss2.parse_component_value_list(background)
    meaningful = [token for token in tokens if token.type not in ("whitespace", "comment")]
    if len(meaningful) != 1:
        return None
    parsed = parse_color(meaningful[0])
    if parsed is None or isinstance(parsed, str) or float(parsed.alpha) <= 0.0:
        return None
    return (float(parsed.red), float(parsed.green), float(parsed.blue))


def _normalize_color_tokens(
    tokens: list[Any], *, background_rgb: tuple[float, float, float] | None = None
) -> str | None:
    """规范化 color 声明的 tokens：透传 inherit/currentColor，剥离无彩色与透明/重置值，按 background_rgb 按需自适应有彩色。"""
    meaningful = [token for token in tokens if token.type not in ("whitespace", "comment")]
    if len(meaningful) != 1:
        return None
    token = meaningful[0]
    if token.type == "ident":
        keyword = str(token.lower_value)
        if keyword in _COLOR_PASSTHROUGH_KEYWORDS:
            return str(tinycss2.serialize([token]).strip())
        if keyword in _COLOR_STRIP_KEYWORDS:
            return None
    parsed = parse_color(token)
    if parsed is None or isinstance(parsed, str):
        return None
    if float(parsed.alpha) <= 0.0:
        return None
    chroma = max(parsed.red, parsed.green, parsed.blue) - min(parsed.red, parsed.green, parsed.blue)
    if float(chroma) <= ACHROMATIC_CHROMA_THRESHOLD:
        return None
    if background_rgb is not None:
        adapted = adapt_color_for_background(
            float(parsed.red),
            float(parsed.green),
            float(parsed.blue),
            float(parsed.alpha),
            background_rgb,
        )
        if adapted is not None:
            rgb_8bit, adapted_alpha = adapted
            return format_adapted_color(rgb_8bit, adapted_alpha)
    return str(tinycss2.serialize(tokens).strip())


def _normalize_declarations(
    declarations: list[Any],
    *,
    background_rgb: tuple[float, float, float] | None = None,
    fallback_font_family: str = DEFAULT_FONT_FAMILY,
) -> str:
    """规范化 CSS declarations 列表，保留无关声明并按 background_rgb 与 fallback_font_family 重写目标排版属性。"""
    output: list[str] = []
    for node in declarations:
        if node.type != "declaration":
            continue
        name = node.lower_name
        if name in ("line-height", "letter-spacing"):
            continue
        if name == "color":
            normalized_color = _normalize_color_tokens(
                list(node.value), background_rgb=background_rgb
            )
            if normalized_color is not None:
                output.append(f"color: {normalized_color}")
        elif name == "font-family":
            declaration = _normalize_font_family_declaration(
                list(node.value), fallback_font_family=fallback_font_family
            )
            if declaration is not None:
                output.append(declaration)
        elif name == "font-size":
            sized = _normalize_font_size_tokens(node.value)
            if sized is not None:
                output.append(f"font-size: {sized}")
        elif name == "font":
            output.extend(
                _expand_font_shorthand(list(node.value), fallback_font_family=fallback_font_family)
            )
        else:
            value = tinycss2.serialize(node.value).strip()
            important = " !important" if node.important else ""
            output.append(f"{node.name}: {value}{important}")
    return "; ".join(output)


def _serialize_rules(
    rules: list[Any],
    *,
    background_rgb: tuple[float, float, float] | None = None,
    fallback_font_family: str = DEFAULT_FONT_FAMILY,
) -> str:
    """递归规范化 CSS 规则列表并按 background_rgb 与 fallback_font_family 序列化输出。"""
    chunks: list[str] = []
    for rule in rules:
        if rule.type == "qualified-rule":
            prelude = tinycss2.serialize(rule.prelude).strip()
            declarations = tinycss2.parse_declaration_list(
                rule.content, skip_comments=True, skip_whitespace=True
            )
            body = _normalize_declarations(
                declarations,
                background_rgb=background_rgb,
                fallback_font_family=fallback_font_family,
            )
            if prelude and body:
                chunks.append(f"{prelude} {{ {body}; }}")
        elif rule.type == "at-rule":
            lower = rule.lower_at_keyword
            if lower in ("media", "supports") and rule.content is not None:
                prelude = tinycss2.serialize(rule.prelude).strip()
                nested = tinycss2.parse_rule_list(
                    rule.content, skip_comments=True, skip_whitespace=True
                )
                inner = _serialize_rules(
                    nested,
                    background_rgb=background_rgb,
                    fallback_font_family=fallback_font_family,
                )
                if inner:
                    chunks.append(f"@{rule.at_keyword} {prelude} {{\n{inner}\n}}")
            else:
                chunks.append(tinycss2.serialize([rule]).strip())
    return "\n".join(chunks)


def normalize_stylesheet(
    css: str,
    *,
    background: str | None = None,
    fallback_font_family: str = DEFAULT_FONT_FAMILY,
) -> str:
    """规范化原书样式表中的字体、字号与批注颜色规则，按终端 background 自适应低对比度有彩色并追加可控字体兜底。"""
    if not css.strip():
        return ""
    background_rgb = _parse_background_rgb(background)
    rules = tinycss2.parse_stylesheet(css, skip_comments=True, skip_whitespace=True)
    return _serialize_rules(
        rules, background_rgb=background_rgb, fallback_font_family=fallback_font_family
    )


def normalize_inline_style(
    style: str,
    *,
    background: str | None = None,
    fallback_font_family: str = DEFAULT_FONT_FAMILY,
) -> str:
    """规范化元素内联 style 属性中的字体、字号与文字颜色声明，按终端 background 自适应低对比度有彩色并追加可控字体兜底。"""
    if not style.strip():
        return ""
    background_rgb = _parse_background_rgb(background)
    declarations = tinycss2.parse_declaration_list(style, skip_comments=True, skip_whitespace=True)
    return _normalize_declarations(
        declarations, background_rgb=background_rgb, fallback_font_family=fallback_font_family
    )
