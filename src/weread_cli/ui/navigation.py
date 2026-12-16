"""阅读与列表导航键位及帮助，提供统一的 Vim 列表移动与滚动能力。"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import ClassVar

from textual import events
from textual.await_remove import AwaitRemove
from textual.binding import Binding, BindingType
from textual.containers import VerticalScroll
from textual.message import Message
from textual.timer import Timer
from textual.widget import Widget
from textual.widgets import ListView

from weread_cli.rendering.letter_spacing import LETTER_SPACING_STEP
from weread_cli.ui.vim_prefix import DOUBLE_G_TIMEOUT_SECONDS, VimPrefixState

_NAVIGATION_LIST_BINDINGS: tuple[Binding, ...] = (
    Binding("j", "cursor_down", show=False),
    Binding("k", "cursor_up", show=False),
    Binding("ctrl+f,pagedown", "page_down", show=False),
    Binding("ctrl+b,pageup", "page_up", show=False),
    Binding("ctrl+d", "half_page_down", show=False),
    Binding("ctrl+u", "half_page_up", show=False),
    Binding("G,shift+g", "jump_line_or_bottom", show=False),
    Binding("end", "jump_bottom", show=False),
    Binding("home", "jump_top", show=False),
)
# 由真实列表移动绑定自动派生（附加 ListView 原生 up/down），避免键位表与前缀清理漂移。
_LIST_MOTION_KEYS: frozenset[str] = frozenset(
    {"up", "down"}
    | {
        key.strip()
        for binding in _NAVIGATION_LIST_BINDINGS
        for key in binding.key.split(",")
        if key.strip()
    }
)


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

    BINDINGS: ClassVar[list[BindingType]] = [*_NAVIGATION_LIST_BINDINGS]

    # textual-ansi 中 ListView 默认 $block-hover-background (#00000019) 与 ansi_default 混合后会退化为纯黑 #000000；
    # 禁用悬停背景并按顺序重申失焦/聚焦选中态，避免鼠标停留在可视首行并滚动列表时持续出现黑底。
    DEFAULT_CSS = """
    NavigationList > ListItem.-hovered {
        background: transparent;
    }
    NavigationList > ListItem.-highlight {
        background: $block-cursor-blurred-background;
    }
    NavigationList:focus > ListItem.-highlight {
        background: $block-cursor-background;
    }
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
        if event.key in _LIST_MOTION_KEYS or event.key == "escape":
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
    HelpEntry("[数字]j/k 或 ↑/↓", "向下/向上移动（支持数字前缀步长）"),
    HelpEntry("[数字]Ctrl+f / Ctrl+b", "向下/向上翻整页（兼容 PageDown/PageUp，支持倍数）"),
    HelpEntry("[数字]Ctrl+d / Ctrl+u", "向下/向上翻半页（支持倍数）"),
    HelpEntry("[数字]gg / Home", "跳至指定序号或顶部"),
    HelpEntry("[数字]G / End", "跳至指定序号或底部"),
)

LIBRARY_BINDINGS = [
    Binding("escape", "back", "退出", key_display="Esc", priority=True),
    Binding("q", "back", "退出", key_display="q"),
    Binding("slash", "search", "搜索书名", key_display="/"),
    Binding("R,shift+r", "resume_last_book", "打开上次阅读的书", key_display="R"),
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
    Binding("h,left,b,pageup,shift+space", "previous_page", "上一页", key_display="h/←/b/PgUp"),
    Binding("l,right,space,pagedown", "next_page", "下一页", key_display="l/→/Space/PgDn"),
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
    Binding("R,shift+r", "reset_layout", "还原默认排版", key_display="R"),
    Binding("c", "select_annotation", "选取注释"),
    Binding("ctrl+o,backspace", "jump_back", "返回原位置", key_display="Ctrl+o/Backspace"),
    Binding("v", "enter_cursor_mode", "光标定位"),
    Binding("ctrl+v", "enter_visual_mode", "可视选区", key_display="Ctrl+v"),
]

GLOBAL_HELP_ENTRIES: tuple[HelpEntry, ...] = (
    *LIST_NAVIGATION_ENTRIES,
    HelpEntry("/", "在书架、目录或帮助弹窗顶部展开搜索框"),
    HelpEntry("Enter / ↓", "搜索框内切回结果列表或帮助内容区"),
    HelpEntry("?", "打开或关闭居中快捷键帮助弹窗"),
    HelpEntry("Esc", "依次取消挂起的数字/g 前缀、清空并关闭搜索，或返回/关闭当前弹窗"),
    HelpEntry("q", "退出应用、返回书架或关闭当前弹窗（非输入状态）"),
    HelpEntry("Ctrl+p", "命令面板（书架或阅读页可退出登录）"),
)

SELECTION_HELP_ENTRIES: tuple[HelpEntry, ...] = (
    HelpEntry("[数字]h/j/k/l 或 方向键", "光标定位/可视选区态内移动光标（支持数字前缀步长）"),
    HelpEntry("0 / $ / w / b / e", "行首/行尾与中英文词首/词尾跳转（光标/选区态）"),
    HelpEntry("{ / } / H / M / L", "按段上下跳转与视口顶/中/底行跳转（光标/选区态）"),
    HelpEntry("gg / [数字]G / G", "跳至可见屏首行、指定行或末行（光标/选区态）"),
    HelpEntry("Tab", "双页对开模式下在左页与右页间一键切换光标（光标/选区态）"),
    HelpEntry("[数字]yy / yip / yap", "复制当前行（或多行）/ 当前逻辑段落（光标定位态）"),
    HelpEntry("o / y", "交换选区首尾端点 / 复制选中文本并退出（可视选区态）"),
    HelpEntry("Esc", "依次清除挂起前缀、退回光标定位态或退出普通阅读态"),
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
                HelpEntry("Enter / 双击", "打开选中书籍"),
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
            (
                *_entries_from_bindings(GRAPHICS_BINDINGS, exclude_actions=_COMMON_HELP_ACTIONS),
                *SELECTION_HELP_ENTRIES,
            ),
        ),
        HelpSection("global", "通用", GLOBAL_HELP_ENTRIES),
    ]
    if current_module is None:
        return sections
    pinned = [section for section in sections if section.module_id == current_module]
    others = [section for section in sections if section.module_id != current_module]
    return [*pinned, *others]
