"""阅读与列表导航键位及帮助，提供统一的 Vim 列表移动与滚动能力。"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import ClassVar

from textual import events
from textual.binding import Binding, BindingType
from textual.containers import VerticalScroll
from textual.timer import Timer
from textual.widget import Widget
from textual.widgets import ListView

from weread_tui.rendering.letter_spacing import LETTER_SPACING_STEP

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

    BINDINGS: ClassVar[list[BindingType]] = [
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

    BINDINGS: ClassVar[list[BindingType]] = [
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


@dataclass(frozen=True)
class HelpEntry:
    """单条快捷键帮助项，记录展示按键 key 与中文说明 description。"""

    key: str
    description: str


@dataclass(frozen=True)
class HelpSection:
    """按功能模块分组的快捷键帮助节。"""

    module_id: str
    title: str
    entries: tuple[HelpEntry, ...]


LIST_NAVIGATION_ENTRIES: tuple[HelpEntry, ...] = (
    HelpEntry("j/k 或 ↑/↓", "向下/向上移动"),
    HelpEntry("Ctrl+f / Ctrl+b", "向下/向上翻整页（兼容 PageDown/PageUp）"),
    HelpEntry("Ctrl+d / Ctrl+u", "向下/向上翻半页"),
    HelpEntry("gg / Home", "跳至顶部"),
    HelpEntry("G / End", "跳至底部"),
)

LIBRARY_BINDINGS = [
    Binding("escape", "back", "退出", key_display="Esc", priority=True),
    Binding("q", "back", "退出", key_display="q"),
    Binding("slash", "search", "搜索书名", key_display="/"),
    Binding("r", "refresh", "刷新书架"),
    Binding("question_mark", "help", "帮助", key_display="?"),
]

CATALOGUE_BINDINGS = [
    Binding("escape", "cancel", "取消目录", key_display="Esc", priority=True),
    Binding("q", "cancel", "取消目录", key_display="q"),
    Binding("slash", "search", "搜索章节", key_display="/"),
    Binding("question_mark", "help", "帮助", key_display="?"),
]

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
    Binding(
        "plus,equals_sign,shift+plus,shift+equals_sign", "font(0.1)", "增大字号", key_display="+"
    ),
    Binding("minus", "font(-0.1)", "缩小字号", key_display="-"),
    Binding("shift+up", "spacing(0.2)", "增大行距", key_display="Shift+↑"),
    Binding("shift+down", "spacing(-0.2)", "缩小行距", key_display="Shift+↓"),
    Binding(
        "shift+right", f"letter_spacing({LETTER_SPACING_STEP})", "增大字间距", key_display="Shift+→"
    ),
    Binding(
        "shift+left", f"letter_spacing({-LETTER_SPACING_STEP})", "减小字间距", key_display="Shift+←"
    ),
    Binding("c", "select_annotation", "选取注释"),
    Binding("ctrl+o,backspace", "jump_back", "返回原位置", key_display="Ctrl+o/Backspace"),
]

GLOBAL_HELP_ENTRIES: tuple[HelpEntry, ...] = (
    *LIST_NAVIGATION_ENTRIES,
    HelpEntry("/", "在书架、目录或帮助弹窗顶部展开搜索框"),
    HelpEntry("Enter / ↓", "搜索框内切回结果列表或帮助内容区"),
    HelpEntry("?", "打开或关闭居中快捷键帮助弹窗"),
    HelpEntry("Esc", "搜索展开时清空并关闭搜索；否则返回或关闭当前弹窗"),
    HelpEntry("q", "退出应用、返回书架或关闭当前弹窗（非输入状态）"),
    HelpEntry("Ctrl+p", "命令面板（书架或阅读页可退出登录）"),
)

_COMMON_HELP_ACTIONS = frozenset({"back", "cancel", "search", "help"})


def _binding_key_display(binding: Binding) -> str:
    """返回单个绑定 binding 用于帮助展示的按键文案。"""
    if binding.key_display:
        return binding.key_display
    return "Esc" if binding.key == "escape" else binding.key


def _entries_from_bindings(
    bindings: Sequence[Binding],
    *,
    exclude_actions: frozenset[str] = frozenset(),
) -> tuple[HelpEntry, ...]:
    """从真实注册的 bindings 生成帮助条目，排除已归入通用模块的 exclude_actions 并合并同动作按键。"""
    grouped: dict[tuple[str, str], list[str]] = {}
    for binding in bindings:
        if not binding.show or binding.action in exclude_actions:
            continue
        identity = (binding.action, binding.description)
        display = _binding_key_display(binding)
        keys = grouped.setdefault(identity, [])
        if display not in keys:
            keys.append(display)
    return tuple(
        HelpEntry("/".join(keys), description) for (_, description), keys in grouped.items()
    )


def build_help_sections(current_module: str | None = None) -> list[HelpSection]:
    """从各界面真实快捷键定义生成全部帮助模块；若提供 current_module 则将其置顶。"""
    sections = [
        HelpSection(
            "library",
            "书架",
            (
                HelpEntry("Enter", "打开选中书籍"),
                *_entries_from_bindings(LIBRARY_BINDINGS, exclude_actions=_COMMON_HELP_ACTIONS),
            ),
        ),
        HelpSection(
            "catalogue",
            "目录",
            (
                HelpEntry("Enter", "从选中章节起点阅读"),
                *_entries_from_bindings(CATALOGUE_BINDINGS, exclude_actions=_COMMON_HELP_ACTIONS),
            ),
        ),
        HelpSection(
            "graphics",
            "图形阅读",
            _entries_from_bindings(GRAPHICS_BINDINGS, exclude_actions=_COMMON_HELP_ACTIONS),
        ),
        HelpSection("global", "通用", GLOBAL_HELP_ENTRIES),
    ]
    if current_module is None:
        return sections
    pinned = [section for section in sections if section.module_id == current_module]
    others = [section for section in sections if section.module_id != current_module]
    return [*pinned, *others]
