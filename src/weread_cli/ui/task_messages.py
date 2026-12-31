"""应用统一任务消息，浮层不参与正文布局。"""

from dataclasses import dataclass
from typing import ClassVar, Literal
from uuid import uuid4

from rich.text import Text
from textual.containers import Horizontal, Vertical
from textual.message import Message
from textual.widgets import Static

from weread_cli.ui.navigation import VERTICAL_SCROLLBAR_WIDTH


class TaskNotice(Message):
    """按任务键和代次更新消息。"""

    def __init__(
        self,
        key: str,
        token: int,
        text: str,
        *,
        finished: bool = False,
        level: Literal["information", "warning", "error"] = "information",
        cancelled: bool = False,
        timeout: float = 3,
    ) -> None:
        """key/token 隔离任务，finished 启动结果计时，cancelled 静默移除。"""
        super().__init__()
        self.key, self.token, self.text = key, token, text
        self.finished, self.level, self.cancelled = finished, level, cancelled
        self.timeout = timeout


@dataclass
class MessageEntry:
    """保留当前代次文本与消息级别。"""

    token: int
    text: str
    level: str
    finished: bool = False


class MessageHost(Vertical):
    """当前活动屏幕上的右上角容器。"""

    COMPONENT_CLASSES: ClassVar[set[str]] = {
        "symbol-information",
        "symbol-warning",
        "symbol-error",
    }

    DEFAULT_CSS = f"""
    MessageHost {{ overlay: screen; position: absolute; width: 100%; height: auto;
        visibility: hidden; padding: 1 1 0 0; max-height: 100%; overflow-y: auto;
        scrollbar-size-vertical: {VERTICAL_SCROLLBAR_WIDTH}; }}
    MessageHost .message-row {{ width: 100%; height: auto; align-horizontal: right; margin-bottom: 1; }}
    MessageHost .task-card {{ visibility: visible; width: auto; max-width: 60; height: auto;
        padding: 0 1; background: $surface; color: $foreground; }}
    MessageHost .error {{ border: round $error; }}
    MessageHost .warning {{ border: round $warning; }}
    MessageHost .information {{ border: round $accent; }}
    MessageHost .symbol-information {{ color: $accent; }}
    MessageHost .symbol-warning {{ color: $warning; }}
    MessageHost .symbol-error {{ color: $error; }}
    """

    def on_mount(self) -> None:
        """跟随屏幕激活状态展示，避免弹窗下方重复绘制。"""
        self.watch(self.screen, "stack_updates", self.activate)
        self.post_message(self.Ready())

    class Ready(Message):
        """通知应用同步新挂载的消息容器。"""

    def activate(self) -> None:
        """仅当前屏幕展示消息。"""
        self.display = self.screen.is_active

    async def show_entries(self, entries: dict[str, MessageEntry]) -> None:
        """按 entries 更新原有部件，避免阶段变化堆出新消息。"""
        existing = {widget.name: widget for widget in self.query(Static)}
        for key, stale in existing.items():
            if key not in entries and isinstance(stale.parent, Horizontal):
                await stale.parent.remove()
        for key, entry in entries.items():
            symbol = {"information": "i", "warning": "!", "error": "×"}[entry.level]
            content = Text.assemble(
                (symbol, self.get_component_rich_style(f"symbol-{entry.level}", partial=True)),
                " ",
                entry.text,
            )
            widget = existing.get(key)
            if widget is None:
                await self.mount(
                    Horizontal(
                        Static(
                            content,
                            name=key,
                            classes=f"task-card {entry.level}",
                            markup=False,
                            shrink=True,
                        ),
                        classes="message-row",
                    )
                )
            else:
                widget.update(content)
                widget.set_classes(f"task-card {entry.level}")


def report(
    owner: object,
    key: str,
    token: int,
    text: str,
    *,
    finished: bool = False,
    level: Literal["information", "warning", "error"] = "information",
    cancelled: bool = False,
) -> None:
    """owner 为界面部件，转发 key/token 对应的任务消息。"""
    from textual.dom import DOMNode

    if isinstance(owner, DOMNode):
        scope = None
        if key == "render":
            scope = getattr(owner, "render_notice_scope", None)
        elif key in ("open", "chapter"):
            scope = getattr(owner, "load_notice", None)
        if scope is not None:
            task_key, token = scope
        elif key in ("account", "login"):
            task_key = f"{id(owner.app)}-account"
            if key == "account":
                token = getattr(owner.app, "account_notice_version", token)
        else:
            identity = getattr(owner, "task_notice_identity", None)
            if identity is None:
                identity = uuid4().hex
                setattr(owner, "task_notice_identity", identity)  # noqa: B010
            task_key = f"{identity}-{key}"
        owner.app.post_message(
            TaskNotice(task_key, token, text, finished=finished, level=level, cancelled=cancelled)
        )
