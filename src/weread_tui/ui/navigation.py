"""阅读导航键位与帮助，未交付的 a、/、逗号 不注册动作或提示。"""

from textual.binding import Binding
from textual.widgets import ListView


class NavigationList(ListView):
    """为书架与目录统一添加 Vim 风格移动键。"""

    BINDINGS = [Binding("j", "cursor_down", show=False), Binding("k", "cursor_up", show=False)]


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
