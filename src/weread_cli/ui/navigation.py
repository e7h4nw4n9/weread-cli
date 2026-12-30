"""列表导航与可滚动内容区控件，提供统一的 Vim 列表移动与滚动能力。"""

from collections.abc import Callable
from typing import ClassVar

from textual import events
from textual.await_remove import AwaitRemove
from textual.binding import BindingType
from textual.containers import VerticalScroll
from textual.message import Message
from textual.timer import Timer
from textual.widget import Widget
from textual.widgets import ListView

from weread_cli.ui.keybindings import (
    LIST_MOTION_KEYS,
    NAVIGATION_LIST_BINDINGS,
    VIM_SCROLL_BINDINGS,
)
from weread_cli.ui.vim_prefix import DOUBLE_G_TIMEOUT_SECONDS, VimPrefixState

# 全应用非阅读页面统一的竖直滚动条宽度（列）及内容右侧避让留白（列）。
VERTICAL_SCROLLBAR_WIDTH = 1
SCROLLBAR_CONTENT_GAP = 1


class _DoubleGState:
    """追踪双键 gg 跳顶状态；超时或按下其他键立即复位且不拦截后续按键。"""

    def __init__(self, widget: Widget, on_jump_top: Callable[[], None]) -> None:
        """widget 为挂载定时器的目标控件，on_jump_top 在连续两次按下 g 时触发。"""
        self._widget = widget
        self._on_jump_top = on_jump_top
        self._pending = False
        self._timer: Timer | None = None

    def handle_key(self, event: events.Key) -> None:
        """处理按键事件 event：首按 g 进入挂起态，连按 g 跳顶，其他键直接放行。"""
        if event.key == "g":
            if self._pending:
                self.reset()
                self._on_jump_top()
                event.stop()
                event.prevent_default()
            else:
                self._pending = True
                if self._timer is not None:
                    self._timer.stop()
                self._timer = self._widget.set_timer(DOUBLE_G_TIMEOUT_SECONDS, self.reset)
                event.stop()
        elif self._pending:
            self.reset()

    def reset(self) -> None:
        """复位挂起态并停止超时定时器。"""
        self._pending = False
        if self._timer is not None:
            self._timer.stop()
            self._timer = None


class NavigationList(ListView):
    """为书架与目录统一提供 Vim 移动、{count} 数字前缀、整页/半页翻页及顶底跳转。"""

    class PrefixChanged(Message):
        """列表挂起的数字或单键 g 前缀文本变化时派发给宿主屏幕更新 showcmd。"""

        def __init__(self, text: str) -> None:
            """text 为当前挂起的前缀字符串，空串表示已清空。"""
            super().__init__()
            self.text = text

    BINDINGS: ClassVar[list[BindingType]] = [*NAVIGATION_LIST_BINDINGS]

    # textual-ansi 中 ListView 默认 $block-hover-background (#00000019) 与 ansi_default 混合后会退化为纯黑 #000000；
    # 禁用悬停背景并按顺序重申失焦/聚焦选中态，避免鼠标停留在可视首行并滚动列表时持续出现黑底。
    DEFAULT_CSS = f"""
    NavigationList {{
        scrollbar-size-vertical: {VERTICAL_SCROLLBAR_WIDTH};
    }}
    NavigationList > ListItem {{
        padding-right: {SCROLLBAR_CONTENT_GAP};
    }}
    NavigationList > ListItem.-hovered {{
        background: transparent;
    }}
    NavigationList > ListItem.-highlight {{
        background: $block-cursor-blurred-background;
    }}
    NavigationList:focus > ListItem.-highlight {{
        background: $block-cursor-background;
    }}
    """

    _prefix_state: VimPrefixState | None = None

    def _prefix(self) -> VimPrefixState:
        """按需创建可复用 Vim 前缀状态机，保留 ListView 原始构造签名。"""
        if self._prefix_state is None:
            self._prefix_state = VimPrefixState(
                self.set_timer,
                on_change=self._notify_prefix_changed,
            )
        return self._prefix_state

    def _notify_prefix_changed(self, text: str) -> None:
        """向宿主屏幕投递挂起前缀变化消息。"""
        if self.is_attached:
            self.post_message(self.PrefixChanged(text))

    def _consume_count(self) -> int | None:
        """消费当前挂起计数（若有）并复位状态机。"""
        if self._prefix_state is None:
            return None
        return self._prefix_state.consume_count()

    def cancel_prefix(self) -> bool:
        """显式取消挂起的数字或单键 g 前缀，返回此前是否存在挂起状态。"""
        if self._prefix_state is None:
            return False
        return self._prefix_state.reset()

    def clear(self) -> AwaitRemove:
        """重建或清空列表内容时同步复位挂起前缀。"""
        self.cancel_prefix()
        return super().clear()

    def _page_step(self) -> int:
        """返回整页翻页步长，至少移动一项。"""
        return max(1, self.size.height - 1)

    def _half_page_step(self) -> int:
        """返回半页翻页步长，至少移动一项。"""
        return max(1, self.size.height // 2)

    def move_by(self, offset: int) -> None:
        """按偏移量 offset 移动选中项，严格钳制在合法索引范围内并滚动可见。"""
        count = len(self.children)
        if count == 0:
            return
        current = 0 if self.index is None else self.index
        target = max(0, min(count - 1, current + offset))
        self.index = target
        self.scroll_to_widget(self.children[target], animate=False)

    def jump_to_line(self, line_number: int) -> None:
        """按 1-based 绝对行号 line_number 直达目标项并钳制在合法范围。"""
        count = len(self.children)
        if count == 0:
            return
        target = max(0, min(count - 1, line_number - 1))
        self.index = target
        self.scroll_to_widget(self.children[target], animate=False)

    def jump_top(self) -> None:
        """跳至首项并滚动到顶部可见位置。"""
        if not self.children:
            return
        self.index = 0
        self.scroll_to_widget(self.children[0], animate=False)

    def jump_bottom(self) -> None:
        """跳至末项并滚动到底部可见位置。"""
        if not self.children:
            return
        last = len(self.children) - 1
        self.index = last
        self.scroll_to_widget(self.children[last], animate=False)

    def action_cursor_down(self) -> None:
        """向下移动 {count} 行（缺省 1 行）。"""
        count = self._consume_count() or 1
        self.move_by(count)

    def action_cursor_up(self) -> None:
        """向上移动 {count} 行（缺省 1 行）。"""
        count = self._consume_count() or 1
        self.move_by(-count)

    def action_page_down(self) -> None:
        """向下翻 {count} 个整页（缺省 1 页）。"""
        count = self._consume_count() or 1
        self.move_by(self._page_step() * count)

    def action_page_up(self) -> None:
        """向上翻 {count} 个整页（缺省 1 页）。"""
        count = self._consume_count() or 1
        self.move_by(-self._page_step() * count)

    def action_half_page_down(self) -> None:
        """向下翻 {count} 个半页（缺省 1 半页）。"""
        count = self._consume_count() or 1
        self.move_by(self._half_page_step() * count)

    def action_half_page_up(self) -> None:
        """向上翻 {count} 个半页（缺省 1 半页）。"""
        count = self._consume_count() or 1
        self.move_by(-self._half_page_step() * count)

    def action_jump_line_or_bottom(self) -> None:
        """有数字前缀时按 1-based 绝对行号直达，无前缀时跳至末项。"""
        count = self._consume_count()
        if count is not None:
            self.jump_to_line(count)
        else:
            self.jump_bottom()

    def action_jump_top(self) -> None:
        """清空挂起前缀并跳至列表首项。"""
        self.cancel_prefix()
        self.jump_top()

    def action_jump_bottom(self) -> None:
        """清空挂起前缀并跳至列表末项。"""
        self.cancel_prefix()
        self.jump_bottom()

    def on_key(self, event: events.Key) -> None:
        """处理数字前缀与双键 gg；非动作键先清空前缀再放行不吞键。"""
        if event.key == "g":
            triggered, count = self._prefix().feed_g()
            event.stop()
            event.prevent_default()
            if triggered:
                if count is not None:
                    self.jump_to_line(count)
                else:
                    self.jump_top()
            return
        if len(event.key) == 1 and "0" <= event.key <= "9":
            if self._prefix().feed_digit(event.key):
                event.stop()
                event.prevent_default()
            return
        if event.key in LIST_MOTION_KEYS or event.key == "escape":
            return
        self.cancel_prefix()

    def on_blur(self) -> None:
        """失焦时复位挂起的数字或单键 g 前缀。"""
        self.cancel_prefix()

    def on_unmount(self) -> None:
        """卸载时停止未触发的前缀超时定时器。"""
        self.cancel_prefix()


class VimScroll(VerticalScroll):
    """为帮助弹窗等长内容区提供统一的 Vim 行/半页/整页与顶底滚动。"""

    BINDINGS: ClassVar[list[BindingType]] = [*VIM_SCROLL_BINDINGS]

    DEFAULT_CSS = f"""
    VimScroll {{
        scrollbar-size-vertical: {VERTICAL_SCROLLBAR_WIDTH};
    }}
    """

    _double_g: _DoubleGState | None = None

    def _gg_state(self) -> _DoubleGState:
        """按需创建双键 gg 状态机，保留 VerticalScroll 原始构造签名。"""
        if self._double_g is None:
            self._double_g = _DoubleGState(self, self.action_jump_top)
        return self._double_g

    def action_line_down(self) -> None:
        """向下滚动一行。"""
        self.scroll_relative(y=1, animate=False)

    def action_line_up(self) -> None:
        """向上滚动一行。"""
        self.scroll_relative(y=-1, animate=False)

    def action_vim_page_down(self) -> None:
        """向下滚动一整页。"""
        self.scroll_relative(y=max(1, self.size.height - 1), animate=False)

    def action_vim_page_up(self) -> None:
        """向上滚动一整页。"""
        self.scroll_relative(y=-max(1, self.size.height - 1), animate=False)

    def action_half_page_down(self) -> None:
        """向下滚动半页。"""
        self.scroll_relative(y=max(1, self.size.height // 2), animate=False)

    def action_half_page_up(self) -> None:
        """向上滚动半页。"""
        self.scroll_relative(y=-max(1, self.size.height // 2), animate=False)

    def action_jump_top(self) -> None:
        """直接滚动至顶部。"""
        self.scroll_home(animate=False)

    def action_jump_bottom(self) -> None:
        """直接滚动至底部。"""
        self.scroll_end(animate=False)

    def on_key(self, event: events.Key) -> None:
        """识别双键 gg 跳顶，其他按键交由默认绑定继续处理。"""
        self._gg_state().handle_key(event)

    def on_blur(self) -> None:
        """失焦时复位挂起的单键 g 状态。"""
        if self._double_g is not None:
            self._double_g.reset()

    def on_unmount(self) -> None:
        """卸载时停止未触发的 gg 复位定时器。"""
        if self._double_g is not None:
            self._double_g.reset()
