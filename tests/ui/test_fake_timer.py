"""验证 ManualTimerController 的异步回调刷新与按目标/白名单定向接管契约。"""

import pytest
from support.fake_timer import ManualTimerController
from textual.app import App, ComposeResult
from textual.dom import DOMNode
from textual.message_pump import MessagePump
from textual.screen import Screen
from textual.widget import Widget
from textual.widgets import Static


class _DemoWidget(Static):
    """用于验证业务子类与具体实例定时器定向接管的轻量控件。"""


class _OtherWidget(Static):
    """用于验证未被接管的兄弟控件定时器保持原始透传。"""


class _DemoApp(App[None]):
    """挂载两个独立控件，用于验证实例与子类定时器接管边界。"""

    def compose(self) -> ComposeResult:
        """组合演示控件与对照控件。"""
        yield _DemoWidget("demo", id="demo")
        yield _OtherWidget("other", id="other")


async def test_aflush_awaits_async_callbacks_and_skips_stopped_timers() -> None:
    """aflush 与 flush 均应执行同步/异步回调，并跳过已取消的定时器。"""
    controller = ManualTimerController()
    events: list[str] = []

    def sync_cb() -> None:
        """同步定时回调。"""
        events.append("sync")

    async def async_cb() -> None:
        """异步定时回调。"""
        events.append("async")

    cancelled = controller.schedule(1.0, lambda: events.append("cancelled"), name="drop")
    controller.schedule(2.0, sync_cb, name="sync")
    controller.schedule(3.0, async_cb, name="async")
    cancelled.stop()

    assert [timer.name for timer in controller.pending] == ["sync", "async"]
    fired = await controller.aflush()
    assert fired == 2
    assert events == ["sync", "async"]
    assert controller.pending == []


@pytest.mark.parametrize("forbidden", [MessagePump, DOMNode, Widget, Screen, App])
def test_patch_widget_timers_rejects_framework_base_classes(
    monkeypatch: pytest.MonkeyPatch,
    forbidden: type[object],
) -> None:
    """禁止全局替换 MessagePump/Widget 等界面框架基类的 set_timer。"""
    with pytest.raises(ValueError, match="禁止全局替换"):
        ManualTimerController.patch_widget_timers(monkeypatch, forbidden)


async def test_patch_widget_timers_scopes_to_subclass_and_name_whitelist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """按业务子类与白名单 name 定向接管时，非白名单与其他控件均透传原始 set_timer。"""
    passed_through: list[tuple[str | None, float]] = []

    def record_original(
        owner: object,
        delay: float,
        callback: object = None,
        *,
        name: str | None = None,
        pause: bool = False,
    ) -> object:
        """记录透传到原始实现的定时器调用。"""
        del owner, callback, pause
        passed_through.append((name, delay))
        return object()

    monkeypatch.setattr(_DemoWidget, "set_timer", record_original)
    controller = ManualTimerController.patch_widget_timers(
        monkeypatch, _DemoWidget, names={"prefetch"}
    )

    fired: list[str] = []
    app = _DemoApp()
    async with app.run_test(size=(40, 10)) as pilot:
        demo = app.query_one("#demo", _DemoWidget)
        other = app.query_one("#other", _OtherWidget)

        demo.set_timer(5.0, lambda: fired.append("prefetch"), name="prefetch")
        demo.set_timer(0.1, lambda: fired.append("internal"), name="internal")
        other_timer = other.set_timer(60.0, lambda: fired.append("other"), name="prefetch")
        other_timer.stop()

        assert len(controller.pending) == 1
        assert controller.pending[0].name == "prefetch"
        assert passed_through == [("internal", 0.1)]
        assert await controller.flush(pilot) == 1
        assert fired == ["prefetch"]


async def test_patch_widget_timers_scopes_to_single_instance_without_affecting_others(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """按具体实例定向接管时，仅拦截该实例定时器，不影响应用内其他控件。"""
    app = _DemoApp()
    controller = ManualTimerController.patch_widget_timers(monkeypatch, app)
    events: list[str] = []

    async def expire() -> None:
        """模拟应用级异步过期回调。"""
        events.append("app-expired")

    async with app.run_test(size=(40, 10)) as pilot:
        app.set_timer(3.0, expire)
        other = app.query_one("#other", _OtherWidget)
        other_timer = other.set_timer(60.0, lambda: events.append("other"))
        other_timer.stop()

        assert len(controller.pending) == 1
        assert controller.pending[0].delay == 3.0
        assert await controller.aflush(pilot) == 1
        assert events == ["app-expired"]
