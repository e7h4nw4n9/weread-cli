"""WeasyPrint 70 布局树的单一位置适配器。"""

from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

from weasyprint.formatting_structure.boxes import LineBox, ReplacedBox, TextBox  # type: ignore[import-untyped]

from weread_cli.core.positions import LAYOUT_WHITESPACE, PositionError
from weread_cli.rendering.glyph_positions import character_cells


def layout_boxes(
    box: Any, line: Any = None, opaque: bool = True
) -> Iterator[tuple[Any, Any, bool]]:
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
            if run_id not in runs or any(
                pseudo in (box.element_tag or "") for pseudo in ("::before", "::after")
            ):
                continue
            # 图片独立计为零字符对象，不能扩大同行文字的可见区域。
            identity = id(
                box if isinstance(box, ReplacedBox) else (line if line is not None else box)
            )
            line_index = line_ids.setdefault(identity, len(line_ids))
            geometry = {
                "line": line_index,
                "top": float(box.position_y),
                "bottom": float(box.position_y + box.height),
            }
            if run_id.startswith("i"):
                # 隐藏图片的 alt 也属于图片对象，不能落入严格正文匹配。
                if (
                    visible
                    and isinstance(box, (ReplacedBox, TextBox))
                    and box.width > 0
                    and box.height > 0
                ):
                    spans.append(
                        {
                            "run_id": run_id,
                            "start": 0,
                            "end": 1,
                            "page": page_index,
                            **geometry,
                            "image_kind": "image"
                            if isinstance(box, ReplacedBox)
                            else "placeholder",
                        }
                    )
            elif isinstance(box, TextBox):
                text = runs[run_id]
                cursor = cursors[run_id]
                start: int | None = None
                source_indices: list[int | None] = []
                preserve_spaces = box.style["white_space"] in ("pre", "pre-wrap", "break-spaces")
                for character in box.text:
                    if character in LAYOUT_WHITESPACE and not preserve_spaces:
                        source_indices.append(
                            cursor if cursor < len(text) and text[cursor].isspace() else None
                        )
                        continue
                    while (
                        cursor < len(text)
                        and text[cursor] in LAYOUT_WHITESPACE
                        and (not preserve_spaces or text[cursor] != character)
                    ):
                        cursor += 1
                    if cursor >= len(text) or text[cursor] != character:
                        raise PositionError("排版字符与原文不一致，无法保证阅读位置。")
                    source_indices.append(cursor)
                    if start is None:
                        start = cursor
                    cursor += 1
                cursors[run_id] = cursor
                if start is not None and visible:
                    spans.append(
                        {
                            "run_id": run_id,
                            "start": start,
                            "end": cursor,
                            "page": page_index,
                            **geometry,
                            "nonblank_characters": sum(
                                not character.isspace() for character in box.text
                            ),
                            "cells": character_cells(box, source_indices),
                        }
                    )
    if runs and not spans:
        raise PositionError("正文未能生成可定位的排版内容，无法保证阅读位置。")
    return spans


@dataclass(frozen=True)
class _MarkerBox:
    """记录单个可见注释标记在最终布局中的顺序、页码与像素矩形。"""

    order: int
    page: int
    x: float
    top: float
    width: float
    height: float


def page_annotations(
    document: Any, candidates: dict[str, dict[str, str]]
) -> tuple[list[dict[str, Any]], list[int]]:
    """从 WeasyPrint 70 布局树提取 candidates 中可见注释的像素矩形、目标位置及含跨章链接的页码。"""
    markers: dict[str, _MarkerBox] = {}
    targets: dict[str, tuple[int, float]] = {}
    cross_chapter_pages: set[int] = set()
    for page_index, page in enumerate(document.pages):
        for box, _line, visible in layout_boxes(page._page_box):
            if not visible or box.element is None:
                continue
            if any(pseudo in (box.element_tag or "") for pseudo in ("::before", "::after")):
                continue
            element = box.element
            if element.get("data-weread-cross-chapter") == "1" and (
                box.width > 0 or box.height > 0
            ):
                cross_chapter_pages.add(page_index)
            if not candidates:
                continue
            element_id = element.get("id")
            if element_id and element_id not in targets:
                targets[element_id] = (page_index, float(box.position_y))
            if element.tag == "a":
                anchor_name = element.get("name")
                if anchor_name and anchor_name not in targets:
                    targets[anchor_name] = (page_index, float(box.position_y))
            annotation_id = element.get("data-weread-annotation-id")
            if (
                annotation_id in candidates
                and annotation_id not in markers
                and (box.width > 0 or box.height > 0)
            ):
                markers[annotation_id] = _MarkerBox(
                    len(markers),
                    page_index,
                    float(box.position_x),
                    float(box.position_y),
                    float(box.width),
                    float(box.height),
                )
    resolved: list[tuple[int, dict[str, Any]]] = []
    for annotation_id, candidate in candidates.items():
        marker = markers.get(annotation_id)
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
            resolved.append((marker.order, {**base, "kind": "popup", "text": candidate["text"]}))
        elif candidate["kind"] == "link":
            target = targets.get(candidate["target_id"])
            if target is not None:
                resolved.append(
                    (
                        marker.order,
                        {**base, "kind": "jump", "target_page": target[0], "target_top": target[1]},
                    )
                )
            elif candidate.get("fallback_text"):
                resolved.append(
                    (marker.order, {**base, "kind": "popup", "text": candidate["fallback_text"]})
                )
    # 沿用最终布局树的阅读遍历顺序，避免同行上下标像素高度差导致顺序颠倒。
    resolved.sort(key=lambda item: item[0])
    return [item for _, item in resolved], sorted(cross_chapter_pages)
