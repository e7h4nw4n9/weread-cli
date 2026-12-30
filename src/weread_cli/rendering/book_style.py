"""原书排版样式规范化深模块：统一处理中文语言补齐、DOM/外部 CSS 样式遍历、四类语义备选字体族、字重/透明度规整与 5.5:1 批注色自适应。"""

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

import tinycss2  # type: ignore[import-untyped]
from tinycss2.color3 import parse_color  # type: ignore[import-untyped]

from weread_cli.core.config import DEFAULT_FONT_FAMILY
from weread_cli.rendering.color_contrast import adapt_color_for_background, format_adapted_color

_XML_LANG_ATTR = "{http://www.w3.org/XML/1998/namespace}lang"
# 重置 WeasyPrint UA 对链接与 mark 的默认蓝/黑色，避免未声明颜色的正文在深色终端失真。
UA_COLOR_RESET_STYLESHEET = ":link, mark { color: inherit; }"

_KAITI_KEYWORDS = ("楷", "kaiti", "kaishu", "xiukai", "xingkai", "jinkai")
_KAITI_ALIASES = frozenset({"kt", "xk"})
_FANGSONG_KEYWORDS = ("仿宋", "fangsong", "fzfs")
_FANGSONG_ALIASES = frozenset({"fs"})
_SONGTI_KEYWORDS = (
    "宋",
    "明体",
    "明朝",
    "song",
    "simsun",
    "mingti",
    "mingliu",
    "mincho",
    "fzss",
    "fzbys",
    "fzbs",
    "notoserif",
    "sourcehanserif",
)
_SONGTI_ALIASES = frozenset({"st", "ss", "bs"})
_MONOSPACE_KEYWORDS = ("monospace", "menlo", "monaco", "courier", "consolas", "sfmono")
_GENERIC_FONT_FAMILIES = frozenset(
    {
        "serif",
        "sans-serif",
        "monospace",
        "cursive",
        "fantasy",
        "system-ui",
        "ui-serif",
        "ui-sans-serif",
        "ui-monospace",
        "ui-rounded",
    }
)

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
_FONT_WEIGHT_PRESERVED_KEYWORDS = frozenset(
    {"normal", "bold", "bolder", "inherit", "initial", "unset"}
)


@dataclass(frozen=True)
class NormalizedBookStyles:
    """原书排版样式规范化产物，包含默认链接/标记重置样式表与规范化后的外部样式表。"""

    ua_reset_stylesheet: str
    book_stylesheet: str


def _quote_font_name(name: str) -> str:
    """将字体族名 name 规范包裹引号，保留既有合法字面形式。"""
    cleaned = name.strip().strip("\"'")
    if "'" in cleaned:
        return f'"{cleaned}"'
    return f"'{cleaned}'"


def _extract_body_fallback_names(fallback_font_family: str) -> list[str]:
    """从生效正文字体声明 fallback_font_family 中提取具体字体族名并过滤通用字体族关键字。"""
    if not fallback_font_family.strip():
        return []
    tokens = tinycss2.parse_component_value_list(fallback_font_family)
    names: list[str] = []
    seen: set[str] = set()
    for raw_name in _split_family_names(tokens):
        cleaned = raw_name.strip().strip("\"'")
        lowered = cleaned.casefold()
        if not cleaned or lowered in _GENERIC_FONT_FAMILIES or lowered in seen:
            continue
        seen.add(lowered)
        names.append(_quote_font_name(cleaned))
    return names


def _append_unique_fonts(target: list[str], candidates: Iterable[str]) -> None:
    """按忽略引号与大小写的规则向 target 顺序追加不重复的字体项。"""
    existing = {item.strip().strip("\"'").casefold() for item in target}
    for candidate in candidates:
        key = candidate.strip().strip("\"'").casefold()
        if key and key not in existing:
            existing.add(key)
            target.append(candidate)


def _normalize_font_weight_value(token: Any) -> str | None:
    """规整单个 font-weight token：将 <400 或 lighter 钳制为正常字重，保留常规与加粗字重。"""
    if token.type == "ident":
        keyword = str(token.lower_value)
        if keyword == "lighter":
            return "normal"
        if keyword in _FONT_WEIGHT_PRESERVED_KEYWORDS:
            return keyword
        return None
    if token.type == "number":
        value = float(token.value)
        if 1.0 <= value <= 1000.0:
            if value < 400.0:
                return "400"
            if token.is_integer:
                return str(token.int_value)
            return f"{value:g}"
    return None


def _normalize_font_weight_tokens(tokens: Iterable[Any]) -> str | None:
    """规范化 font-weight 声明的 token 列表；无法识别时返回 None。"""
    meaningful = [token for token in tokens if token.type not in ("whitespace", "comment")]
    if len(meaningful) != 1:
        return None
    return _normalize_font_weight_value(meaningful[0])


def _normalize_opacity_declaration(node: Any) -> str | None:
    """规范化 opacity 声明：剥离 0 < opacity < 1 半透明值，保留 opacity: 0 隐藏语义及 >= 1 / 全局关键字。"""
    meaningful = [token for token in node.value if token.type not in ("whitespace", "comment")]
    if len(meaningful) == 1:
        token = meaningful[0]
        if token.type == "number":
            value = float(token.value)
            if 0.0 < value < 1.0:
                return None
        elif token.type == "percentage":
            value = float(token.value) / 100.0
            if 0.0 < value < 1.0:
                return None
    raw_value = tinycss2.serialize(node.value).strip()
    if not raw_value:
        return None
    important = " !important" if node.important else ""
    return f"{node.name}: {raw_value}{important}"


def _expand_font_shorthand(
    tokens: list[Any], *, fallback_font_family: str = DEFAULT_FONT_FAMILY
) -> list[str]:
    """拆解 CSS font 简写 tokens 为规范化后的独立声明，钳制细字重、剥离未识别字体并丢弃 line-height。"""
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
        # 裸数字为数值字重（如 300/400/700），位于 font-size 之前。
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
                normalized_weight = _normalize_font_weight_value(token)
                if normalized_weight is not None:
                    declarations.append(f"font-weight: {normalized_weight}")
        elif token.type == "number":
            normalized_weight = _normalize_font_weight_value(token)
            if normalized_weight is not None:
                declarations.append(f"font-weight: {normalized_weight}")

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
    """将单个字体名归类为 kaiti、fangsong、songti 或 monospace；其他（含单独 serif）返回 None。"""
    cleaned = name.strip().strip("\"'").casefold()
    if not cleaned:
        return None
    compact = re.sub(r"[\s_-]+", "", cleaned)
    if compact in _KAITI_ALIASES or any(keyword in compact for keyword in _KAITI_KEYWORDS):
        return "kaiti"
    if compact in _FANGSONG_ALIASES or any(keyword in compact for keyword in _FANGSONG_KEYWORDS):
        return "fangsong"
    if compact in _SONGTI_ALIASES or any(keyword in compact for keyword in _SONGTI_KEYWORDS):
        return "songti"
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


def _normalize_font_family_tokens(
    tokens: Iterable[Any], *, fallback_font_family: str = DEFAULT_FONT_FAMILY
) -> str | None:
    """按声明优先级仅映射楷体、仿宋、宋体/明体与等宽四类备选族，其余（含商业字体尾随 serif）返回 None 以剥离。"""
    names = _split_family_names(tokens)
    categories: list[str] = []
    for name in names:
        category = _classify_family_name(name)
        if category is not None and category not in categories:
            categories.append(category)

    # 宋体防误判规则：仅当声明列表仅含通用 serif（无前置未知商业字体名）时，才归类为宋体备选族。
    if not categories:
        cleaned_names = [
            name.strip().strip("\"'").casefold() for name in names if name.strip().strip("\"'")
        ]
        if cleaned_names and all(item == "serif" for item in cleaned_names):
            categories = ["songti"]
        else:
            return None

    body_fallbacks = _extract_body_fallback_names(fallback_font_family)
    if categories[0] == "monospace":
        resolved = ["'Menlo'"]
        _append_unique_fonts(resolved, body_fallbacks)
        resolved.append("monospace")
        return ", ".join(resolved)

    resolved = []
    for category in categories:
        if category == "kaiti":
            _append_unique_fonts(resolved, ("'Kaiti SC'", "'STKaiti'"))
        elif category == "fangsong":
            _append_unique_fonts(resolved, ("'STFangsong'",))
        elif category == "songti":
            _append_unique_fonts(resolved, ("'Songti SC'", "'STSong'"))
    # 楷体/仿宋缺字族时先以 Songti SC 与无衬线正文保持衬线区分，再统一回落当前生效正文字体。
    if "songti" not in categories:
        _append_unique_fonts(resolved, ("'Songti SC'",))
    _append_unique_fonts(resolved, body_fallbacks)
    resolved.append("serif")
    return ", ".join(resolved)


def _normalize_font_family_declaration(
    tokens: list[Any], *, fallback_font_family: str = DEFAULT_FONT_FAMILY
) -> str | None:
    """将 font-family 的 tokens 规整为声明字符串；透传全局关键字，未命中四类备选族时直接剥离。"""
    value = tinycss2.serialize(tokens).strip()
    if not value:
        return None
    if value.casefold() in _PASSTHROUGH_KEYWORDS:
        return f"font-family: {value}"
    mapped = _normalize_font_family_tokens(tokens, fallback_font_family=fallback_font_family)
    if mapped is not None:
        return f"font-family: {mapped}"
    return None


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
        elif name == "font-weight":
            weighted = _normalize_font_weight_tokens(node.value)
            if weighted is not None:
                output.append(f"font-weight: {weighted}")
        elif name == "opacity":
            opacity_decl = _normalize_opacity_declaration(node)
            if opacity_decl is not None:
                output.append(opacity_decl)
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


def _ensure_document_chinese_lang(root: Any) -> None:
    """当文档根节点 root 未声明非空 lang 或 xml:lang 属性时，自动补设 lang='zh-CN' 防止通用族落入日文字形。"""
    if not isinstance(getattr(root, "tag", None), str):
        return
    raw_lang = root.get("lang")
    raw_xml_lang = root.get(_XML_LANG_ATTR)
    has_lang = isinstance(raw_lang, str) and bool(raw_lang.strip())
    has_xml_lang = isinstance(raw_xml_lang, str) and bool(raw_xml_lang.strip())
    if not has_lang and not has_xml_lang:
        root.set("lang", "zh-CN")


def _normalize_document_tree(
    element: Any,
    *,
    background_rgb: tuple[float, float, float] | None = None,
    fallback_font_family: str = DEFAULT_FONT_FAMILY,
) -> None:
    """递归规范化排版输入节点 element 内的 <style> 与内联 style，严格跳过 SVG 子树与非元素节点。"""
    # XML 注释等非元素节点的 tag 不是字符串；XHTML 节点可能携带 {namespace} 前缀。
    tag = element.tag.rsplit("}", 1)[-1].lower() if isinstance(element.tag, str) else ""
    if tag == "svg":
        return
    if tag == "style" and element.text:
        rules = tinycss2.parse_stylesheet(element.text, skip_comments=True, skip_whitespace=True)
        element.text = _serialize_rules(
            rules,
            background_rgb=background_rgb,
            fallback_font_family=fallback_font_family,
        )
    raw_style = element.get("style")
    if raw_style is not None:
        declarations = tinycss2.parse_declaration_list(
            raw_style, skip_comments=True, skip_whitespace=True
        )
        normalized = _normalize_declarations(
            declarations,
            background_rgb=background_rgb,
            fallback_font_family=fallback_font_family,
        )
        if normalized:
            element.set("style", normalized)
        else:
            element.attrib.pop("style", None)
    for child in element:
        _normalize_document_tree(
            child, background_rgb=background_rgb, fallback_font_family=fallback_font_family
        )


def normalize_stylesheet(
    css: str,
    *,
    background: str | None = None,
    fallback_font_family: str = DEFAULT_FONT_FAMILY,
) -> str:
    """规范化原书样式表中的字体、字号、字重、透明度与批注颜色规则，按 background 自适应有彩色并透传 fallback_font_family。"""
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
    """规范化元素内联 style 属性中的字体、字号、字重、透明度与文字颜色声明，按 background 自适应并透传 fallback_font_family。"""
    if not style.strip():
        return ""
    background_rgb = _parse_background_rgb(background)
    declarations = tinycss2.parse_declaration_list(style, skip_comments=True, skip_whitespace=True)
    return _normalize_declarations(
        declarations, background_rgb=background_rgb, fallback_font_family=fallback_font_family
    )


def normalize_book_document(
    root: Any,
    stylesheet: str = "",
    *,
    background: str | None = None,
    font_family: str = DEFAULT_FONT_FAMILY,
) -> NormalizedBookStyles:
    """原书排版样式规范化统一入口：补齐中文语言属性、递归规范化文档树样式（跳过 SVG）、规范化外部样式表并输出默认链接/高亮重置样式。"""
    _ensure_document_chinese_lang(root)
    background_rgb = _parse_background_rgb(background)
    _normalize_document_tree(
        root,
        background_rgb=background_rgb,
        fallback_font_family=font_family,
    )
    book_stylesheet = (
        _serialize_rules(
            tinycss2.parse_stylesheet(stylesheet, skip_comments=True, skip_whitespace=True),
            background_rgb=background_rgb,
            fallback_font_family=font_family,
        )
        if stylesheet.strip()
        else ""
    )
    return NormalizedBookStyles(
        ua_reset_stylesheet=UA_COLOR_RESET_STYLESHEET,
        book_stylesheet=book_stylesheet,
    )
