"""阅读页光标定位态与可视选区态的 Vim 前缀、操作符与按键分发控制器。"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from weread_cli.reading.text_selection import TextSelectionSession
from weread_cli.ui.vim_prefix import StoppableTimer, TimerScheduler, VimPrefixState

OPERATOR_TIMEOUT_SECONDS = 1.5

PendingOperator = Literal["", "y", "yi", "ya"]


@dataclass(frozen=True)
class SelectionKeyOutcome:
    """单次选区按键处理结果：区分重绘、退出普通阅读态与触发剪贴板复制。"""

    changed: bool = False
    exited: bool = False
    copy_text: str | None = None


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
    """组合既有计数/gg 前缀状态机与 y/yi/ya 挂起操作符，统一管理三层 Esc 与 Vim 导航分发。"""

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
        self._operator_timer: StoppableTimer | None = None
        self._last_emitted = ""
        self._prefix = VimPrefixState(schedule_timer, on_change=self._sync_prefix_change)

    @property
    def prefix_text(self) -> str:
        """返回当前挂起的前缀或操作符展示文本（如 '5'、'g'、'2y'、'yi'、'ya' 或空串）。"""
        if self._operator:
            count_text = str(self._operator_count) if self._operator_count is not None else ""
            return f"{count_text}{self._operator}"
        return self._prefix.text

    @property
    def has_pending(self) -> bool:
        """返回当前是否存在挂起的数字、单键 g 或 y/yi/ya 操作符前缀。"""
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
        if self._operator_timer is not None:
            self._operator_timer.stop()
            self._operator_timer = None
        return had_operator

    def reset(self) -> bool:
        """清空全部挂起数字、g 与 y/yi/ya 操作符并停止定时器，返回此前是否有挂起状态。"""
        had_operator = self._clear_operator()
        had_prefix = self._prefix.reset()
        self._sync_prefix_change()
        return had_operator or had_prefix

    def _handle_pending_operator(
        self, session: TextSelectionSession, normalized: str
    ) -> SelectionKeyOutcome:
        """处理处于 y/yi/ya 挂起态时的后续按键。"""
        if self._operator == "y":
            if normalized == "y":
                count = self._operator_count or 1
                self.reset()
                return SelectionKeyOutcome(copy_text=session.yank_lines_text(count))
            if normalized == "i":
                self._operator = "yi"
                self._restart_operator_timer()
                self._sync_prefix_change()
                return SelectionKeyOutcome()
            if normalized == "a":
                self._operator = "ya"
                self._restart_operator_timer()
                self._sync_prefix_change()
                return SelectionKeyOutcome()
            self.reset()
            return SelectionKeyOutcome()

        if normalized == "p":
            self.reset()
            return SelectionKeyOutcome(copy_text=session.yank_paragraph_text())
        self.reset()
        return SelectionKeyOutcome()

    def _dispatch_motion(self, session: TextSelectionSession, normalized: str) -> tuple[bool, bool]:
        """分发光标定位态与可视选区态共享的 Vim 移动按键，返回 (是否匹配移动键, 是否产生位移)。"""
        if normalized in ("h", "left"):
            return True, session.move_horizontal(-(self._prefix.consume_count() or 1))
        if normalized in ("l", "right"):
            return True, session.move_horizontal(self._prefix.consume_count() or 1)
        if normalized in ("j", "down"):
            return True, session.move_vertical(self._prefix.consume_count() or 1)
        if normalized in ("k", "up"):
            return True, session.move_vertical(-(self._prefix.consume_count() or 1))
        if normalized == "0":
            self._prefix.reset()
            return True, session.move_line_start()
        if normalized == "$":
            self._prefix.reset()
            return True, session.move_line_end()
        if normalized == "w":
            return True, session.move_word_forward(self._prefix.consume_count() or 1)
        if normalized == "b":
            return True, session.move_word_backward(self._prefix.consume_count() or 1)
        if normalized == "e":
            return True, session.move_word_end(self._prefix.consume_count() or 1)
        if normalized == "{":
            return True, session.move_paragraph_backward(self._prefix.consume_count() or 1)
        if normalized == "}":
            return True, session.move_paragraph_forward(self._prefix.consume_count() or 1)
        if normalized == "H":
            return True, session.move_viewport_top(self._prefix.consume_count() or 1)
        if normalized == "M":
            self._prefix.reset()
            return True, session.move_viewport_middle()
        if normalized == "L":
            return True, session.move_viewport_bottom(self._prefix.consume_count() or 1)
        if normalized == "G":
            count = self._prefix.consume_count()
            total_lines = len(session.snapshot.lines) if session.snapshot is not None else 1
            return True, session.goto_line(count if count is not None else total_lines)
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

        if normalized == "g":
            completed, count = self._prefix.feed_g()
            if completed:
                return SelectionKeyOutcome(changed=session.goto_line(count or 1))
            return SelectionKeyOutcome()

        # 单键 g 挂起状态下按非 g 非数字键，复位前缀并吞掉该键以防误触发其他动作。
        if self._prefix.text.endswith("g"):
            self.reset()
            return SelectionKeyOutcome()

        if normalized == "y":
            if session.mode == "visual":
                self.reset()
                return SelectionKeyOutcome(copy_text=session.selected_text())
            self._operator_count = self._prefix.consume_count()
            self._operator = "y"
            self._restart_operator_timer()
            self._sync_prefix_change()
            return SelectionKeyOutcome()

        matched, moved = self._dispatch_motion(session, normalized)
        if matched:
            return SelectionKeyOutcome(changed=moved)

        self.reset()
        if session.mode == "cursor":
            if normalized == "ctrl+v":
                return SelectionKeyOutcome(changed=session.enter_visual())
            if normalized in ("v", "q"):
                return SelectionKeyOutcome(exited=True)
            return SelectionKeyOutcome()

        if normalized == "ctrl+v":
            return SelectionKeyOutcome(changed=session.exit_to_cursor())
        if normalized == "o":
            return SelectionKeyOutcome(changed=session.swap_selection_ends())
        return SelectionKeyOutcome()
