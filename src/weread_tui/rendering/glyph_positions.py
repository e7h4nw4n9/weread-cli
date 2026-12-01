"""锁定 WeasyPrint 70 的 Pango 字素坐标适配，仅在原生排版子进程加载。"""

from itertools import accumulate, pairwise
from typing import Any

from weasyprint.text.ffi import FROM_UNITS, ffi, pango  # type: ignore[import-untyped]

# Pango 公开 ABI；WeasyPrint 70 的 FFI 尚未声明此函数，签名见官方 Layout.index_to_pos。
ffi.cdef("void pango_layout_index_to_pos(PangoLayout *layout, int index_, PangoRectangle *pos);")


def character_cells(box: Any, source_indices: list[int | None]) -> list[dict[str, int | float]]:
    """从 box 真实字素位置映射到 source_indices，不按字宽均分或匹配重复文字。"""
    layout = box.pango_layout
    layout.reactivate(box.style)
    try:
        count = ffi.new("int *")
        attributes = pango.pango_layout_get_log_attrs_readonly(layout.layout, count)
        if count[0] <= len(box.text):
            raise ValueError("原生字符边界与最终排版文字不一致。")
        boundaries = [
            index for index in range(len(box.text)) if attributes[index].is_cursor_position
        ]
        boundaries.append(len(box.text))
        byte_offsets = [0, *accumulate(len(character.encode()) for character in box.text)]
        baseline = pango.pango_layout_get_baseline(layout.layout) * FROM_UNITS
        rectangle = ffi.new("PangoRectangle *")
        cells = []
        for start, end in pairwise(boundaries):
            offsets = [offset for offset in source_indices[start:end] if offset is not None]
            if not offsets:
                continue
            pango.pango_layout_index_to_pos(layout.layout, byte_offsets[start], rectangle)
            cells.append(
                {
                    "start": min(offsets),
                    "end": max(offsets) + 1,
                    "x": float(box.position_x + rectangle.x * FROM_UNITS),
                    "top": float(
                        box.position_y + box.baseline - baseline + rectangle.y * FROM_UNITS
                    ),
                    "width": float(rectangle.width * FROM_UNITS),
                    "height": float(rectangle.height * FROM_UNITS),
                }
            )
        return cells
    finally:
        layout.deactivate()
