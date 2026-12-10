"""可控防抖定时器测试桩：替代真实墙钟 set_timer，消除 UI 防抖测试的时序竞态。"""

from collections.abc import Callable
from dataclasses import dataclass

import pytest
from textual.pilot import Pilot

from weread_cli.ui.search import SearchBar


@dataclass
class FakeTimer:
    """记录单次 set_timer 调度的延时、回调与取消状态。"""

    delay: float
    callback: Callable[[], object] | None
    stopped: bool = False
    fired: bool = False

    def stop(self) -> None:
        """标记定时器已取消，后续触发时跳过回调。"""
        self.stopped = True

    @property
    def active(self) -> bool:
        """返回定时器当前是否仍处于待触发状态。"""
        return not self.stopped and not self.fired


class ManualTimerController:
    """接管控件 set_timer 的手动调度器，支持确定性断言挂起状态与按需触发。"""

    def __init__(self) -> None:
        """初始化所有已调度的假定时器记录列表。"""
        self.timers: list[FakeTimer] = []

    @property
    def pending(self) -> list[FakeTimer]:
        """返回当前尚未取消且尚未触发的挂起定时器列表。"""
        return [timer for timer in self.timers if timer.active]

    def schedule(
        self,
        delay: float,
        callback: Callable[[], object] | None = None,
        *,
        name: str | None = None,
        pause: bool = False,
    ) -> FakeTimer:
        """兼容 Textual Widget.set_timer 签名，登记假定时器而不依赖真实墙钟。"""
        del name
        timer = FakeTimer(delay=delay, callback=callback, stopped=pause)
        self.timers.append(timer)
        return timer

    async def flush(self, pilot: Pilot[None]) -> int:
        """先排空输入事件，再手动触发当前挂起定时器并等待宿主消费投递的消息。"""
        await pilot.pause()
        due = self.pending
        fired_count = 0
        for timer in due:
            if not timer.active:
                continue
            timer.fired = True
            fired_count += 1
            if timer.callback is not None:
                timer.callback()
        await pilot.pause()
        return fired_count


def patch_search_debounce(monkeypatch: pytest.MonkeyPatch) -> ManualTimerController:
    """用手动调度器替换 SearchBar.set_timer，返回控制器用于确定性触发防抖。"""
    controller = ManualTimerController()
    monkeypatch.setattr(SearchBar, "set_timer", controller.schedule)
    return controller
