"""可复用的 Vim 计数数字前缀与双键 gg 状态机，不耦合具体列表或阅读控件。"""

from collections.abc import Callable
from typing import Protocol

COUNT_TIMEOUT_SECONDS = 2.0
DOUBLE_G_TIMEOUT_SECONDS = 0.6
MAX_COUNT_DIGITS = 4


class StoppableTimer(Protocol):
    """宿主控件定时器协议，兼容 Textual Timer 与测试手动假定时器。"""

    def stop(self) -> None:
        """停止尚未触发的定时器。"""


TimerScheduler = Callable[[float, Callable[[], None]], StoppableTimer]


class VimPrefixState:
    """追踪 Vim 数字计数前缀与单键 g 挂起状态，供列表导航及后续阅读选区模式复用。"""

    def __init__(
        self,
        schedule_timer: TimerScheduler,
        *,
        on_change: Callable[[str], None] | None = None,
    ) -> None:
        """schedule_timer 用于调度超时回调；on_change 在展示前缀文本变化时触发。"""
        self._schedule_timer = schedule_timer
        self._on_change = on_change
        self._digits = ""
        self._pending_g = False
        self._timer: StoppableTimer | None = None

    @property
    def text(self) -> str:
        """返回当前挂起的前缀展示文本（如 '12'、'g'、'12g' 或空串）。"""
        return f"{self._digits}{'g' if self._pending_g else ''}"

    @property
    def has_pending(self) -> bool:
        """返回当前是否存在挂起的数字或单键 g 前缀。"""
        return bool(self._digits or self._pending_g)

    @property
    def count(self) -> int | None:
        """返回当前已累计的正整数计数，无数字前缀时返回 None。"""
        return int(self._digits) if self._digits else None

    def _emit_change(self) -> None:
        """通知观察者当前挂起前缀文本已变化。"""
        if self._on_change is not None:
            self._on_change(self.text)

    def _restart_timer(self, delay: float) -> None:
        """停止旧定时器并以 delay 秒重新调度超时复位。"""
        if self._timer is not None:
            self._timer.stop()
        self._timer = self._schedule_timer(delay, self._timeout_reset)

    def _timeout_reset(self) -> None:
        """定时器到期时全量复位挂起前缀。"""
        self._timer = None
        self.reset()

    def reset(self) -> bool:
        """清空全部挂起前缀并停止定时器，返回此前是否存在挂起状态。"""
        had_pending = self.has_pending
        self._digits = ""
        self._pending_g = False
        if self._timer is not None:
            self._timer.stop()
            self._timer = None
        if had_pending:
            self._emit_change()
        return had_pending

    def consume_count(self) -> int | None:
        """取出当前计数并全量复位挂起状态，供动作执行时消费。"""
        value = self.count
        self.reset()
        return value

    def feed_digit(self, digit: str) -> bool:
        """喂入单个数字字符 digit；首位 '0' 不开启计数并放行，最多累计 4 位。"""
        if len(digit) != 1 or not ("0" <= digit <= "9"):
            return False
        if self._pending_g:
            # 单键 g 后再按数字时取消 g 挂起；若按的是 0 则同时放行避免与行首 0 冲突。
            if digit == "0":
                self.reset()
                return False
            self._pending_g = False
            self._digits = ""
        if not self._digits and digit == "0":
            return False
        if len(self._digits) < MAX_COUNT_DIGITS:
            self._digits += digit
        self._restart_timer(COUNT_TIMEOUT_SECONDS)
        self._emit_change()
        return True

    def feed_g(self) -> tuple[bool, int | None]:
        """喂入 'g' 键；连按两次返回 (True, count) 并复位，首次按返回 (False, None)。"""
        if self._pending_g:
            value = self.count
            self.reset()
            return True, value
        self._pending_g = True
        self._restart_timer(DOUBLE_G_TIMEOUT_SECONDS)
        self._emit_change()
        return False, None
