"""阅读页光标定位态与可视选区态的 Vim 前缀、操作符与按键分发控制器。"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from weread_cli.reading.text_selection import (
    SelectionGlyph,
    TextSelectionSession,
    YankMotion,
    YankResult,
)
from weread_cli.ui.keybindings import (
    SELECTION_CURSOR_EXIT_KEYS,
    SELECTION_DOWN_KEYS,
    SELECTION_GOTO_LINE_KEY,
    SELECTION_GOTO_PREFIX_KEY,
    SELECTION_LEFT_KEYS,
    SELECTION_LINE_END_KEY,
    SELECTION_LINE_START_KEY,
    SELECTION_PARAGRAPH_BACKWARD_KEY,
    SELECTION_PARAGRAPH_FORWARD_KEY,
    SELECTION_RIGHT_KEYS,
    SELECTION_SWAP_ENDS_KEY,
    SELECTION_SWITCH_PAGE_KEY,
    SELECTION_TEXT_OBJECT_AROUND_KEY,
    SELECTION_TEXT_OBJECT_INNER_KEY,
    SELECTION_TEXT_OBJECT_PARAGRAPH_KEY,
    SELECTION_TEXT_OBJECT_WORD_KEY,
    SELECTION_UP_KEYS,
    SELECTION_VIEWPORT_BOTTOM_KEY,
    SELECTION_VIEWPORT_MIDDLE_KEY,
    SELECTION_VIEWPORT_TOP_KEY,
    SELECTION_VISUAL_TOGGLE_KEY,
    SELECTION_WORD_BACKWARD_KEY,
    SELECTION_WORD_END_KEY,
    SELECTION_WORD_FORWARD_KEY,
    SELECTION_YANK_KEY,
)
from weread_cli.ui.vim_prefix import (
    MAX_COUNT_DIGITS,
    StoppableTimer,
    TimerScheduler,
    VimPrefixState,
)

OPERATOR_TIMEOUT_SECONDS = 1.5

PendingOperator = Literal["", "y", "yi", "ya", "yg"]

# y 挂起态下单键 motion 到 YankMotion 的统一映射表（含方向键等价项）。
_YANK_SINGLE_KEY_MOTIONS: dict[str, YankMotion] = {
    **dict.fromkeys(SELECTION_LEFT_KEYS, "h"),
    **dict.fromkeys(SELECTION_RIGHT_KEYS, "l"),
    **dict.fromkeys(SELECTION_DOWN_KEYS, "j"),
    **dict.fromkeys(SELECTION_UP_KEYS, "k"),
    SELECTION_LINE_START_KEY: "0",
    SELECTION_LINE_END_KEY: "$",
    SELECTION_WORD_FORWARD_KEY: "w",
    SELECTION_WORD_BACKWARD_KEY: "b",
    SELECTION_WORD_END_KEY: "e",
    SELECTION_PARAGRAPH_BACKWARD_KEY: "{",
    SELECTION_PARAGRAPH_FORWARD_KEY: "}",
    SELECTION_VIEWPORT_TOP_KEY: "H",
    SELECTION_VIEWPORT_MIDDLE_KEY: "M",
    SELECTION_VIEWPORT_BOTTOM_KEY: "L",
    SELECTION_GOTO_LINE_KEY: "G",
}


@dataclass(frozen=True)
class SelectionKeyOutcome:
    """单次选区按键处理结果：区分重绘、退出普通阅读态与触发剪贴板复制及闪烁字素范围。"""

    changed: bool = False
    exited: bool = False
    copy_text: str | None = None
    copy_glyphs: tuple[SelectionGlyph, ...] = ()


def _normalize_key(key: str, character: str | None) -> str:
    """将 Textual 按键名与字符统一归一，兼容 dollar/curly_bracket 等符号键名。"""
    if character in ("$", "{", "}"):
        return character
    if key == "dollar":
        return "$"
    if key == "left_curly_bracket":
        return "{"
    if key == "right_curly_bracket":
        return "}"
    return key


class SelectionInputController:
    """组合既有计数/gg 前缀状态机与 y/yi/ya/yg 挂起操作符，统一管理三层 Esc 与 Vim 导航分发。"""

    def __init__(
        self,
        schedule_timer: TimerScheduler,
        *,
        on_prefix_change: Callable[[str], None] | None = None,
    ) -> None:
        """schedule_timer 用于调度超时复位；on_prefix_change 在右下角展示前缀变化时回调。"""
        self._schedule_timer = schedule_timer
        self._on_prefix_change = on_prefix_change
        self._operator: PendingOperator = ""
        self._operator_count: int | None = None
        self._operator_motion_digits: str = ""
        self._operator_timer: StoppableTimer | None = None
        self._last_emitted = ""
        self._prefix = VimPrefixState(schedule_timer, on_change=self._sync_prefix_change)

    @property
    def prefix_text(self) -> str:
        """返回当前挂起的前缀或操作符展示文本（如 '5'、'g'、'2y'、'y2'、'yg'、'y2g'、'yi'、'ya' 或空串）。"""
        if self._operator:
            count_text = str(self._operator_count) if self._operator_count is not None else ""
            suffix = self._operator[1:]
            return f"{count_text}{self._operator[0]}{self._operator_motion_digits}{suffix}"
        return self._prefix.text

    @property
    def has_pending(self) -> bool:
        """返回当前是否存在挂起的数字、单键 g 或 y/yi/ya/yg 操作符前缀。"""
        return bool(self._operator) or self._prefix.has_pending

    def _sync_prefix_change(self, _text: str = "") -> None:
        """仅当对外展示的完整前缀文本确实变化时通知观察者。"""
        current = self.prefix_text
        if current == self._last_emitted:
            return
        self._last_emitted = current
        if self._on_prefix_change is not None:
            self._on_prefix_change(current)

    def _restart_operator_timer(self) -> None:
        """重启挂起操作符的超时自动复位定时器。"""
        if self._operator_timer is not None:
            self._operator_timer.stop()
        self._operator_timer = self._schedule_timer(
            OPERATOR_TIMEOUT_SECONDS, self._operator_timeout_reset
        )

    def _operator_timeout_reset(self) -> None:
        """挂起操作符超时到期时清空全部挂起状态。"""
        self._operator_timer = None
        self.reset()

    def _clear_operator(self) -> bool:
        """仅清除挂起操作符及其定时器，返回此前是否存在挂起操作符。"""
        had_operator = bool(self._operator)
        self._operator = ""
        self._operator_count = None
        self._operator_motion_digits = ""
        if self._operator_timer is not None:
            self._operator_timer.stop()
            self._operator_timer = None
        return had_operator

    def reset(self) -> bool:
        """清空全部挂起数字、g 与 y/yi/ya/yg 操作符并停止定时器，返回此前是否有挂起状态。"""
        had_operator = self._clear_operator()
        had_prefix = self._prefix.reset()
        self._sync_prefix_change()
        return had_operator or had_prefix

    def _resolve_operator_count(self) -> tuple[int, bool]:
        """合并操作符前置计数与后置计数，返回 (有效倍增次数, 是否存在显式计数)。"""
        op_count = self._operator_count
        motion_count = int(self._operator_motion_digits) if self._operator_motion_digits else None
        effective = (op_count or 1) * (motion_count or 1)
        explicit = op_count is not None or motion_count is not None
        return effective, explicit

    def _keep_operator_pending(self) -> SelectionKeyOutcome:
        """刷新挂起操作符超时定时器并同步前缀展示，等待后续按键。"""
        self._restart_operator_timer()
        self._sync_prefix_change()
        return SelectionKeyOutcome()

    def _finish_yank(self, result: YankResult) -> SelectionKeyOutcome:
        """复位状态机并在 result.text 非空时返回复制文本与字素范围，空串抑制剪贴板写入与退出。"""
        self.reset()
        if not result.text:
            return SelectionKeyOutcome()
        return SelectionKeyOutcome(copy_text=result.text, copy_glyphs=result.glyphs)

    def _handle_pending_operator(
        self, session: TextSelectionSession, normalized: str
    ) -> SelectionKeyOutcome:
        """处理处于 y/yi/ya/yg 挂起态时的后续按键。"""
        if self._operator == "y":
            if len(normalized) == 1 and "0" <= normalized <= "9":
                if normalized == SELECTION_LINE_START_KEY and not self._operator_motion_digits:
                    count, explicit = self._resolve_operator_count()
                    return self._finish_yank(
                        session.yank_motion("0", count, explicit_count=explicit)
                    )
                if len(self._operator_motion_digits) < MAX_COUNT_DIGITS:
                    self._operator_motion_digits += normalized
                return self._keep_operator_pending()
            if normalized == SELECTION_YANK_KEY:
                count, _ = self._resolve_operator_count()
                return self._finish_yank(session.yank_lines(count))
            if normalized in (SELECTION_TEXT_OBJECT_INNER_KEY, SELECTION_TEXT_OBJECT_AROUND_KEY):
                self._operator = "yi" if normalized == SELECTION_TEXT_OBJECT_INNER_KEY else "ya"
                return self._keep_operator_pending()
            if normalized == SELECTION_GOTO_PREFIX_KEY:
                self._operator = "yg"
                return self._keep_operator_pending()
            motion = _YANK_SINGLE_KEY_MOTIONS.get(normalized)
            if motion is not None:
                count, explicit = self._resolve_operator_count()
                return self._finish_yank(
                    session.yank_motion(motion, count, explicit_count=explicit)
                )
            self.reset()
            return SelectionKeyOutcome()

        if self._operator == "yg":
            if normalized == SELECTION_GOTO_PREFIX_KEY:
                count, explicit = self._resolve_operator_count()
                return self._finish_yank(session.yank_motion("gg", count, explicit_count=explicit))
            self.reset()
            return SelectionKeyOutcome()

        # yi / ya 文本对象态：支持 w（当前词）与 p（当前逻辑段落）。
        around = self._operator == "ya"
        if normalized == SELECTION_TEXT_OBJECT_WORD_KEY:
            return self._finish_yank(session.yank_word(around=around))
        if normalized == SELECTION_TEXT_OBJECT_PARAGRAPH_KEY:
            return self._finish_yank(session.yank_paragraph())
        self.reset()
        return SelectionKeyOutcome()

    def _dispatch_motion(self, session: TextSelectionSession, normalized: str) -> tuple[bool, bool]:
        """分发光标定位态与可视选区态共享的 Vim 移动按键，返回 (是否匹配移动键, 是否产生位移)。"""
        if normalized in SELECTION_LEFT_KEYS:
            return True, session.move_horizontal(-(self._prefix.consume_count() or 1))
        if normalized in SELECTION_RIGHT_KEYS:
            return True, session.move_horizontal(self._prefix.consume_count() or 1)
        if normalized in SELECTION_DOWN_KEYS:
            return True, session.move_vertical(self._prefix.consume_count() or 1)
        if normalized in SELECTION_UP_KEYS:
            return True, session.move_vertical(-(self._prefix.consume_count() or 1))
        if normalized == SELECTION_LINE_END_KEY:
            self._prefix.reset()
            return True, session.move_line_end()
        if normalized == SELECTION_WORD_FORWARD_KEY:
            return True, session.move_word_forward(self._prefix.consume_count() or 1)
        if normalized == SELECTION_WORD_BACKWARD_KEY:
            return True, session.move_word_backward(self._prefix.consume_count() or 1)
        if normalized == SELECTION_WORD_END_KEY:
            return True, session.move_word_end(self._prefix.consume_count() or 1)
        if normalized == SELECTION_PARAGRAPH_BACKWARD_KEY:
            return True, session.move_paragraph_backward(self._prefix.consume_count() or 1)
        if normalized == SELECTION_PARAGRAPH_FORWARD_KEY:
            return True, session.move_paragraph_forward(self._prefix.consume_count() or 1)
        if normalized == SELECTION_VIEWPORT_TOP_KEY:
            return True, session.move_viewport_top(self._prefix.consume_count() or 1)
        if normalized == SELECTION_VIEWPORT_MIDDLE_KEY:
            self._prefix.reset()
            return True, session.move_viewport_middle()
        if normalized == SELECTION_VIEWPORT_BOTTOM_KEY:
            return True, session.move_viewport_bottom(self._prefix.consume_count() or 1)
        if normalized == SELECTION_GOTO_LINE_KEY:
            count = self._prefix.consume_count()
            total_lines = len(session.snapshot.lines) if session.snapshot is not None else 1
            return True, session.goto_line(count if count is not None else total_lines)
        if normalized == SELECTION_SWITCH_PAGE_KEY:
            self._prefix.reset()
            return True, session.switch_page()
        return False, False

    def handle_key(
        self,
        session: TextSelectionSession,
        key: str,
        character: str | None = None,
    ) -> SelectionKeyOutcome:
        """在激活的 session 上处理单个按键 (key, character)，执行三层 Esc、前缀累计与移动/复制。"""
        normalized = _normalize_key(key, character)

        # 三层 Esc 退出优先级：挂起前缀 -> 可视选区退回光标态 -> 光标态退回普通阅读态。
        if normalized == "escape":
            if self.has_pending:
                self.reset()
                return SelectionKeyOutcome()
            if session.mode == "visual":
                return SelectionKeyOutcome(changed=session.exit_to_cursor())
            return SelectionKeyOutcome(exited=True)

        if self._operator:
            return self._handle_pending_operator(session, normalized)

        if len(normalized) == 1 and "0" <= normalized <= "9":
            if self._prefix.feed_digit(normalized):
                return SelectionKeyOutcome()
            # 首位 0 放行给行首跳转。
            return SelectionKeyOutcome(changed=session.move_line_start())

        if normalized == SELECTION_GOTO_PREFIX_KEY:
            completed, count = self._prefix.feed_g()
            if completed:
                return SelectionKeyOutcome(changed=session.goto_line(count or 1))
            return SelectionKeyOutcome()

        # 单键 g 挂起状态下按非 g 非数字键，复位前缀并吞掉该键以防误触发其他动作。
        if self._prefix.text.endswith(SELECTION_GOTO_PREFIX_KEY):
            self.reset()
            return SelectionKeyOutcome()

        if normalized == SELECTION_YANK_KEY:
            if session.mode == "visual":
                return self._finish_yank(session.yank_selection())
            self._operator_count = self._prefix.consume_count()
            self._operator = "y"
            return self._keep_operator_pending()

        matched, moved = self._dispatch_motion(session, normalized)
        if matched:
            return SelectionKeyOutcome(changed=moved)

        self.reset()
        if session.mode == "cursor":
            if normalized == SELECTION_VISUAL_TOGGLE_KEY:
                return SelectionKeyOutcome(changed=session.enter_visual())
            if normalized in SELECTION_CURSOR_EXIT_KEYS:
                return SelectionKeyOutcome(exited=True)
            return SelectionKeyOutcome()

        if normalized == SELECTION_VISUAL_TOGGLE_KEY:
            return SelectionKeyOutcome(changed=session.exit_to_cursor())
        if normalized == SELECTION_SWAP_ENDS_KEY:
            return SelectionKeyOutcome(changed=session.swap_selection_ends())
        return SelectionKeyOutcome()
