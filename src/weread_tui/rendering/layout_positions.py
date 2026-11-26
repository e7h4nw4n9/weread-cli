"""WeasyPrint 70 布局树的单一位置适配器。"""

from typing import Any
from collections.abc import Iterator

from weasyprint.formatting_structure.boxes import LineBox, ReplacedBox, TextBox  # type: ignore[import-untyped]

from weread_tui.core.positions import LAYOUT_WHITESPACE
from weread_tui.core.positions import PositionError
from weread_tui.rendering.glyph_positions import character_cells


def layout_boxes(box: Any, line: Any = None, opaque: bool = True) -> Iterator[tuple[Any, Any, bool]]:
    """遍历 box 的真实布局并携带所属 line 与祖先透明度，不执行 DOM 比例推算。"""
    if isinstance(box, LineBox):
        line = box
    opaque = opaque and box.style["opacity"] != 0
    yield box, line, opaque and box.style["visibility"] == "visible"
    for child in box.all_children():
        yield from layout_boxes(child, line, opaque)


def page_spans(document: Any, runs: dict[str, str]) -> list[dict[str, Any]]:
    """把 document 最终文本片段逐一对齐到 runs，不依据页比例猜测字符。"""
    cursors = {run_id: 0 for run_id in runs}
    spans: list[dict[str, Any]] = []
    for page_index, page in enumerate(document.pages):
        line_ids: dict[int, int] = {}
        for box, line, visible in layout_boxes(page._page_box):
            if box.element is None:
                continue
            run_id = box.element.get("data-weread-run")
            if run_id not in runs or any(pseudo in (box.element_tag or "") for pseudo in ("::before", "::after")):
                continue
            # 图片独立计为零字符对象，不能扩大同行文字的可见区域。
            identity = id(box if isinstance(box, ReplacedBox) else (line if line is not None else box))
            line_index = line_ids.setdefault(identity, len(line_ids))
            geometry = {"line": line_index, "top": float(box.position_y),
                        "bottom": float(box.position_y + box.height)}
            if run_id.startswith("i"):
                # 隐藏图片的 alt 也属于图片对象，不能落入严格正文匹配。
                if visible and isinstance(box, (ReplacedBox, TextBox)) and box.width > 0 and box.height > 0:
                    spans.append({"run_id": run_id, "start": 0, "end": 1, "page": page_index,
                                  **geometry, "image_kind": "image" if isinstance(box, ReplacedBox) else "placeholder"})
            elif isinstance(box, TextBox):
                text = runs[run_id]
                cursor = cursors[run_id]
                start: int | None = None
                source_indices: list[int | None] = []
                preserve_spaces = box.style["white_space"] in ("pre", "pre-wrap", "break-spaces")
                for character in box.text:
                    if character in LAYOUT_WHITESPACE and not preserve_spaces:
                        source_indices.append(cursor if cursor < len(text) and text[cursor].isspace() else None)
                        continue
                    while (cursor < len(text) and text[cursor] in LAYOUT_WHITESPACE
                           and (not preserve_spaces or text[cursor] != character)):
                        cursor += 1
                    if cursor >= len(text) or text[cursor] != character:
                        raise PositionError("排版字符与原文不一致，无法保证阅读位置。")
                    source_indices.append(cursor)
                    if start is None:
                        start = cursor
                    cursor += 1
                cursors[run_id] = cursor
                if start is not None and visible:
                    spans.append({"run_id": run_id, "start": start, "end": cursor, "page": page_index,
                                  **geometry, "nonblank_characters": sum(not character.isspace() for character in box.text),
                                  "cells": character_cells(box, source_indices)})
    if runs and not spans:
        raise PositionError("正文未能生成可定位的排版内容，无法保证阅读位置。")
    return spans
