"""确定性内存分页布局引擎，仅依赖标准库 HTMLParser，不引入 WeasyPrint/Pango/PDFium。"""

import re
import unicodedata
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urljoin

from weread_cli.core.positions import LAYOUT_WHITESPACE
from weread_cli.reading.document import is_footnote_marker, lazy_image_source
from weread_cli.reading.source_positions import HTML_VOID_ELEMENTS
from weread_cli.rendering.letter_spacing import (
    DEFAULT_LETTER_SPACING_SCALE,
    effective_letter_spacing,
)
from weread_cli.rendering.page_layout import spread_pages_for_index

BASE_URL = "https://weread.invalid/"
_MARGIN_X = 32.0
_MARGIN_Y = 24.0
_HIDDEN_TAGS = frozenset({"head", "script", "style"})
_BLOCK_TAGS = frozenset(
    {
        "p",
        "div",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "li",
        "blockquote",
        "section",
        "article",
        "aside",
        "pre",
        "hr",
        "tr",
        "table",
        "ul",
        "ol",
        "figure",
        "figcaption",
    }
)
_CSS_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_CSS_RULE_RE = re.compile(r"([^{}]+)\{([^{}]*)\}")
_OPACITY_ZERO_RE = re.compile(r"(?:^|;)opacity:0(?:\.0+)?(?:;|$)")


def _resource_url(reference: str) -> str:
    """将图片引用 reference 规范为与原生排版一致的绝对 URI，不发起任何网络访问。"""
    return quote(urljoin(BASE_URL, reference), safe="/:?#[]@!$&'()*+,;=~%")


def _compact_style(style: str | None) -> str:
    """将内联样式字符串 style 压缩为小写无空白形式，便于匹配显式隐藏或分页规则。"""
    return "".join((style or "").lower().split())


def _extract_hidden_selectors(
    css_text: str,
) -> tuple[frozenset[str], frozenset[str], frozenset[str]]:
    """从样式表 css_text 提取声明为隐藏的简单标签/类/ID 选择器。"""
    hidden_tags: set[str] = set()
    hidden_classes: set[str] = set()
    hidden_ids: set[str] = set()
    cleaned = _CSS_COMMENT_RE.sub("", css_text)
    for selector_group, body in _CSS_RULE_RE.findall(cleaned):
        compact = _compact_style(body)
        if not (
            "display:none" in compact
            or "visibility:hidden" in compact
            or _OPACITY_ZERO_RE.search(compact)
        ):
            continue
        for raw_selector in selector_group.split(","):
            selector = raw_selector.strip().lower()
            if not selector or any(ch in selector for ch in " >+~[:"):
                continue
            if selector.startswith("#") and len(selector) > 1:
                hidden_ids.add(selector[1:])
            elif selector.startswith(".") and len(selector) > 1:
                hidden_classes.add(selector[1:])
            elif selector.replace("-", "").isalnum():
                hidden_tags.add(selector)
    return frozenset(hidden_tags), frozenset(hidden_classes), frozenset(hidden_ids)


def _is_inline_hidden(attrs: dict[str, str]) -> bool:
    """判断节点属性 attrs 是否显式设置了 display:none、visibility:hidden 或 opacity:0。"""
    style = _compact_style(attrs.get("style"))
    return (
        "display:none" in style
        or "visibility:hidden" in style
        or bool(_OPACITY_ZERO_RE.search(style))
    )


def _has_break_before(attrs: dict[str, str]) -> bool:
    """判断节点属性 attrs 是否声明了前置强制分页样式。"""
    style = _compact_style(attrs.get("style"))
    return "break-before:page" in style or "page-break-before:always" in style


def _has_break_after(attrs: dict[str, str]) -> bool:
    """判断节点属性 attrs 是否声明了后置强制分页样式。"""
    style = _compact_style(attrs.get("style"))
    return "break-after:page" in style or "page-break-after:always" in style


def _preserves_whitespace(tag: str, attrs: dict[str, str]) -> bool:
    """判断节点是否保留空白与换行（pre 标签或 white-space: pre/pre-wrap）。"""
    if tag == "pre":
        return True
    style = _compact_style(attrs.get("style"))
    return "white-space:pre" in style or "white-space:break-spaces" in style


def _normalize_note_text(text: str) -> str:
    """清理注释纯文本中的首尾及多余空白行，保留段落换行。"""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return "\n".join(lines)


@dataclass
class _Node:
    """轻量 HTML 树节点，仅用于内存确定性排版与注释提取。"""

    tag: str
    attrs: dict[str, str] = field(default_factory=dict)
    children: list["_Node | str"] = field(default_factory=list)

    def iter_elements(self) -> list["_Node"]:
        """按文档前序返回子树中的所有元素节点（含自身）。"""
        result: list[_Node] = [self]
        for child in self.children:
            if isinstance(child, _Node):
                result.extend(child.iter_elements())
        return result

    def iter_text(self) -> str:
        """收集子树中的全部纯文本内容。"""
        parts: list[str] = []
        for child in self.children:
            if isinstance(child, str):
                parts.append(child)
            else:
                parts.append(child.iter_text())
        return "".join(parts)


class _TreeBuilder(HTMLParser):
    """使用标准库 HTMLParser 将排版输入解析为轻量元素树，不引入原生排版依赖。"""

    def __init__(self) -> None:
        """初始化根节点与元素栈。"""
        super().__init__(convert_charrefs=True)
        self.root = _Node("document")
        self._stack: list[_Node] = [self.root]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """压入普通元素节点，void 元素不留在栈顶。"""
        lowered = tag.lower()
        node = _Node(lowered, {key.lower(): (value or "") for key, value in attrs})
        self._stack[-1].children.append(node)
        if lowered not in HTML_VOID_ELEMENTS:
            self._stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """插入自闭合元素节点，不入栈。"""
        lowered = tag.lower()
        node = _Node(lowered, {key.lower(): (value or "") for key, value in attrs})
        self._stack[-1].children.append(node)

    def handle_endtag(self, tag: str) -> None:
        """弹出最近的匹配标签，容忍原书 HTML 轻微不闭合。"""
        lowered = tag.lower()
        for index in range(len(self._stack) - 1, 0, -1):
            if self._stack[index].tag == lowered:
                del self._stack[index:]
                return

    def handle_data(self, data: str) -> None:
        """追加文本节点到当前栈顶元素。"""
        if data:
            self._stack[-1].children.append(data)


def _parse_html_tree(source: str) -> _Node:
    """将 HTML 源串 source 解析为轻量节点树。"""
    builder = _TreeBuilder()
    builder.feed(source)
    builder.close()
    return builder.root


def _prepare_annotation_candidates(root: _Node) -> dict[str, dict[str, str]]:
    """参照原生排版规则预处理脚注标记与章内/跨章链接，返回可交互注释候选映射。"""
    candidates: dict[str, dict[str, str]] = {}
    targets_by_id: dict[str, _Node] = {}
    all_elements = root.iter_elements()

    for element in all_elements:
        element_id = element.attrs.get("id")
        if element_id and element_id not in targets_by_id:
            targets_by_id[element_id] = element
        if element.tag == "a":
            anchor_name = element.attrs.get("name")
            if anchor_name and anchor_name not in targets_by_id:
                targets_by_id[anchor_name] = element

    for element in all_elements:
        if element.tag == "img" and is_footnote_marker(element.attrs):
            note_text = _normalize_note_text(element.attrs.get("alt") or "")
            element.attrs["data-weread-fake-footnote"] = "1"
            if note_text:
                annotation_id = f"a{len(candidates)}"
                element.attrs["data-weread-annotation-id"] = annotation_id
                candidates[annotation_id] = {"kind": "popup", "text": note_text}

    for element in all_elements:
        if element.tag != "a":
            continue
        href = (element.attrs.get("href") or "").strip()
        if not href:
            continue
        lowered = href.lower()
        if lowered.startswith(("http://", "https://", "mailto:", "javascript:")):
            continue
        if "#" not in href:
            element.attrs["data-weread-cross-chapter"] = "1"
            continue
        path_part, raw_fragment = href.split("#", 1)
        if not raw_fragment:
            if path_part:
                element.attrs["data-weread-cross-chapter"] = "1"
            continue
        target_id = raw_fragment if raw_fragment in targets_by_id else unquote(raw_fragment)
        target_element = targets_by_id.get(target_id)
        if target_element is None:
            if path_part:
                element.attrs["data-weread-cross-chapter"] = "1"
            continue
        if any(child.attrs.get("data-weread-annotation-id") for child in element.iter_elements()):
            continue
        fallback_text = _normalize_note_text(target_element.iter_text())
        if not fallback_text and _is_inline_hidden(target_element.attrs):
            continue
        annotation_id = f"a{len(candidates)}"
        element.attrs["data-weread-annotation-id"] = annotation_id
        candidates[annotation_id] = {
            "kind": "link",
            "target_id": target_id,
            "fallback_text": fallback_text,
        }
    return candidates


def _is_cjk_or_wide(character: str) -> bool:
    """判断 character 是否属于全角/东亚宽字符，用于区分 CJK 与拉丁字宽及字间距。"""
    return unicodedata.east_asian_width(character) in ("W", "F")


def _iter_grapheme_slices(text: str) -> list[tuple[int, int]]:
    """将 text 切分为基础字符与后续组合音标/变体选择符组成的字素区间。"""
    slices: list[tuple[int, int]] = []
    index = 0
    length = len(text)
    while index < length:
        start = index
        index += 1
        while index < length:
            category = unicodedata.category(text[index])
            if category.startswith("M") or text[index] == "\ufe0f":
                index += 1
            elif text[index] == "\u200d" and index + 1 < length:
                index += 2
            else:
                break
        slices.append((start, index))
    return slices


@dataclass
class _MarkerBox:
    """记录单个可见注释角标在内存布局中的阅读顺序、页码与像素矩形。"""

    order: int
    page: int
    x: float
    top: float
    width: float
    height: float


@dataclass(frozen=True)
class FakeLayoutResult:
    """内存确定性分页输出：总页数、字符区间、注释列表与含跨章链接页码。"""

    page_count: int
    spans: list[dict[str, Any]]
    annotations: list[dict[str, Any]]
    cross_chapter_pages: list[int]


class _DeterministicLayouter:
    """按视口、字号、行距与阅读字间距倍率执行确定性流式分页布局。"""

    def __init__(
        self,
        *,
        width: int,
        height: int,
        font_size: float,
        line_height: float,
        letter_spacing_scale: float,
        runs: dict[str, str] | None,
        images: dict[str, str],
        candidates: dict[str, dict[str, str]],
        hidden_selectors: tuple[frozenset[str], frozenset[str], frozenset[str]],
    ) -> None:
        """初始化页面几何参数、正文片段映射、注释候选表与样式表隐藏规则。"""
        self.width = float(width)
        self.height = float(height)
        self.content_width = max(1.0, self.width - 2.0 * _MARGIN_X)
        self.content_top = _MARGIN_Y
        self.content_bottom = max(_MARGIN_Y + 1.0, self.height - _MARGIN_Y)
        self.font_size = max(1.0, float(font_size))
        self.line_px = max(1.0, self.font_size * max(0.5, float(line_height)))
        self.cjk_em, self.latin_em = effective_letter_spacing(letter_spacing_scale)
        self.runs = runs
        self.images_raw = dict(images)
        self.images_url = {_resource_url(ref): path for ref, path in images.items()}
        self.candidates = candidates
        self.hidden_tags, self.hidden_classes, self.hidden_ids = hidden_selectors

        self.page = 0
        self.highest_page = 0
        self.x = _MARGIN_X
        self.y = self.content_top
        self.line_id = 0
        self.current_line_height = self.line_px
        self.line_has_content = False
        self.page_has_content = False
        self._pending_page_break = False

        self.spans: list[dict[str, Any]] = []
        self.markers: dict[str, _MarkerBox] = {}
        self.targets: dict[str, tuple[int, float]] = {}
        self.cross_chapter_pages: set[int] = set()

    def _new_page(self) -> None:
        """切换到下一页并重置行内游标。"""
        self.page += 1
        self.x = _MARGIN_X
        self.y = self.content_top
        self.line_id = 0
        self.current_line_height = self.line_px
        self.line_has_content = False
        self.page_has_content = False

    def _new_line(self, *, force: bool = False) -> None:
        """结束当前行并推进纵坐标，超出页底时自动换页。"""
        if not force and not self.line_has_content:
            return
        self.y += self.current_line_height
        self.x = _MARGIN_X
        self.line_id += 1
        self.current_line_height = self.line_px
        self.line_has_content = False
        if self.y + self.font_size > self.content_bottom:
            self._new_page()

    def _flush_pending_break(self) -> None:
        """在放置下一段可见内容前兑现后置分页指令。"""
        if self._pending_page_break:
            self._pending_page_break = False
            if self.page_has_content or self.line_has_content:
                self._new_page()

    def _ensure_fit(self, item_width: float, item_height: float) -> None:
        """确保当前页行可容纳宽 item_width、高 item_height 的内容，不足时换行或换页。"""
        self._flush_pending_break()
        if self.line_has_content and self.x + item_width > _MARGIN_X + self.content_width:
            self._new_line()
        if self.y + item_height > self.content_bottom and self.page_has_content:
            self._new_page()

    def _mark_content_placed(self) -> None:
        """登记当前页已放置可见内容并更新最大已用页码。"""
        self.line_has_content = True
        self.page_has_content = True
        if self.page > self.highest_page:
            self.highest_page = self.page

    def _glyph_metrics(self, cluster: str) -> tuple[float, float]:
        """返回字素 cluster 的 (字素矩形宽, 行内步进宽)，反映字号与阅读字间距倍率。"""
        first = cluster[0]
        if first.isspace():
            width = self.font_size * 0.35
            return width, width + self.font_size * self.latin_em
        if _is_cjk_or_wide(first):
            width = self.font_size
            is_punct = unicodedata.category(first).startswith("P")
            extra = 0.0 if is_punct else self.font_size * self.cjk_em
            return width, width + extra
        width = self.font_size * 0.55
        return width, width + self.font_size * self.latin_em

    def _layout_run_text(self, run_id: str, text: str, *, preserve_spaces: bool) -> None:
        """将单个正文片段 (run_id, text) 按字素流式布局并产出 PageSpan 与字素坐标。"""
        slices = _iter_grapheme_slices(text)
        span_start: int | None = None
        span_end = 0
        span_nonblank = 0
        span_cells: list[dict[str, int | float]] = []
        span_page = self.page
        span_line = self.line_id
        span_top = self.y

        def flush_span() -> None:
            """提交当前行已累积的字符区间与字素单元格。"""
            nonlocal span_start, span_end, span_nonblank, span_cells
            if span_start is not None and span_cells:
                self.spans.append(
                    {
                        "run_id": run_id,
                        "start": span_start,
                        "end": span_end,
                        "page": span_page,
                        "line": span_line,
                        "top": span_top,
                        "bottom": span_top + self.font_size,
                        "nonblank_characters": span_nonblank,
                        "cells": span_cells,
                    }
                )
            span_start = None
            span_end = 0
            span_nonblank = 0
            span_cells = []

        for start, end in slices:
            cluster = text[start:end]
            if cluster == "\n" and preserve_spaces:
                flush_span()
                self._flush_pending_break()
                self._new_line(force=True)
                continue
            if not preserve_spaces and cluster in LAYOUT_WHITESPACE:
                if not self.line_has_content:
                    continue
                cluster_for_measure = " "
            else:
                cluster_for_measure = cluster
            glyph_width, advance = self._glyph_metrics(cluster_for_measure)
            self._ensure_fit(glyph_width, self.font_size)
            if span_start is not None and (self.page != span_page or self.line_id != span_line):
                flush_span()
            if span_start is None:
                span_start = start
                span_page = self.page
                span_line = self.line_id
                span_top = self.y
            cell_x = self.x
            span_cells.append(
                {
                    "start": start,
                    "end": end,
                    "x": cell_x,
                    "top": self.y,
                    "width": glyph_width,
                    "height": self.font_size,
                }
            )
            span_end = end
            if not cluster_for_measure.isspace():
                span_nonblank += sum(not ch.isspace() for ch in cluster)
            self.x += advance
            self._mark_content_placed()
        flush_span()

    def _layout_raw_text(self, text: str, *, preserve_spaces: bool) -> None:
        """无 runs 映射时按普通文本估算换行与页数。"""
        for character in text:
            if character == "\n" and preserve_spaces:
                self._flush_pending_break()
                self._new_line(force=True)
                continue
            if not preserve_spaces and character in LAYOUT_WHITESPACE and not self.line_has_content:
                continue
            glyph_width, advance = self._glyph_metrics(character)
            self._ensure_fit(glyph_width, self.font_size)
            self.x += advance
            self._mark_content_placed()

    def _resolve_image_available(self, attrs: dict[str, str], tag: str) -> bool:
        """判断正文插图或 SVG 是否具备可用图像内容。"""
        if tag == "svg":
            return True
        source = lazy_image_source(attrs) or attrs.get("src") or ""
        if not source:
            return False
        mapped = self.images_raw.get(source) or self.images_url.get(_resource_url(source))
        return mapped is not None and Path(mapped).is_file()

    def _layout_image(self, node: _Node) -> None:
        """布局非脚注正文插图或 SVG，产出 image 或 placeholder 类型对象区间。"""
        run_id = node.attrs.get("data-weread-run")
        available = self._resolve_image_available(node.attrs, node.tag)
        if available:
            item_width = min(self.content_width, 120.0)
            item_height = min(
                max(self.line_px, 48.0),
                max(self.line_px, (self.content_bottom - self.content_top) * 0.4),
            )
            image_kind = "image"
        else:
            item_width = min(self.content_width, self.font_size * 5.0)
            item_height = self.line_px
            image_kind = "placeholder"
        self._ensure_fit(item_width, item_height)
        top = self.y
        self.current_line_height = max(self.current_line_height, item_height)
        if self.runs is not None and run_id is not None and run_id in self.runs:
            self.spans.append(
                {
                    "run_id": run_id,
                    "start": 0,
                    "end": 1,
                    "page": self.page,
                    "line": self.line_id,
                    "top": top,
                    "bottom": top + item_height,
                    "image_kind": image_kind,
                }
            )
        self.x += item_width
        self._mark_content_placed()

    def _layout_footnote_marker(self, node: _Node) -> None:
        """将 qqreader-footnote 布局为紧凑 [注] 行内角标，不计入有效插图。"""
        marker_width = self.font_size * 1.5
        marker_height = max(1.0, self.font_size * 0.8)
        self._ensure_fit(marker_width, marker_height)
        annotation_id = node.attrs.get("data-weread-annotation-id")
        if annotation_id in self.candidates and annotation_id not in self.markers:
            self.markers[annotation_id] = _MarkerBox(
                len(self.markers), self.page, self.x, self.y, marker_width, marker_height
            )
        self.x += marker_width
        self._mark_content_placed()

    def _record_anchor_targets(self, node: _Node) -> None:
        """登记可见元素 node 的 id 与 <a name> 目标坐标，供章内注释跳转定位。"""
        element_id = node.attrs.get("id")
        if element_id and element_id not in self.targets:
            self.targets[element_id] = (self.page, self.y)
        if node.tag == "a":
            anchor_name = node.attrs.get("name")
            if anchor_name and anchor_name not in self.targets:
                self.targets[anchor_name] = (self.page, self.y)

    def _is_node_hidden(self, node: _Node) -> bool:
        """判断 node 是否被隐藏标签、内联样式或样式表规则隐藏。"""
        if node.tag in _HIDDEN_TAGS or _is_inline_hidden(node.attrs):
            return True
        if node.tag in self.hidden_tags:
            return True
        element_id = (node.attrs.get("id") or "").strip().lower()
        if element_id and element_id in self.hidden_ids:
            return True
        classes = {item.lower() for item in (node.attrs.get("class") or "").split()}
        return bool(classes & self.hidden_classes)

    def layout(self, node: _Node, *, preserve_spaces: bool = False) -> None:
        """递归遍历轻量节点树 node，按块/行内规则产出分页区间与注释坐标。"""
        tag = node.tag
        if self._is_node_hidden(node):
            return

        if _has_break_before(node.attrs) and (self.page_has_content or self.line_has_content):
            self._new_page()
            self._pending_page_break = False

        is_block = tag in _BLOCK_TAGS
        if is_block and self.line_has_content:
            self._new_line()

        self._flush_pending_break()
        self._record_anchor_targets(node)

        if node.attrs.get("data-weread-cross-chapter") == "1":
            self.cross_chapter_pages.add(self.page)

        if tag == "br":
            self._new_line(force=True)
            return

        if tag == "img" and node.attrs.get("data-weread-fake-footnote") == "1":
            self._layout_footnote_marker(node)
            return

        if tag in ("img", "svg"):
            self._layout_image(node)
            return

        annotation_id = node.attrs.get("data-weread-annotation-id")
        start_page = self.page
        start_x = self.x
        start_y = self.y

        child_preserve = preserve_spaces or _preserves_whitespace(tag, node.attrs)
        run_id = node.attrs.get("data-weread-run")
        if tag == "weread-text" and self.runs is not None and run_id in self.runs:
            self._layout_run_text(run_id, self.runs[run_id], preserve_spaces=child_preserve)
        else:
            for child in node.children:
                if isinstance(child, str):
                    self._layout_raw_text(child, preserve_spaces=child_preserve)
                else:
                    self.layout(child, preserve_spaces=child_preserve)

        if (
            annotation_id is not None
            and annotation_id in self.candidates
            and annotation_id not in self.markers
        ):
            marker_width = (
                max(self.font_size, self.x - start_x)
                if self.page == start_page and self.y == start_y
                else self.font_size
            )
            self.markers[annotation_id] = _MarkerBox(
                len(self.markers), start_page, start_x, start_y, marker_width, self.font_size
            )

        if is_block and self.line_has_content:
            self._new_line()

        if _has_break_after(node.attrs):
            self._pending_page_break = True

    def resolved_annotations(self) -> tuple[list[dict[str, Any]], list[int]]:
        """将已布局的注释标记与章内目标坐标解析为协议契约列表及跨章页列表。"""
        resolved: list[tuple[int, dict[str, Any]]] = []
        for annotation_id, candidate in self.candidates.items():
            marker = self.markers.get(annotation_id)
            if marker is None:
                continue
            base: dict[str, Any] = {
                "annotation_id": annotation_id,
                "page": marker.page,
                "x": marker.x,
                "top": marker.top,
                "width": marker.width,
                "height": marker.height,
            }
            if candidate["kind"] == "popup":
                resolved.append(
                    (marker.order, {**base, "kind": "popup", "text": candidate["text"]})
                )
            elif candidate["kind"] == "link":
                target = self.targets.get(candidate["target_id"])
                if target is not None:
                    resolved.append(
                        (
                            marker.order,
                            {
                                **base,
                                "kind": "jump",
                                "target_page": target[0],
                                "target_top": target[1],
                            },
                        )
                    )
                elif candidate.get("fallback_text"):
                    resolved.append(
                        (
                            marker.order,
                            {**base, "kind": "popup", "text": candidate["fallback_text"]},
                        )
                    )
        resolved.sort(key=lambda item: item[0])
        return [item for _, item in resolved], sorted(self.cross_chapter_pages)


def layout_html(
    source: str,
    *,
    stylesheet: str,
    images: dict[str, str],
    runs: dict[str, str] | None,
    width: int,
    height: int,
    font_size: float = 20.0,
    line_height: float = 1.6,
    letter_spacing_scale: float = DEFAULT_LETTER_SPACING_SCALE,
) -> FakeLayoutResult:
    """对输入 HTML 与样式参数执行确定性内存分页，返回页数、区间与注释结果。"""
    root = _parse_html_tree(source)
    style_blocks = [stylesheet]
    for element in root.iter_elements():
        if element.tag == "style":
            style_blocks.append(element.iter_text())
    hidden_selectors = _extract_hidden_selectors("\n".join(style_blocks))
    candidates = _prepare_annotation_candidates(root)
    layouter = _DeterministicLayouter(
        width=width,
        height=height,
        font_size=font_size,
        line_height=line_height,
        letter_spacing_scale=letter_spacing_scale,
        runs=runs,
        images=images,
        candidates=candidates,
        hidden_selectors=hidden_selectors,
    )
    layouter.layout(root)
    annotations, cross_chapter_pages = layouter.resolved_annotations()
    return FakeLayoutResult(
        page_count=max(1, layouter.highest_page + 1),
        spans=layouter.spans,
        annotations=annotations,
        cross_chapter_pages=cross_chapter_pages,
    )


def select_target_pages(
    page_count: int, spans: list[dict[str, Any]], job: dict[str, Any]
) -> list[int]:
    """与原生排版保持一致的目标首帧页选择逻辑。"""
    initial = job.get("initial_pages")
    if isinstance(initial, list):
        selected = list(
            dict.fromkeys(
                int(item) for item in initial if type(item) is int and 0 <= item < page_count
            )
        )
        if selected:
            return selected

    columns = 2 if job.get("columns") == 2 else 1
    fallback_page = page_count - 1 if job.get("landing") == "end" else 0
    fallback = spread_pages_for_index(fallback_page, page_count, columns)
    raw_anchor = job.get("target_anchor")
    if not isinstance(raw_anchor, dict):
        return fallback
    run_id = raw_anchor.get("run_id")
    text_offset = raw_anchor.get("text_offset")
    if not isinstance(run_id, str) or type(text_offset) is not int:
        return fallback

    matched = next(
        (
            span
            for span in spans
            if span["run_id"] == run_id and int(span["start"]) <= text_offset < int(span["end"])
        ),
        None,
    )
    if matched is None:
        return fallback

    page = int(matched["page"])
    if columns == 2:
        return spread_pages_for_index(page, page_count, columns)
    line_id = int(matched.get("line", -1))
    if line_id >= 0:
        line_top = min(
            float(span.get("top", 0.0))
            for span in spans
            if int(span["page"]) == page and int(span.get("line", -1)) == line_id
        )
    else:
        line_top = float(matched.get("top", 0.0))

    cell_height = job.get("cell_height")
    height = int(job["height"])
    if type(cell_height) is int and cell_height > 0 and height >= cell_height:
        page_rows = height // cell_height
        row = max(
            0, min(page * page_rows + int(line_top // cell_height), (page_count - 1) * page_rows)
        )
        first = min(row // page_rows, page_count - 1)
        last = min((row + page_rows - 1) // page_rows, page_count - 1)
        return list(range(first, last + 1))

    if line_top > 0 and page + 1 < page_count:
        return [page, page + 1]
    return [page]
