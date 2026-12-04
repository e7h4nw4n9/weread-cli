"""只依赖单调时间的有效阅读计时器。"""

from collections.abc import Callable
from math import ceil
from time import monotonic


class ReadingClock:
    """由真实帧、焦点和阅读操作控制；不访问系统墙钟或网络。"""

    def __init__(self, now: Callable[[], float] = monotonic) -> None:
        """now 提供可替换的单调秒数。"""
        self.now = now
        self.last = now()
        self.active_at = self.last
        self.total = 0.0
        self.focused = True
        self.readable = False
        self.threshold = 300
        self.paused = "加载"
        self.reason = "加载"

    def advance(self) -> float:
        """结算至当前单调时间，返回本次本书累计秒数，包含秒以下余量。"""
        current = self.now()
        if self.focused and self.readable and not self.paused:
            self.total += max(0.0, min(current, self.active_at + self.threshold) - self.last)
        self.last = current
        self.reason = self.paused or (
            "失焦"
            if not self.focused
            else "不可读"
            if not self.readable
            else "空闲"
            if current >= self.active_at + self.threshold
            else "阅读中"
        )
        return self.total

    def activity(self) -> None:
        """阅读或目录操作刷新空闲时间，内容量保持此前真实帧。"""
        self.advance()
        self.active_at = self.last
        self.advance()

    def frame(self, characters: int, images: bool, *, activity: bool = False) -> None:
        """characters 为可见非空白字数，images 表示真实图片可读；activity 表示用户翻页。"""
        self.advance()
        first_readable = not self.readable and (characters > 0 or images)
        self.readable = characters > 0 or images
        self.threshold = max(300, ceil(characters / 5)) if characters else 600
        self.paused = ""
        if activity or first_readable:
            self.active_at = self.last
        self.advance()

    def pause(self, reason: str) -> None:
        """先结算旧状态，再以 reason 暂停加载、重排或离书。"""
        self.advance()
        self.paused = reason
        self.advance()

    def focus(self, focused: bool) -> None:
        """focused 表示终端焦点；重新获焦本身不刷新空闲时间。"""
        self.advance()
        self.focused = focused
        self.advance()
