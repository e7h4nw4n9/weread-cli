"""居中自适应书籍注释弹窗，支持长注释 Vim 滚动及纯文本安全展示。"""

from collections.abc import Callable
from typing import ClassVar

from textual import events
from textual.app import ComposeResult
from textual.binding import BindingType
from textual.containers import CenterMiddle, Vertical
from textual.screen import ModalScreen
from textual.widgets import Static

from weread_cli.ui.keybindings import ANNOTATION_MODAL_BINDINGS
from weread_cli.ui.navigation import SCROLLBAR_CONTENT_GAP, VimScroll
from weread_cli.ui.task_messages import MessageHost


class AnnotationModal(ModalScreen[None]):
    """以居中模态框展示单条弹窗注释，关闭后无缝返回图形阅读页。"""

    BINDINGS: ClassVar[list[BindingType]] = [*ANNOTATION_MODAL_BINDINGS]

    DEFAULT_CSS = f"""
    AnnotationModal {{ align: center middle; }}
    AnnotationModal CenterMiddle {{ width: 100%; height: 100%; }}
    AnnotationModal #annotation-dialog {{
        width: 68%;
        height: auto;
        min-width: 34;
        max-width: 86%;
        max-height: 75%;
        border: round $accent;
        background: $surface;
        padding: 1 1 1 2;
    }}
    /* 标题须 dock: top 占位，否则父容器触发 max-height 时 #annotation-body 的 max-height: 1fr 会按整块内容高度计算，导致末两行溢出裁剪且无法滚动。 */
    AnnotationModal #annotation-title {{
        dock: top;
        width: 100%;
        height: auto;
        text-style: bold;
        margin: 0 0 1 0;
        padding-right: {SCROLLBAR_CONTENT_GAP};
    }}
    AnnotationModal #annotation-body {{
        width: 100%;
        height: auto;
        max-height: 1fr;
    }}
    AnnotationModal #annotation-content {{
        width: 100%;
        height: auto;
        padding-right: {SCROLLBAR_CONTENT_GAP};
    }}
    """

    def __init__(
        self,
        content: str,
        *,
        activity: Callable[[], None] | None = None,
    ) -> None:
        """content 为注释纯文本，activity 在弹窗交互时刷新阅读活动时间。"""
        super().__init__()
        self.content = content
        self.activity = activity

    def compose(self) -> ComposeResult:
        """构建居中注释弹窗与可 Vim 滚动的纯文本正文区。"""
        with CenterMiddle():
            with Vertical(id="annotation-dialog"):
                yield Static("注释", id="annotation-title", markup=False)
                with VimScroll(id="annotation-body"):
                    yield Static(self.content, id="annotation-content", markup=False)
        yield MessageHost()

    def on_mount(self) -> None:
        """挂载后聚焦内容区，立即响应 j/k 等 Vim 滚动按键。"""
        self.query_one("#annotation-body", VimScroll).focus()

    def _record_activity(self) -> None:
        """弹窗滚动、按键或关闭交互时通知外部刷新阅读活动时间。"""
        if self.activity is not None:
            self.activity()

    def on_key(self, _event: events.Key) -> None:
        """弹窗内任意键盘滚动或操作均刷新阅读活动时间。"""
        self._record_activity()

    def on_mouse_scroll_up(self, _event: events.MouseScrollUp) -> None:
        """鼠标滚轮上滚时刷新阅读活动时间。"""
        self._record_activity()

    def on_mouse_scroll_down(self, _event: events.MouseScrollDown) -> None:
        """鼠标滚轮下滚时刷新阅读活动时间。"""
        self._record_activity()

    def action_close_modal(self) -> None:
        """刷新活动时间并关闭注释弹窗。"""
        self._record_activity()
        self.dismiss(None)
