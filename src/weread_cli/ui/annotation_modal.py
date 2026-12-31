"""居中自适应书籍注释弹窗，支持长注释 Vim 滚动及纯文本安全展示。"""

from collections.abc import Callable, Sequence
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
        items: Sequence[str] | None = None,
        index: int = 0,
        activity: Callable[[], None] | None = None,
    ) -> None:
        """content 为当前注释纯文本；items 与 index 提供同视口多条注释切换上下文，activity 刷新阅读活动时间。"""
        super().__init__()
        if items:
            self._items = tuple(items)
            self._index = max(0, min(index, len(self._items) - 1))
            self.content = self._items[self._index]
        else:
            self._items = (content,)
            self._index = 0
            self.content = content
        self.activity = activity

    def _title_text(self) -> str:
        """返回包含当前序号与总数的弹窗标题文案。"""
        return f"注释 {self._index + 1}/{len(self._items)}"

    def compose(self) -> ComposeResult:
        """构建居中注释弹窗与可 Vim 滚动的纯文本正文区。"""
        with CenterMiddle():
            with Vertical(id="annotation-dialog"):
                yield Static(self._title_text(), id="annotation-title", markup=False)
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

    def _switch_to(self, target_index: int) -> None:
        """切换到 target_index 对应注释，更新编号与正文并将滚动位置重置回顶部。"""
        if target_index < 0 or target_index >= len(self._items) or target_index == self._index:
            return
        self._index = target_index
        self.content = self._items[self._index]
        self.query_one("#annotation-title", Static).update(self._title_text())
        self.query_one("#annotation-content", Static).update(self.content)
        self.query_one("#annotation-body", VimScroll).scroll_home(animate=False)
        self._record_activity()

    def action_previous_annotation(self) -> None:
        """切换到当前视口内的上一条弹窗注释，首条时停止不循环。"""
        self._switch_to(self._index - 1)

    def action_next_annotation(self) -> None:
        """切换到当前视口内的下一条弹窗注释，末条时停止不循环。"""
        self._switch_to(self._index + 1)

    def action_close_modal(self) -> None:
        """刷新活动时间并关闭注释弹窗。"""
        self._record_activity()
        self.dismiss(None)
