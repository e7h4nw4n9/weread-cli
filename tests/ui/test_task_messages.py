"""公开消息输入与实际浮层的生命周期验证。"""

import httpx
import pytest
from support.fake_timer import ManualTimerController
from support.ui_harness import wait_until
from textual.screen import ModalScreen
from textual.widgets import Static

from weread_cli.account.account import AccountService
from weread_cli.account.credentials import Credentials, CredentialStore
from weread_cli.ui.app import WereadApp
from weread_cli.ui.library import LibraryScreen
from weread_cli.ui.task_messages import MessageHost, TaskNotice


def message_app() -> WereadApp:
    """只替换外部 HTTP，保留真实应用与浮层。"""
    store = CredentialStore()
    store.warning = ""
    store.save(Credentials(vid="reader", skey="session", api_key="key"))
    return WereadApp(
        AccountService(store, httpx.MockTransport(lambda request: httpx.Response(200, json={})))
    )


def cards(app: WereadApp) -> dict[str | None, Static]:
    """读取 app 当前屏幕上实际的消息部件。"""
    return {widget.name: widget for widget in app.screen.query_one(MessageHost).query(Static)}


async def test_task_updates_in_place_and_rejects_stale_messages() -> None:
    """同任务不新增部件，过期更新与取消不能影响新任务。"""
    app = message_app()
    async with app.run_test(size=(80, 30)) as pilot:
        await wait_until(
            pilot, lambda: isinstance(app.screen, LibraryScreen), description="等待进入书架屏幕"
        )
        area = app.screen.query_one("#books").region
        app.post_message(TaskNotice("probe", 1, "读取正文"))
        await pilot.pause()
        first = cards(app)["probe"]
        app.post_message(TaskNotice("probe", 1, "正在排版"))
        await pilot.pause()
        assert cards(app)["probe"] is first
        assert str(first.content) == "i 正在排版"
        assert first.region.right == 79 and first.region.y >= 1
        assert app.screen.query_one("#books").region == area
        app.post_message(TaskNotice("probe", 2, "新任务"))
        app.post_message(TaskNotice("probe", 1, "旧任务错误", finished=True))
        app.post_message(TaskNotice("probe", 1, "", cancelled=True))
        await pilot.pause()
        assert str(cards(app)["probe"].content) == "i 新任务"
        app.post_message(TaskNotice("probe", 2, "", cancelled=True))
        app.post_message(TaskNotice("probe", 2, "取消后迟到"))
        await pilot.pause()
        assert "probe" not in cards(app)


@pytest.mark.parametrize("level", ["information", "error", "warning"])
async def test_result_expires_after_three_seconds_across_modal(
    monkeypatch: pytest.MonkeyPatch, level: str
) -> None:
    """所有终态三秒消失，页面挂起不会重复或重启计时。"""
    from typing import Literal, cast

    class Panel(ModalScreen[None]):
        """只提供真实模态屏幕与同一浮层。"""

        def compose(self):  # type: ignore[no-untyped-def]
            """显示面板正文和浮层。"""
            yield Static("面板")
            yield MessageHost()

    app = message_app()
    timers = ManualTimerController.patch_widget_timers(monkeypatch, app)
    async with app.run_test(size=(80, 30)) as pilot:
        await wait_until(
            pilot, lambda: isinstance(app.screen, LibraryScreen), description="等待进入书架屏幕"
        )
        app.post_message(
            TaskNotice(
                "result",
                1,
                "任务结果",
                finished=True,
                level=cast(Literal["information", "warning", "error"], level),
            )
        )
        await wait_until(
            pilot,
            lambda: "result" in cards(app) and len(timers.pending) == 1,
            description="等待任务结果卡片与到期定时器挂载",
        )
        assert timers.pending[0].delay == 3.0
        root = app.screen
        await app.push_screen(Panel())
        await wait_until(
            pilot,
            lambda: isinstance(app.screen, Panel) and "result" in cards(app),
            description="等待模态屏幕继承未到期任务结果卡片",
        )
        assert not root.query_one(MessageHost).display
        # 卸载拥有者不应取消已完成消息的到期计时，也不应重复创建定时器。
        app.post_message(TaskNotice("result", 1, "", cancelled=True))
        await pilot.pause()
        assert "result" in cards(app)
        assert len(timers.pending) == 1
        assert await timers.aflush(pilot) == 1
        assert "result" not in cards(app)
        await app.pop_screen()
        await pilot.pause()
        assert "result" not in cards(app)


async def test_running_task_survives_old_result_timer(monkeypatch: pytest.MonkeyPatch) -> None:
    """运行消息超过前代终态过期预算仍保留，前代终态计时器不能移除新一代任务。"""
    app = message_app()
    timers = ManualTimerController.patch_widget_timers(monkeypatch, app)
    async with app.run_test() as pilot:
        await wait_until(
            pilot, lambda: isinstance(app.screen, LibraryScreen), description="等待进入书架屏幕"
        )
        app.post_message(TaskNotice("render", 1, "完成", finished=True))
        await wait_until(
            pilot, lambda: len(timers.pending) == 1, description="等待前代终态过期定时器挂起"
        )
        app.post_message(TaskNotice("render", 2, "重新排版"))
        await wait_until(
            pilot,
            lambda: "render" in cards(app) and str(cards(app)["render"].content) == "i 重新排版",
            description="等待新一代运行中任务卡片显示",
        )
        assert await timers.aflush(pilot) == 1
        assert str(cards(app)["render"].content) == "i 重新排版"
        app.post_message(TaskNotice("render", 2, "", cancelled=True))
        await pilot.pause()
        assert "render" not in cards(app)


@pytest.mark.parametrize("width", [20, 80])
async def test_cards_fit_content_and_align_right(width: int) -> None:
    """width 指定窗口宽度，验证独立右对齐、收缩与长文本换行。"""
    app = message_app()
    async with app.run_test(size=(width, 40)) as pilot:
        await wait_until(
            pilot, lambda: isinstance(app.screen, LibraryScreen), description="等待进入书架屏幕"
        )
        app.post_message(TaskNotice("short", 1, "好"))
        app.post_message(TaskNotice("long", 1, "长消息" * 20))
        await pilot.pause()
        short, long = cards(app)["short"], cards(app)["long"]
        assert short.region.width < long.region.width
        assert long.region.width == min(60, width - 1)
        assert short.region.right == long.region.right == width - 1
        assert long.region.height > short.region.height
        app.post_message(TaskNotice("long", 1, "好"))
        await pilot.pause()
        assert cards(app)["long"] is long
        assert long.region.width == short.region.width
        row = long.parent
        app.post_message(TaskNotice("long", 1, "", cancelled=True))
        await pilot.pause()
        assert all(widget is not row for widget in app.screen.query(".message-row"))
