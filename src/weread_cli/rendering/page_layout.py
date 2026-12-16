"""自适应阅读行宽与单/双页终端槽位几何布局计算。"""

import math
from dataclasses import dataclass
from typing import Literal

from weread_cli.core.config import (
    DEFAULT_LINE_WIDTH,
    DEFAULT_MARGIN_X,
    DEFAULT_PAGE_LAYOUT,
    MIN_CONTENT_SIZE,
    MIN_VIEWPORT_SIZE,
    PageLayoutMode,
)
from weread_cli.rendering.letter_spacing import BASE_CJK_LETTER_SPACING_EM

# 默认 1.0 倍阅读字间距下单个汉字的水平步进（em），不随运行期调节字间距抖动版心。
LINE_WIDTH_EM_FACTOR = 1.0 + BASE_CJK_LETTER_SPACING_EM
MIN_GUTTER_COLS = 2

LayoutColumns = Literal[1, 2]


def spread_count_for_columns(page_count: int, columns: int) -> int:
    """按逻辑总页数 page_count 与每屏栏数 columns 返回垂直画布的对开总数。"""
    if page_count <= 0:
        return 0
    step = 2 if columns == 2 else 1
    return (page_count + step - 1) // step


def spread_pages_for_index(page_index: int, page_count: int, columns: int) -> list[int]:
    """返回包含逻辑页 page_index 的同屏逻辑页列表（单栏 1 页，双页 1~2 页）。"""
    if page_count <= 0 or not 0 <= page_index < page_count:
        return []
    if columns != 2:
        return [page_index]
    start = (page_index // 2) * 2
    return [index for index in (start, start + 1) if index < page_count]


def visible_pages_for_columns(
    row: int,
    page_rows: int,
    viewport_rows: int,
    page_count: int,
    columns: int,
) -> range:
    """按终端滚动行 row、单页行数 page_rows、视口高度 viewport_rows、总页数 page_count 与栏数 columns 返回可见逻辑页区间。"""
    if page_count <= 0 or page_rows <= 0 or viewport_rows <= 0:
        return range(0)
    step = 2 if columns == 2 else 1
    total_spreads = spread_count_for_columns(page_count, step)
    first_spread = min(max(0, row // page_rows), total_spreads - 1)
    last_spread = min(max(0, (row + viewport_rows - 1) // page_rows), total_spreads - 1)
    first_page = first_spread * step
    last_page = min((last_spread + 1) * step - 1, page_count - 1)
    return range(first_page, last_page + 1)


def row_to_page_for_columns(row: int, page_rows: int, page_count: int, columns: int) -> int:
    """将虚拟画布滚动行 row 按单页行数 page_rows、总页数 page_count 与栏数 columns 换算为当前起始逻辑页。"""
    if page_count <= 0 or page_rows <= 0:
        return 0
    step = 2 if columns == 2 else 1
    return min(max(0, (row // page_rows) * step), page_count - 1)


def page_to_row_for_columns(
    page_index: int,
    top_px: float,
    *,
    columns: int,
    page_rows: int,
    cell_height: int,
) -> int:
    """将逻辑页 page_index 与页内纵坐标 top_px 换算为虚拟画布目标行号；双页模式整对开对齐。"""
    if page_rows <= 0:
        return 0
    if columns == 2:
        return (page_index // 2) * page_rows
    offset = int(top_px // cell_height) if cell_height > 0 else 0
    return page_index * page_rows + offset


@dataclass(frozen=True)
class PageLayoutGeometry:
    """终端阅读区的单/双页几何布局描述，所有水平槽位严格对齐终端字符列。"""

    columns: LayoutColumns
    page_cols: int
    page_width: int
    page_height: int
    left_pad_cols: int
    gutter_cols: int

    def spread_count(self, page_count: int) -> int:
        """返回逻辑总页数 page_count 在当前栏数下的对开总数。"""
        return spread_count_for_columns(page_count, self.columns)

    def page_offset(self, page_index: int, page_rows: int) -> tuple[int, int]:
        """返回逻辑页 page_index 在虚拟画布中的 (列偏移, 行偏移)。"""
        spread = page_index // self.columns
        slot = page_index % self.columns
        x = self.left_pad_cols + slot * (self.page_cols + self.gutter_cols)
        return (x, spread * page_rows)

    def page_to_row(
        self,
        page_index: int,
        top_px: float,
        *,
        page_rows: int,
        cell_height: int,
    ) -> int:
        """返回逻辑页 page_index 在当前布局下的定位起始行号。"""
        return page_to_row_for_columns(
            page_index,
            top_px,
            columns=self.columns,
            page_rows=page_rows,
            cell_height=cell_height,
        )


def resolve_page_layout(
    *,
    viewport_cols: int,
    viewport_rows: int,
    cell_width: int,
    cell_height: int,
    font_size: float,
    margin_x: int = DEFAULT_MARGIN_X,
    line_width: int = DEFAULT_LINE_WIDTH,
    page_layout: PageLayoutMode = DEFAULT_PAGE_LAYOUT,
) -> PageLayoutGeometry:
    """按终端网格、单元格像素、字号与配置解析单/双页几何布局。"""
    safe_cols = max(0, viewport_cols)
    safe_rows = max(0, viewport_rows)
    safe_cell_w = max(0, cell_width)
    safe_cell_h = max(0, cell_height)
    page_height = safe_rows * safe_cell_h
    if safe_cols == 0 or safe_cell_w == 0 or page_layout == "full" or line_width <= 0:
        return PageLayoutGeometry(
            columns=1,
            page_cols=safe_cols,
            page_width=safe_cols * safe_cell_w,
            page_height=page_height,
            left_pad_cols=0,
            gutter_cols=0,
        )

    target_content_px = line_width * font_size * LINE_WIDTH_EM_FACTOR
    target_page_px = target_content_px + 2 * margin_x
    min_page_px = max(MIN_VIEWPORT_SIZE, MIN_CONTENT_SIZE + 2 * margin_x)
    target_page_cols = max(
        math.ceil(target_page_px / safe_cell_w),
        math.ceil(min_page_px / safe_cell_w),
    )
    page_cols = min(safe_cols, target_page_cols)
    gutter_cols = max(MIN_GUTTER_COLS, round(font_size / safe_cell_w))

    if page_layout == "auto" and 2 * page_cols + gutter_cols <= safe_cols:
        spread_cols = 2 * page_cols + gutter_cols
        left_pad_cols = (safe_cols - spread_cols) // 2
        return PageLayoutGeometry(
            columns=2,
            page_cols=page_cols,
            page_width=page_cols * safe_cell_w,
            page_height=page_height,
            left_pad_cols=left_pad_cols,
            gutter_cols=gutter_cols,
        )

    left_pad_cols = (safe_cols - page_cols) // 2
    return PageLayoutGeometry(
        columns=1,
        page_cols=page_cols,
        page_width=page_cols * safe_cell_w,
        page_height=page_height,
        left_pad_cols=left_pad_cols,
        gutter_cols=0,
    )
