"""图形阅读页光标定位与可视选区的纯领域状态机及原文纯文本还原。"""

import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal, NamedTuple

from weread_cli.core.positions import LAYOUT_WHITESPACE, PageMap, PreparedDocument

SelectionMode = Literal["inactive", "cursor", "visual"]
YankMotion = Literal[
    "h", "l", "j", "k", "0", "$", "w", "b", "e", "{", "}", "gg", "G", "H", "M", "L"
]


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
    """可见屏内按阅读顺序编号的单个排版行，聚合该行起止字素索引、左边界与垂直边界。"""

    index: int
    page: int
    top: float
    bottom: float
    start_glyph: int
    end_glyph: int
    left: float = 0.0


@dataclass(frozen=True)
class SelectionSnapshot:
    """当前可见屏的不可变选区快照，仅包含过滤图片与脚注占位后的可选正文字素。"""

    pages: tuple[int, ...]
    lines: tuple[SelectionLine, ...]
    glyphs: tuple[SelectionGlyph, ...]
    prepared: PreparedDocument
    run_ids: tuple[str, ...]
    run_order: Mapping[str, int]


@dataclass(frozen=True)
class YankResult:
    """单次复制提取结果：同时承载还原后的纯文本与对应的可见屏字素切片。"""

    text: str = ""
    glyphs: tuple[SelectionGlyph, ...] = ()


class _RawGlyph(NamedTuple):
    """构建选区快照期间按行聚合的原始字素记录。"""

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
    raw_lines: dict[tuple[int, int], list[_RawGlyph]] = {}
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
                _RawGlyph(
                    page=span.page,
                    run_id=span.run_id,
                    start=start,
                    end=end,
                    paragraph_id=run.paragraph_id,
                    text=glyph_text,
                    x=float(cell["x"]),
                    top=cell_top,
                    width=float(cell["width"]),
                    height=cell_height,
                )
            )

    glyphs: list[SelectionGlyph] = []
    lines: list[SelectionLine] = []
    pages_seen: list[int] = []
    for line_index, entries in enumerate(raw_lines.values()):
        start_glyph = len(glyphs)
        page = entries[0].page
        if page not in pages_seen:
            pages_seen.append(page)
        line_left = min(item.x for item in entries)
        line_top = min(item.top for item in entries)
        line_bottom = max(item.top + max(item.height, 1.0) for item in entries)
        for column_index, item in enumerate(entries):
            glyphs.append(
                SelectionGlyph(
                    index=len(glyphs),
                    line_index=line_index,
                    column_index=column_index,
                    page=item.page,
                    run_id=item.run_id,
                    start=item.start,
                    end=item.end,
                    paragraph_id=item.paragraph_id,
                    text=item.text,
                    x=item.x,
                    top=item.top,
                    width=item.width,
                    height=item.height,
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
                left=line_left,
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


def _glyph_word_class(text: str) -> Literal["space", "cjk", "word", "punct"]:
    """将字素文本 text 归类为空白、东亚宽字符子句、ASCII/字母数字词或标点符号，用于轻量词跳。"""
    if not text:
        return "space"
    ch = text[0]
    if ch.isspace():
        return "space"
    category = unicodedata.category(ch)
    if category and category[0] in ("P", "S"):
        return "punct"
    if _is_east_asian_wide(ch):
        return "cjk"
    if ch.isalnum() or ch == "_":
        return "word"
    return "punct"


def _is_same_word_token(snapshot: SelectionSnapshot, left_idx: int, right_idx: int) -> bool:
    """判断相邻字素 left_idx 与 right_idx 是否同属一个连续词段（无跨段或隐式空格分隔）。"""
    left = snapshot.glyphs[left_idx]
    right = snapshot.glyphs[right_idx]
    if _glyph_word_class(left.text) != _glyph_word_class(right.text):
        return False
    return _separator_between(snapshot, left, right) == ""


def _paragraph_starts(snapshot: SelectionSnapshot) -> list[int]:
    """按阅读顺序收集当前可见屏快照中每个逻辑段落首字的字素索引。"""
    if not snapshot.glyphs:
        return []
    starts = [0]
    for index in range(1, len(snapshot.glyphs)):
        if snapshot.glyphs[index].paragraph_id != snapshot.glyphs[index - 1].paragraph_id:
            starts.append(index)
    return starts


def _word_forward_target(
    snapshot: SelectionSnapshot, start_idx: int, count: int
) -> tuple[int, bool]:
    """计算自 start_idx 向前跳 count 个词首的落点，返回 (target_idx, reached_end)。"""
    glyphs = snapshot.glyphs
    total = len(glyphs)
    idx = start_idx
    reached_end = False
    for _ in range(count):
        if idx >= total - 1:
            reached_end = True
            break
        if _glyph_word_class(glyphs[idx].text) != "space":
            while idx + 1 < total and _is_same_word_token(snapshot, idx, idx + 1):
                idx += 1
            idx += 1
        while idx < total and _glyph_word_class(glyphs[idx].text) == "space":
            idx += 1
        if idx >= total:
            idx = total - 1
            reached_end = True
            break
    return idx, reached_end


def _word_backward_target(snapshot: SelectionSnapshot, start_idx: int, count: int) -> int:
    """计算自 start_idx 向后跳 count 个词首的落点索引。"""
    glyphs = snapshot.glyphs
    idx = start_idx
    for _ in range(count):
        if idx <= 0:
            break
        idx -= 1
        while idx > 0 and _glyph_word_class(glyphs[idx].text) == "space":
            idx -= 1
        while idx > 0 and _is_same_word_token(snapshot, idx - 1, idx):
            idx -= 1
    return idx


def _word_end_target(snapshot: SelectionSnapshot, start_idx: int, count: int) -> int:
    """计算自 start_idx 向前跳 count 个词尾的落点索引。"""
    glyphs = snapshot.glyphs
    total = len(glyphs)
    idx = start_idx
    for _ in range(count):
        if idx >= total - 1:
            break
        idx += 1
        while idx < total - 1 and _glyph_word_class(glyphs[idx].text) == "space":
            idx += 1
        while idx + 1 < total and _is_same_word_token(snapshot, idx, idx + 1):
            idx += 1
    return idx


def _paragraph_forward_target(
    snapshot: SelectionSnapshot, start_idx: int, count: int
) -> tuple[int, bool]:
    """计算自 start_idx 向下跳 count 个段首的落点，返回 (target_idx, reached_end)。"""
    starts = _paragraph_starts(snapshot)
    last_index = len(snapshot.glyphs) - 1
    idx = start_idx
    reached_end = False
    for _ in range(count):
        next_start = next((pos for pos in starts if pos > idx), None)
        if next_start is None:
            idx = last_index
            reached_end = True
            break
        idx = next_start
    return idx, reached_end


def _paragraph_backward_target(snapshot: SelectionSnapshot, start_idx: int, count: int) -> int:
    """计算自 start_idx 向上跳 count 个段首的落点索引。"""
    starts = _paragraph_starts(snapshot)
    idx = start_idx
    for _ in range(count):
        prev_starts = [pos for pos in starts if pos < idx]
        if not prev_starts:
            idx = 0
            break
        idx = prev_starts[-1]
    return idx


def _word_token_bounds(snapshot: SelectionSnapshot, idx: int, *, around: bool) -> tuple[int, int]:
    """计算字素 idx 所属词段的闭区间 (low, high)；around=True 时优先吸收右侧连续空白否则向左吸收。"""
    glyphs = snapshot.glyphs
    total = len(glyphs)
    low = idx
    while low > 0 and _is_same_word_token(snapshot, low - 1, low):
        low -= 1
    high = idx
    while high + 1 < total and _is_same_word_token(snapshot, high, high + 1):
        high += 1
    if not around or _glyph_word_class(glyphs[idx].text) == "space":
        return low, high
    trailing = high
    while trailing + 1 < total and _glyph_word_class(glyphs[trailing + 1].text) == "space":
        trailing += 1
    if trailing > high:
        return low, trailing
    leading = low
    while leading > 0 and _glyph_word_class(glyphs[leading - 1].text) == "space":
        leading -= 1
    return leading, high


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
        if delta == 0:
            return False
        return self._move_cursor_to(self.cursor_index + delta)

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

    def _move_cursor_to(self, target_index: int) -> bool:
        """将光标钳制移动到 target_index 并同步期望水平像素位置，返回位置是否变化。"""
        if not self.active or self.snapshot is None:
            return False
        clamped = max(0, min(len(self.snapshot.glyphs) - 1, target_index))
        moved = clamped != self.cursor_index
        self.cursor_index = clamped
        self.desired_x = self.snapshot.glyphs[clamped].center_x
        return moved

    def move_line_start(self) -> bool:
        """移动至当前排版行行首（对应 Vim 0）。"""
        if not self.active or self.snapshot is None:
            return False
        line = self.snapshot.lines[self.snapshot.glyphs[self.cursor_index].line_index]
        return self._move_cursor_to(line.start_glyph)

    def move_line_end(self) -> bool:
        """移动至当前排版行行尾（对应 Vim $）。"""
        if not self.active or self.snapshot is None:
            return False
        line = self.snapshot.lines[self.snapshot.glyphs[self.cursor_index].line_index]
        return self._move_cursor_to(line.end_glyph - 1)

    def goto_line(self, line_number: int) -> bool:
        """按 1-based 行号 line_number 钳制直达目标排版行首（对应 gg / {count}G / G）。"""
        if not self.active or self.snapshot is None or not self.snapshot.lines:
            return False
        target_line = max(0, min(len(self.snapshot.lines) - 1, line_number - 1))
        return self._move_cursor_to(self.snapshot.lines[target_line].start_glyph)

    def move_viewport_top(self, count: int = 1) -> bool:
        """移动至当前视口第 count 行首（1-based，默认顶行，对应 H）。"""
        return self.goto_line(max(1, count))

    def move_viewport_middle(self) -> bool:
        """移动至当前视口中间行首（对应 M）。"""
        if not self.active or self.snapshot is None or not self.snapshot.lines:
            return False
        middle_index = (len(self.snapshot.lines) - 1) // 2
        return self._move_cursor_to(self.snapshot.lines[middle_index].start_glyph)

    def move_viewport_bottom(self, count: int = 1) -> bool:
        """移动至当前视口倒数第 count 行首（1-based，默认末行，对应 L）。"""
        if not self.active or self.snapshot is None or not self.snapshot.lines:
            return False
        target_line = len(self.snapshot.lines) - max(1, count) + 1
        return self.goto_line(target_line)

    def switch_page(self) -> bool:
        """双页对开模式下在左页与右页首字间一键切换光标（对应 Tab）；单页或奇数末页留白时无操作。"""
        if not self.active or self.snapshot is None or len(self.snapshot.pages) < 2:
            return False
        pages = self.snapshot.pages
        current_page = self.snapshot.glyphs[self.cursor_index].page
        next_page = pages[(pages.index(current_page) + 1) % len(pages)]
        target_line = next((line for line in self.snapshot.lines if line.page == next_page), None)
        if target_line is None:
            return False
        return self._move_cursor_to(target_line.start_glyph)

    def move_word_forward(self, count: int = 1) -> bool:
        """按中英标点轻量分词向前跳至下 count 个词首（对应 w）。"""
        if not self.active or self.snapshot is None or count <= 0:
            return False
        target, _ = _word_forward_target(self.snapshot, self.cursor_index, count)
        return self._move_cursor_to(target)

    def move_word_backward(self, count: int = 1) -> bool:
        """按中英标点轻量分词向后跳至前 count 个词首（对应 b）。"""
        if not self.active or self.snapshot is None or count <= 0:
            return False
        target = _word_backward_target(self.snapshot, self.cursor_index, count)
        return self._move_cursor_to(target)

    def move_word_end(self, count: int = 1) -> bool:
        """按中英标点轻量分词向前跳至第 count 个词尾（对应 e）。"""
        if not self.active or self.snapshot is None or count <= 0:
            return False
        target = _word_end_target(self.snapshot, self.cursor_index, count)
        return self._move_cursor_to(target)

    def move_paragraph_forward(self, count: int = 1) -> bool:
        """在当前可见屏内向下跳转 count 个逻辑段首，末段之后钳制至可见屏末字（对应 }）。"""
        if not self.active or self.snapshot is None or count <= 0:
            return False
        target, _ = _paragraph_forward_target(self.snapshot, self.cursor_index, count)
        return self._move_cursor_to(target)

    def move_paragraph_backward(self, count: int = 1) -> bool:
        """在当前可见屏内向上跳转 count 个逻辑段首，首段之前钳制至可见屏首字（对应 {）。"""
        if not self.active or self.snapshot is None or count <= 0:
            return False
        target = _paragraph_backward_target(self.snapshot, self.cursor_index, count)
        return self._move_cursor_to(target)

    def swap_selection_ends(self) -> bool:
        """可视选区态下交换选区起点与活动光标端点（对应 o），并同步期望水平位置。"""
        if not self.active or self.mode != "visual" or self.anchor_index is None:
            return False
        if self.anchor_index == self.cursor_index:
            return False
        self.anchor_index, self.cursor_index = self.cursor_index, self.anchor_index
        assert self.snapshot is not None
        self.desired_x = self.snapshot.glyphs[self.cursor_index].center_x
        return True

    def _yank_range(self, start: int, end: int) -> YankResult:
        """提取当前快照闭区间 [start, end] 的纯文本与字素切片；越界或空区间返回空结果。"""
        if self.snapshot is None or not self.snapshot.glyphs or end < start:
            return YankResult()
        low = max(0, start)
        high = min(len(self.snapshot.glyphs) - 1, end)
        if high < low:
            return YankResult()
        text = extract_text(self.snapshot, low, high)
        if not text:
            return YankResult()
        return YankResult(text=text, glyphs=self.snapshot.glyphs[low : high + 1])

    def yank_lines(self, count: int = 1) -> YankResult:
        """提取自当前光标行起最多 count 个可见排版行的纯文本与字素（对应 yy / {count}yy）。"""
        if not self.active or self.snapshot is None or not self.snapshot.lines:
            return YankResult()
        current_line = self.snapshot.glyphs[self.cursor_index].line_index
        end_line = min(len(self.snapshot.lines) - 1, current_line + max(1, count) - 1)
        start_glyph = self.snapshot.lines[current_line].start_glyph
        end_glyph = self.snapshot.lines[end_line].end_glyph - 1
        return self._yank_range(start_glyph, end_glyph)

    def yank_lines_text(self, count: int = 1) -> str:
        """提取自当前光标行起最多 count 个可见排版行的纯文本（对应 yy / {count}yy）。"""
        return self.yank_lines(count).text

    def yank_paragraph(self) -> YankResult:
        """提取当前光标所属逻辑段落在当前可见屏内的纯文本与字素（对应 yip / yap）。"""
        if not self.active or self.snapshot is None:
            return YankResult()
        glyphs = self.snapshot.glyphs
        target_paragraph = glyphs[self.cursor_index].paragraph_id
        low = self.cursor_index
        while low > 0 and glyphs[low - 1].paragraph_id == target_paragraph:
            low -= 1
        high = self.cursor_index
        while high + 1 < len(glyphs) and glyphs[high + 1].paragraph_id == target_paragraph:
            high += 1
        return self._yank_range(low, high)

    def yank_paragraph_text(self) -> str:
        """提取当前光标所属逻辑段落在当前可见屏内的纯文本（对应 yip / yap）。"""
        return self.yank_paragraph().text

    def yank_word(self, *, around: bool = False) -> YankResult:
        """提取当前光标所属词段的纯文本与字素；around=True 对应 yaw，False 对应 yiw。"""
        if not self.active or self.snapshot is None:
            return YankResult()
        low, high = _word_token_bounds(self.snapshot, self.cursor_index, around=around)
        return self._yank_range(low, high)

    def yank_word_text(self, *, around: bool = False) -> str:
        """提取当前光标所属词段的纯文本；around=True 对应 yaw（附带相邻空白），False 对应 yiw。"""
        return self.yank_word(around=around).text

    def _yank_line_range(self, line_a: int, line_b: int) -> YankResult:
        """提取闭区间行号 [min(line_a, line_b), max(line_a, line_b)] 的完整整行纯文本与字素。"""
        assert self.snapshot is not None
        lines = self.snapshot.lines
        low_line = max(0, min(line_a, line_b))
        high_line = min(len(lines) - 1, max(line_a, line_b))
        return self._yank_range(
            lines[low_line].start_glyph,
            lines[high_line].end_glyph - 1,
        )

    def yank_motion(
        self,
        motion: YankMotion,
        count: int = 1,
        *,
        explicit_count: bool = False,
    ) -> YankResult:
        """按 Vim motion 提取当前光标出发的复制文本与字素，不改变光标位置；explicit_count 决定 gg/G 是否按显式行号而非首/末行，边界空操作返回空结果。"""
        if not self.active or self.snapshot is None or not self.snapshot.lines:
            return YankResult()
        snapshot = self.snapshot
        cursor = self.cursor_index
        total = len(snapshot.glyphs)
        lines = snapshot.lines
        cur_line = snapshot.glyphs[cursor].line_index
        steps = max(1, count)

        def _forward_exclusive(target: int, reached_end: bool) -> YankResult:
            end = target if reached_end else target - 1
            return self._yank_range(cursor, end) if end >= cursor else YankResult()

        def _backward_exclusive(target: int) -> YankResult:
            return self._yank_range(target, cursor - 1) if target < cursor else YankResult()

        if motion == "w":
            return _forward_exclusive(*_word_forward_target(snapshot, cursor, steps))
        if motion == "e":
            return self._yank_range(cursor, _word_end_target(snapshot, cursor, steps))
        if motion == "b":
            return _backward_exclusive(_word_backward_target(snapshot, cursor, steps))
        if motion == "l":
            return self._yank_range(cursor, min(total - 1, cursor + steps - 1))
        if motion == "h":
            return _backward_exclusive(max(0, cursor - steps))
        if motion == "0":
            return _backward_exclusive(lines[cur_line].start_glyph)
        if motion == "$":
            return self._yank_range(cursor, lines[cur_line].end_glyph - 1)
        if motion == "j":
            return self._yank_line_range(cur_line, cur_line + steps)
        if motion == "k":
            return self._yank_line_range(cur_line - steps, cur_line)
        if motion == "gg":
            return self._yank_line_range(cur_line, steps - 1 if explicit_count else 0)
        if motion == "G":
            return self._yank_line_range(cur_line, steps - 1 if explicit_count else len(lines) - 1)
        if motion == "H":
            return self._yank_line_range(cur_line, steps - 1)
        if motion == "M":
            return self._yank_line_range(cur_line, (len(lines) - 1) // 2)
        if motion == "L":
            return self._yank_line_range(cur_line, len(lines) - steps)
        if motion == "}":
            return _forward_exclusive(*_paragraph_forward_target(snapshot, cursor, steps))
        if motion == "{":
            return _backward_exclusive(_paragraph_backward_target(snapshot, cursor, steps))
        return YankResult()

    def yank_motion_text(
        self,
        motion: YankMotion,
        count: int = 1,
        *,
        explicit_count: bool = False,
    ) -> str:
        """按 Vim motion 提取当前光标出发的复制文本，不改变光标位置；explicit_count 决定 gg/G 是否按显式行号而非首/末行，边界空操作返回空串。"""
        return self.yank_motion(motion, count, explicit_count=explicit_count).text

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

    def yank_selection(self) -> YankResult:
        """提取当前可视选区还原后的纯文本与字素切片，非选区态返回空结果。"""
        bounds = self.selection_range()
        if bounds is None or self.snapshot is None:
            return YankResult()
        return self._yank_range(bounds[0], bounds[1])

    def selected_text(self) -> str:
        """提取当前可视选区还原后的纯文本，非选区态返回空串。"""
        return self.yank_selection().text

    def selected_char_count(self) -> int:
        """返回当前可视选区提取文本的实时字符数。"""
        return len(self.selected_text())

    def status_text(self) -> str:
        """返回阅读页底部模式栏展示的光标定位或可视选区状态提示文案。"""
        if not self.active:
            return ""
        if self.mode == "visual":
            return f"可视选区 · 已选 {self.selected_char_count()} 字（y 复制，Esc 返回光标）"
        return "光标定位（h/j/k/l 移动，Ctrl+v 选区，Esc 退出）"
