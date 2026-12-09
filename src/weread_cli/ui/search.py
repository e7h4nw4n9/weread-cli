"""可复用的顶部防抖搜索输入框与忽略大小写匹配函数。"""

from typing import Self

from textual import events
from textual.app import ComposeResult
from textual.containers import Vertical
from textual.message import Message
from textual.timer import Timer
from textual.widgets import Input


def matches_query(text: str, query: str) -> bool:
    """按忽略大小写的方式判断 text 是否包含 query；空白查询始终匹配。"""
    needle = query.strip().casefold()
    return not needle or needle in text.casefold()


class SearchBar(Vertical):
    """默认隐藏的顶部防抖搜索栏，内部封装输入框并对外发出防抖后的搜索消息。"""

    DEBOUNCE_SECONDS: float = 0.18

    DEFAULT_CSS = """
    SearchBar {
        display: none;
        width: 100%;
        height: auto;
        margin: 0 0 1 0;
    }
    SearchBar > Input {
        width: 100%;
    }
    """

    class Changed(Message):
        """防抖到期或清空关闭后通知宿主按最新关键字过滤内容。"""

        def __init__(self, query: str) -> None:
            """query 为当前生效的搜索关键字。"""
            self.query = query
            super().__init__()

    class Submitted(Message):
        """用户按 Enter 或 ↓ 确认搜索关键字，通知宿主将焦点切回结果区域。"""

    def __init__(
        self,
        *,
        placeholder: str = "搜索…",
        id: str | None = None,
        debounce_seconds: float | None = None,
    ) -> None:
        """placeholder 为空输入时的提示文案，id 为控件标识，debounce_seconds 可选覆写防抖秒数。"""
        super().__init__(id=id)
        self._placeholder = placeholder
        self._debounce_seconds = debounce_seconds
        self._debounce_timer: Timer | None = None
        self._emitted_query = ""

    def compose(self) -> ComposeResult:
        """挂载内部文本输入框。"""
        yield Input(placeholder=self._placeholder)

    def _input(self) -> Input:
        """返回内部实际承接录入的 Input 控件。"""
        return self.query_one(Input)

    @property
    def active(self) -> bool:
        """返回搜索栏当前是否处于展开显示状态。"""
        return bool(self.display)

    @property
    def value(self) -> str:
        """返回当前搜索输入框中的文本内容。"""
        return self._input().value

    @value.setter
    def value(self, text: str) -> None:
        """将内部搜索输入框内容更新为 text。"""
        self._input().value = text

    def focus(self, scroll_visible: bool = True) -> Self:
        """将焦点委托给内部输入框，scroll_visible 控制是否滚入可见区。"""
        self._input().focus(scroll_visible=scroll_visible)
        return self

    def open(self) -> None:
        """在顶部展开搜索栏并将键盘焦点移入输入框。"""
        self.display = True
        self.focus()

    def close(self, *, emit: bool = True) -> bool:
        """取消挂起防抖、清空输入并隐藏，返回是否清除了已生效的非空过滤；emit 为 True 时投递空关键字消息。"""
        self._cancel_debounce()
        field = self._input()
        with field.prevent(Input.Changed):
            field.value = ""
        self.display = False
        had_query = bool(self._emitted_query)
        if had_query:
            self._emitted_query = ""
            if emit:
                self.post_message(self.Changed(""))
        return had_query

    def _cancel_debounce(self) -> None:
        """停止尚未触发的防抖定时器。"""
        if self._debounce_timer is not None:
            self._debounce_timer.stop()
            self._debounce_timer = None

    def _emit_current(self) -> None:
        """若当前输入与上次发出的关键字不同，则通知宿主更新过滤结果。"""
        self._debounce_timer = None
        current = self.value
        if current != self._emitted_query:
            self._emitted_query = current
            self.post_message(self.Changed(current))

    def _flush_debounce(self) -> None:
        """立即冲刷挂起的防抖结果，确保后续焦点切换基于最新关键字。"""
        self._cancel_debounce()
        self._emit_current()

    def on_input_changed(self, event: Input.Changed) -> None:
        """拦截内部输入变化 event 并重置防抖定时器，避免逐字全量重排。"""
        event.stop()
        self._cancel_debounce()
        delay = self.DEBOUNCE_SECONDS if self._debounce_seconds is None else self._debounce_seconds
        self._debounce_timer = self.set_timer(delay, self._emit_current)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        """拦截回车提交 event，立即冲刷过滤结果并通知宿主切回结果列表。"""
        event.stop()
        self._flush_debounce()
        self.post_message(self.Submitted())

    def on_key(self, event: events.Key) -> None:
        """拦截 ↓ 按键 event，立即冲刷过滤结果并通知宿主切回结果列表。"""
        if event.key == "down":
            event.stop()
            event.prevent_default()
            self._flush_debounce()
            self.post_message(self.Submitted())

    def on_unmount(self) -> None:
        """卸载组件时清理未触发的防抖定时器。"""
        self._cancel_debounce()
