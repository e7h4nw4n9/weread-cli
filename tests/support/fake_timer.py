"""可控防抖定时器测试桩：替代真实墙钟 set_timer，消除 UI 定时与防抖测试的时序竞态。"""

import inspect
from collections.abc import Callable, Collection
from dataclasses import dataclass
from typing import Any

import pytest
from textual.app import App
from textual.dom import DOMNode
from textual.message_pump import MessagePump
from textual.pilot import Pilot
from textual.screen import Screen
from textual.widget import Widget

from weread_cli.ui.search import SearchBar

_FORBIDDEN_TIMER_BASES: tuple[type[object], ...] = (
    MessagePump,
    DOMNode,
    Widget,
    Screen,
    App,
)


@dataclass
class FakeTimer:
    """记录单次 set_timer 调度的延时、回调、名称与取消状态。"""

    delay: float
    callback: Callable[[], object] | None
    name: str | None = None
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
    """接管指定业务目标 set_timer 的手动调度器，支持同步/异步回调的确定性触发。"""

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
        """兼容 Textual set_timer 签名，登记假定时器而不依赖真实墙钟。"""
        timer = FakeTimer(delay=delay, callback=callback, name=name, stopped=pause)
        self.timers.append(timer)
        return timer

    async def aflush(self, pilot: Pilot[Any] | None = None, *, name: str | None = None) -> int:
        """排空事件后手动触发当前挂起定时器（兼容同步与异步回调），可选按 name 过滤。"""
        if pilot is not None:
            await pilot.pause()
        due = [timer for timer in self.pending if name is None or timer.name == name]
        fired_count = 0
        for timer in due:
            if not timer.active:
                continue
            timer.fired = True
            fired_count += 1
            if timer.callback is not None:
                result = timer.callback()
                if inspect.isawaitable(result):
                    await result
        if pilot is not None:
            await pilot.pause()
        return fired_count

    async def flush(self, pilot: Pilot[Any] | None = None, *, name: str | None = None) -> int:
        """触发当前挂起定时器并等待同步或异步回调执行完成，等价于 aflush。"""
        return await self.aflush(pilot, name=name)

    @classmethod
    def patch_widget_timers(
        cls,
        monkeypatch: pytest.MonkeyPatch,
        target: object,
        *,
        names: Collection[str] | None = None,
    ) -> "ManualTimerController":
        """定向接管指定业务子类或具体实例的 set_timer，可选按 names 白名单过滤并透传其余调用。"""
        if isinstance(target, type) and target in _FORBIDDEN_TIMER_BASES:
            raise ValueError(
                f"禁止全局替换框架基类 {target.__name__}.set_timer，请指定具体业务子类或实例"
            )
        original = getattr(target, "set_timer", None)
        if not callable(original):
            raise TypeError(f"目标对象 {target!r} 不支持 set_timer")

        controller = cls()
        allowed_names = frozenset(names) if names is not None else None

        if isinstance(target, type):

            def _patched_method(
                owner: Any,
                delay: float,
                callback: Callable[[], object] | None = None,
                *,
                name: str | None = None,
                pause: bool = False,
            ) -> Any:
                """仅接管白名单（或全部）业务子类定时器，非白名单透传原始实现。"""
                if allowed_names is not None and name not in allowed_names:
                    return original(owner, delay, callback, name=name, pause=pause)
                return controller.schedule(delay, callback, name=name, pause=pause)

            monkeypatch.setattr(target, "set_timer", _patched_method)
        else:

            def _patched_bound(
                delay: float,
                callback: Callable[[], object] | None = None,
                *,
                name: str | None = None,
                pause: bool = False,
            ) -> Any:
                """仅接管指定实例上的白名单（或全部）定时器，非白名单透传原始实现。"""
                if allowed_names is not None and name not in allowed_names:
                    return original(delay, callback, name=name, pause=pause)
                return controller.schedule(delay, callback, name=name, pause=pause)

            monkeypatch.setattr(target, "set_timer", _patched_bound)
        return controller


def patch_search_debounce(monkeypatch: pytest.MonkeyPatch) -> ManualTimerController:
    """用手动调度器替换 SearchBar.set_timer，返回控制器用于确定性触发防抖。"""
    return ManualTimerController.patch_widget_timers(monkeypatch, SearchBar)
