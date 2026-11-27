"""阅读与列表导航键位及帮助，提供统一的 Vim 列表移动与滚动能力。"""

from collections.abc import Callable

from textual import events
from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.timer import Timer
from textual.widget import Widget
from textual.widgets import ListView

DOUBLE_G_TIMEOUT_SECONDS = 0.6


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
    """为书架与目录统一提供 Vim 移动、整页/半页翻页及顶底跳转。"""

    BINDINGS = [
        Binding("j", "cursor_down", show=False),
        Binding("k", "cursor_up", show=False),
        Binding("ctrl+f,pagedown", "page_down", show=False),
        Binding("ctrl+b,pageup", "page_up", show=False),
        Binding("ctrl+d", "half_page_down", show=False),
        Binding("ctrl+u", "half_page_up", show=False),
        Binding("G,shift+g,end", "jump_bottom", show=False),
        Binding("home", "jump_top", show=False),
    ]

    _double_g: _DoubleGState | None = None

    def _gg_state(self) -> _DoubleGState:
        """按需创建双键 gg 状态机，保留 ListView 原始构造签名。"""
        if self._double_g is None:
            self._double_g = _DoubleGState(self, self.jump_top)
        return self._double_g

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

    def action_page_down(self) -> None:
        """向下翻一整页。"""
        self.move_by(self._page_step())

    def action_page_up(self) -> None:
        """向上翻一整页。"""
        self.move_by(-self._page_step())

    def action_half_page_down(self) -> None:
        """向下翻半页。"""
        self.move_by(self._half_page_step())

    def action_half_page_up(self) -> None:
        """向上翻半页。"""
        self.move_by(-self._half_page_step())

    def action_jump_top(self) -> None:
        """跳至列表首项。"""
        self.jump_top()

    def action_jump_bottom(self) -> None:
        """跳至列表末项。"""
        self.jump_bottom()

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


class VimScroll(VerticalScroll):
    """为帮助弹窗等长内容区提供统一的 Vim 行/半页/整页与顶底滚动。"""

    BINDINGS = [
        Binding("j", "line_down", show=False),
        Binding("k", "line_up", show=False),
        Binding("ctrl+f,pagedown", "vim_page_down", show=False),
        Binding("ctrl+b,pageup", "vim_page_up", show=False),
        Binding("ctrl+d", "half_page_down", show=False),
        Binding("ctrl+u", "half_page_up", show=False),
        Binding("G,shift+g,end", "jump_bottom", show=False),
        Binding("home", "jump_top", show=False),
    ]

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


READING_BINDINGS = [
    Binding("escape,q", "back", "返回书架", key_display="Esc/q"),
    Binding("t", "catalogue", "目录"),
    Binding("left_square_bracket", "previous_chapter", "上一章", key_display="["),
    Binding("right_square_bracket", "next_chapter", "下一章", key_display="]"),
    Binding("question_mark", "help", "帮助", key_display="?"),
]

LOADING_BINDINGS = [*READING_BINDINGS, Binding("r", "reload", "重试读取")]

GRAPHICS_BINDINGS = [
    *READING_BINDINGS,
    Binding("r", "refresh_chapter", "刷新本章"),
    Binding("s", "sync", "重试同步"),
    Binding("h,left", "previous_page", "上一页", key_display="h/←"),
    Binding("l,right,space", "next_page", "下一页", key_display="l/→/Space"),
    Binding("plus,equals_sign,shift+plus,shift+equals_sign", "font(0.1)", "增大字号", key_display="+"),
    Binding("minus", "font(-0.1)", "缩小字号", key_display="-"),
    Binding("shift+up", "spacing(0.2)", "增大行距", key_display="Shift+↑"),
    Binding("shift+down", "spacing(-0.2)", "缩小行距", key_display="Shift+↓"),
]


def key_help(bindings: list[Binding]) -> str:
    """用实际注册的 bindings 生成帮助，避免宣称未交付的功能可用。"""
    return "\n".join(f"{binding.key_display or binding.key}：{binding.description}" for binding in bindings if binding.show) + "\nCtrl+p：命令面板（退出登录）"
