"""全应用快捷键单一事实源：集中管理各界面绑定、选区键位常量与帮助弹窗元数据。"""

from collections.abc import Sequence
from dataclasses import dataclass

from textual.binding import Binding

from weread_cli.rendering.letter_spacing import LETTER_SPACING_STEP

# ── 应用与弹窗级 Textual 快捷键绑定 ──────────────────────────────────────────────

APP_BINDINGS: tuple[Binding, ...] = (Binding("q", "quit", "退出"),)

LOGIN_BINDINGS: tuple[Binding, ...] = (Binding("escape", "cancel", "取消", priority=True),)

NAVIGATION_LIST_BINDINGS: tuple[Binding, ...] = (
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
LIST_MOTION_KEYS: frozenset[str] = frozenset(
    {"up", "down"}
    | {
        key.strip()
        for binding in NAVIGATION_LIST_BINDINGS
        for key in binding.key.split(",")
        if key.strip()
    }
)

VIM_SCROLL_BINDINGS: tuple[Binding, ...] = (
    Binding("j", "line_down", show=False),
    Binding("k", "line_up", show=False),
    Binding("ctrl+f,pagedown", "vim_page_down", show=False),
    Binding("ctrl+b,pageup", "vim_page_up", show=False),
    Binding("ctrl+d", "half_page_down", show=False),
    Binding("ctrl+u", "half_page_up", show=False),
    Binding("G,shift+g,end", "jump_bottom", show=False),
    Binding("home", "jump_top", show=False),
)

LIBRARY_BINDINGS: tuple[Binding, ...] = (
    Binding("escape", "back", "退出", key_display="Esc", priority=True),
    Binding("q", "back", "退出", key_display="q"),
    Binding("slash", "search", "搜索书名", key_display="/"),
    Binding("R,shift+r", "resume_last_book", "打开上次阅读的书", key_display="R"),
    Binding("r", "refresh", "刷新书架"),
    Binding("question_mark", "help", "帮助", key_display="?"),
)

CATALOGUE_BINDINGS: tuple[Binding, ...] = (
    Binding("escape", "cancel", "取消目录", key_display="Esc", priority=True),
    Binding("q", "cancel", "取消目录", key_display="q"),
    Binding("slash", "search", "搜索章节", key_display="/"),
    Binding("question_mark", "help", "帮助", key_display="?"),
)

READING_BINDINGS: tuple[Binding, ...] = (
    Binding("escape,q", "back", "返回书架", key_display="Esc/q"),
    Binding("t", "catalogue", "目录"),
    Binding("left_square_bracket", "previous_chapter", "上一章", key_display="["),
    Binding("right_square_bracket", "next_chapter", "下一章", key_display="]"),
    Binding("question_mark", "help", "帮助", key_display="?"),
)

LOADING_BINDINGS: tuple[Binding, ...] = (
    *READING_BINDINGS,
    Binding("r", "reload", "重试读取"),
)

GRAPHICS_BINDINGS: tuple[Binding, ...] = (
    *READING_BINDINGS,
    Binding("r", "refresh_chapter", "刷新本章"),
    Binding("s", "sync", "重试同步"),
    Binding("h,left,pageup,shift+space", "previous_page", "上一页", key_display="h/←/PgUp"),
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
)

HELP_MODAL_BINDINGS: tuple[Binding, ...] = (
    Binding("escape", "cancel", "关闭帮助", priority=True),
    Binding("q,question_mark", "close_help", "关闭帮助"),
    Binding("slash", "search", "搜索快捷键", key_display="/"),
)

ANNOTATION_MODAL_BINDINGS: tuple[Binding, ...] = (
    Binding("escape", "close_modal", "关闭注释", priority=True),
    Binding("q,enter", "close_modal", "关闭注释"),
    Binding("h,left", "previous_annotation", "上一条注释", key_display="h/←"),
    Binding("l,right", "next_annotation", "下一条注释", key_display="l/→"),
)

# ── 光标定位态与可视选区态键位常量 ──────────────────────────────────────────────

SELECTION_LEFT_KEYS: tuple[str, ...] = ("h", "left")
SELECTION_RIGHT_KEYS: tuple[str, ...] = ("l", "right")
SELECTION_DOWN_KEYS: tuple[str, ...] = ("j", "down")
SELECTION_UP_KEYS: tuple[str, ...] = ("k", "up")
SELECTION_LINE_START_KEY = "0"
SELECTION_LINE_END_KEY = "$"
SELECTION_WORD_FORWARD_KEY = "w"
SELECTION_WORD_BACKWARD_KEY = "b"
SELECTION_WORD_END_KEY = "e"
SELECTION_PARAGRAPH_BACKWARD_KEY = "{"
SELECTION_PARAGRAPH_FORWARD_KEY = "}"
SELECTION_VIEWPORT_TOP_KEY = "H"
SELECTION_VIEWPORT_MIDDLE_KEY = "M"
SELECTION_VIEWPORT_BOTTOM_KEY = "L"
SELECTION_GOTO_LINE_KEY = "G"
SELECTION_GOTO_PREFIX_KEY = "g"
SELECTION_SWITCH_PAGE_KEY = "tab"

SELECTION_YANK_KEY = "y"
SELECTION_TEXT_OBJECT_INNER_KEY = "i"
SELECTION_TEXT_OBJECT_AROUND_KEY = "a"
SELECTION_TEXT_OBJECT_WORD_KEY = "w"
SELECTION_TEXT_OBJECT_PARAGRAPH_KEY = "p"
SELECTION_VISUAL_TOGGLE_KEY = "ctrl+v"
SELECTION_SWAP_ENDS_KEY = "o"
SELECTION_CURSOR_EXIT_KEYS: tuple[str, ...] = ("v", "q")

# ── 帮助弹窗元数据与构建函数 ─────────────────────────────────────────────────────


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
    HelpEntry("[数字]yy / yiw / yaw / yip / yap", "复制行 / 当前词 / 当前逻辑段落（光标定位态）"),
    HelpEntry(
        "y + 移动键（如 yw/ye/yb/y$/y0/yj/yG/ygg）",
        "按 Vim 移动范围复制文本（支持前后计数，如 2yw/y2w）",
    ),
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
                HelpEntry("h/l 或 ←/→", "注释弹窗内切换上一条/下一条注释"),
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
