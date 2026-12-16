"""图形阅读页光标定位与可视选区的纯领域状态机及原文纯文本还原。"""

import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from weread_cli.core.positions import LAYOUT_WHITESPACE, PageMap, PreparedDocument

SelectionMode = Literal["inactive", "cursor", "visual"]


def _is_east_asian_wide(character: str) -> bool:
    """判断单个字符 character 是否属于东亚宽字符（全角/中文/日韩表意文字及全角标点）。"""
    return unicodedata.east_asian_width(character) in ("W", "F")


@dataclass(frozen=True)
class SelectionGlyph:
    """可见屏内的单个可选字素及其阅读顺序、行归属、源位置与页面像素坐标。"""

    index: int
    line_index: int
    column_index: int
    page: int
    run_id: str
    start: int
    end: int
    paragraph_id: int
    text: str
    x: float
    top: float
    width: float
    height: float

    @property
    def center_x(self) -> float:
        """返回字素水平中心像素坐标，用于纵向移动时保持期望列感。"""
        return self.x + self.width / 2.0


@dataclass(frozen=True)
class SelectionLine:
    """可见屏内按阅读顺序编号的单个排版行，聚合该行起止字素索引与垂直边界。"""

    index: int
    page: int
    top: float
    bottom: float
    start_glyph: int
    end_glyph: int


@dataclass(frozen=True)
class SelectionSnapshot:
    """当前可见屏的不可变选区快照，仅包含过滤图片与脚注占位后的可选正文字素。"""

    pages: tuple[int, ...]
    lines: tuple[SelectionLine, ...]
    glyphs: tuple[SelectionGlyph, ...]
    prepared: PreparedDocument
    run_ids: tuple[str, ...]
    run_order: Mapping[str, int]


def build_selection_snapshot(
    prepared: PreparedDocument,
    page_map: PageMap,
    viewport_slices: Sequence[tuple[int, float, float]],
) -> SelectionSnapshot:
    """基于 prepared、page_map 与可见页像素切片 viewport_slices 构建不可变选区快照。"""
    slice_by_page: dict[int, tuple[float, float]] = {
        page: (top, bottom) for page, top, bottom in viewport_slices
    }
    run_ids = tuple(prepared.runs.keys())
    run_order = {run_id: order for order, run_id in enumerate(run_ids)}
    if not slice_by_page or not page_map.spans:
        return SelectionSnapshot((), (), (), prepared, run_ids, run_order)

    # 按 (page, line_id) 聚合同行字素，自动跳过正文插图与图片型脚注标记占位。
    raw_lines: dict[
        tuple[int, int], list[tuple[int, str, int, int, int, str, float, float, float, float]]
    ] = {}
    for span_index, span in enumerate(page_map.spans):
        if span.run_id.startswith("i") or span.image_kind is not None or not span.cells:
            continue
        bounds = slice_by_page.get(span.page)
        if bounds is None:
            continue
        run = prepared.runs.get(span.run_id)
        if run is None:
            continue
        slice_top, slice_bottom = bounds
        line_key = (span.page, span.line if span.line >= 0 else -span_index - 1)
        for cell in span.cells:
            cell_top = float(cell["top"])
            cell_height = float(cell["height"])
            cell_bottom = cell_top + max(cell_height, 1.0)
            if not (cell_bottom > slice_top and cell_top < slice_bottom):
                continue
            start = int(cell["start"])
            end = int(cell["end"])
            raw_text = run.text[start:end]
            if not raw_text:
                continue
            if not run.preserve_newlines and not raw_text.strip(LAYOUT_WHITESPACE):
                glyph_text = " "
            else:
                glyph_text = raw_text
            raw_lines.setdefault(line_key, []).append(
                (
                    span.page,
                    span.run_id,
                    start,
                    end,
                    run.paragraph_id,
                    glyph_text,
                    float(cell["x"]),
                    cell_top,
                    float(cell["width"]),
                    cell_height,
                )
            )

    glyphs: list[SelectionGlyph] = []
    lines: list[SelectionLine] = []
    pages_seen: list[int] = []
    for line_index, entries in enumerate(raw_lines.values()):
        start_glyph = len(glyphs)
        page = entries[0][0]
        if page not in pages_seen:
            pages_seen.append(page)
        line_top = min(item[7] for item in entries)
        line_bottom = max(item[7] + max(item[9], 1.0) for item in entries)
        for column_index, item in enumerate(entries):
            glyphs.append(
                SelectionGlyph(
                    index=len(glyphs),
                    line_index=line_index,
                    column_index=column_index,
                    page=item[0],
                    run_id=item[1],
                    start=item[2],
                    end=item[3],
                    paragraph_id=item[4],
                    text=item[5],
                    x=item[6],
                    top=item[7],
                    width=item[8],
                    height=item[9],
                )
            )
        lines.append(
            SelectionLine(
                index=line_index,
                page=page,
                top=line_top,
                bottom=line_bottom,
                start_glyph=start_glyph,
                end_glyph=len(glyphs),
            )
        )

    return SelectionSnapshot(
        pages=tuple(pages_seen),
        lines=tuple(lines),
        glyphs=tuple(glyphs),
        prepared=prepared,
        run_ids=run_ids,
        run_order=run_order,
    )


def _needs_inline_space(prev_text: str, curr_text: str) -> bool:
    """判断两个同段相邻字素文本之间在存在折叠空白时是否应补入单个空格（双侧东亚宽字符除外）。"""
    return (
        bool(prev_text)
        and bool(curr_text)
        and not prev_text[-1].isspace()
        and not curr_text[0].isspace()
        and not (_is_east_asian_wide(prev_text[-1]) and _is_east_asian_wide(curr_text[0]))
    )


def _separator_between(
    snapshot: SelectionSnapshot, prev: SelectionGlyph, curr: SelectionGlyph
) -> str:
    """计算相邻选中字素 prev 与 curr 之间的衔接串：跨段 \\n > 硬换行 \\n > 非双侧东亚宽字符空白 > 无缝拼接。"""
    runs = snapshot.prepared.runs
    prev_run = runs[prev.run_id]
    curr_run = runs[curr.run_id]

    if prev_run.paragraph_id != curr_run.paragraph_id:
        return "\n"

    if prev.run_id == curr.run_id:
        gap = prev_run.text[prev.end : curr.start]
        if prev_run.preserve_newlines:
            return gap
        if (
            gap
            and any(ch in LAYOUT_WHITESPACE for ch in gap)
            and _needs_inline_space(prev.text, curr.text)
        ):
            return " "
        return ""

    prev_order = snapshot.run_order[prev.run_id]
    curr_order = snapshot.run_order[curr.run_id]
    between_ids = (
        snapshot.run_ids[prev_order + 1 : curr_order + 1]
        if curr_order > prev_order
        else (curr.run_id,)
    )
    hard_breaks = sum(runs[rid].hard_breaks_before for rid in between_ids)
    trailing_gap = prev_run.text[prev.end :]
    leading_gap = curr_run.text[: curr.start]

    if prev_run.preserve_newlines or curr_run.preserve_newlines:
        total_breaks = hard_breaks + trailing_gap.count("\n") + leading_gap.count("\n")
        if total_breaks > 0:
            return "\n" * total_breaks
        if trailing_gap or leading_gap:
            return trailing_gap + leading_gap
        if any(runs[rid].whitespace_before for rid in between_ids):
            return " "
        return ""

    if hard_breaks > 0:
        return "\n" * hard_breaks

    has_whitespace = (
        any(runs[rid].whitespace_before for rid in between_ids)
        or any(ch in LAYOUT_WHITESPACE for ch in trailing_gap)
        or any(ch in LAYOUT_WHITESPACE for ch in leading_gap)
    )
    if has_whitespace and _needs_inline_space(prev.text, curr.text):
        return " "
    return ""


def extract_text(snapshot: SelectionSnapshot, start_index: int, end_index: int) -> str:
    """从 snapshot 的闭区间 [start_index, end_index] 准确还原纯文本。"""
    if not snapshot.glyphs:
        return ""
    low = max(0, min(start_index, end_index))
    high = min(len(snapshot.glyphs) - 1, max(start_index, end_index))
    if low > high:
        return ""

    parts: list[str] = [snapshot.glyphs[low].text]
    prev = snapshot.glyphs[low]
    for index in range(low + 1, high + 1):
        curr = snapshot.glyphs[index]
        separator = _separator_between(snapshot, prev, curr)
        if separator:
            parts.append(separator)
        parts.append(curr.text)
        prev = curr
    return "".join(parts)


class TextSelectionSession:
    """管理普通阅读态、光标定位态与可视选区态的三态流转、光标落点与流式选区范围。"""

    def __init__(self) -> None:
        """初始化为未激活状态。"""
        self._mode: SelectionMode = "inactive"
        self.snapshot: SelectionSnapshot | None = None
        self.cursor_index: int = 0
        self.anchor_index: int | None = None
        self.desired_x: float | None = None

    @property
    def mode(self) -> SelectionMode:
        """返回当前模式（inactive / cursor / visual）。"""
        return self._mode

    @property
    def active(self) -> bool:
        """当前是否处于光标定位态或可视选区态。"""
        return self._mode != "inactive" and self.snapshot is not None and bool(self.snapshot.glyphs)

    @property
    def cursor_glyph(self) -> SelectionGlyph | None:
        """返回当前活动光标对应的字素，未激活时返回 None。"""
        if not self.active or self.snapshot is None:
            return None
        return self.snapshot.glyphs[self.cursor_index]

    def enter_cursor(self, snapshot: SelectionSnapshot) -> bool:
        """用 snapshot 进入光标定位态并默认落于首字；无可选正文时返回 False 并保持未激活。"""
        if not snapshot.glyphs:
            return False
        self.snapshot = snapshot
        self._mode = "cursor"
        self.cursor_index = 0
        self.anchor_index = None
        self.desired_x = snapshot.glyphs[0].center_x
        return True

    def enter_visual(self, snapshot: SelectionSnapshot | None = None) -> bool:
        """进入可视选区态：若未激活则使用 snapshot 从首字起选，否则以当前光标为选区起点。"""
        if not self.active:
            if snapshot is None or not snapshot.glyphs:
                return False
            self.snapshot = snapshot
            self.cursor_index = 0
            self.desired_x = snapshot.glyphs[0].center_x
        self._mode = "visual"
        self.anchor_index = self.cursor_index
        return True

    def exit_to_cursor(self) -> bool:
        """从可视选区态退回光标定位态并保留当前光标位置。"""
        if self._mode != "visual":
            return False
        self._mode = "cursor"
        self.anchor_index = None
        return True

    def exit(self) -> bool:
        """退出回普通阅读态并清空快照与选区状态，返回此前是否处于激活态。"""
        was_active = self._mode != "inactive"
        self._mode = "inactive"
        self.snapshot = None
        self.cursor_index = 0
        self.anchor_index = None
        self.desired_x = None
        return was_active

    def move_horizontal(self, delta: int) -> bool:
        """沿阅读顺序水平移动 delta 个字素，严格钳制于当前可见屏边界并更新期望水平位置。"""
        if not self.active or self.snapshot is None or delta == 0:
            return False
        target = max(0, min(len(self.snapshot.glyphs) - 1, self.cursor_index + delta))
        moved = target != self.cursor_index
        self.cursor_index = target
        self.desired_x = self.snapshot.glyphs[target].center_x
        return moved

    def move_vertical(self, delta: int) -> bool:
        """沿可见行纵向移动 delta 行，严格钳制于首尾行并保持期望水平像素列感。"""
        if not self.active or self.snapshot is None or delta == 0:
            return False
        glyphs = self.snapshot.glyphs
        lines = self.snapshot.lines
        current_line = glyphs[self.cursor_index].line_index
        target_line = max(0, min(len(lines) - 1, current_line + delta))
        if target_line == current_line:
            return False
        target_x = (
            self.desired_x if self.desired_x is not None else glyphs[self.cursor_index].center_x
        )
        line = lines[target_line]
        candidates = glyphs[line.start_glyph : line.end_glyph]
        chosen = min(candidates, key=lambda glyph: (abs(glyph.center_x - target_x), glyph.index))
        moved = chosen.index != self.cursor_index
        self.cursor_index = chosen.index
        return moved

    def selection_range(self) -> tuple[int, int] | None:
        """可视选区态返回有序闭区间 (start, end)，其余状态返回 None。"""
        if not self.active or self.mode != "visual" or self.anchor_index is None:
            return None
        return (
            min(self.anchor_index, self.cursor_index),
            max(self.anchor_index, self.cursor_index),
        )

    def selected_glyphs(self) -> tuple[SelectionGlyph, ...]:
        """返回当前可视选区包含的全部字素切片，非选区态返回空元组。"""
        bounds = self.selection_range()
        if bounds is None or self.snapshot is None:
            return ()
        return self.snapshot.glyphs[bounds[0] : bounds[1] + 1]

    def selected_text(self) -> str:
        """提取当前可视选区还原后的纯文本，非选区态返回空串。"""
        bounds = self.selection_range()
        if bounds is None or self.snapshot is None:
            return ""
        return extract_text(self.snapshot, bounds[0], bounds[1])

    def selected_char_count(self) -> int:
        """返回当前可视选区提取文本的实时字符数。"""
        return len(self.selected_text())

    def status_suffix(self) -> str:
        """返回顶部状态栏附加的光标定位或可视选区状态提示文案。"""
        if not self.active:
            return ""
        if self.mode == "visual":
            return f" · 可视选区 · 已选 {self.selected_char_count()} 字（y 复制，Esc 返回光标）"
        return " · 光标定位（h/j/k/l 移动，Ctrl+v 选区，Esc 退出）"
