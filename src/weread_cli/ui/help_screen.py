"""居中自适应模块化快捷键帮助弹窗，支持当前模块置顶、Vim 滚动与顶部防抖搜索。"""

from collections.abc import Callable, Sequence
from typing import ClassVar

from textual.app import ComposeResult
from textual.binding import BindingType
from textual.containers import CenterMiddle, Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widget import Widget
from textual.widgets import Static

from weread_cli.ui.keybindings import HELP_MODAL_BINDINGS, HelpSection, build_help_sections
from weread_cli.ui.navigation import SCROLLBAR_CONTENT_GAP, VimScroll
from weread_cli.ui.search import SearchBar, matches_query
from weread_cli.ui.task_messages import MessageHost


def filter_help_sections(sections: Sequence[HelpSection], query: str) -> list[HelpSection]:
    """按关键字 query 忽略大小写过滤帮助模块 sections；模块名命中时保留该模块全部条目。"""
    if not query.strip():
        return list(sections)
    filtered: list[HelpSection] = []
    for section in sections:
        if matches_query(section.title, query):
            filtered.append(section)
            continue
        matched = tuple(
            entry
            for entry in section.entries
            if matches_query(entry.key, query) or matches_query(entry.description, query)
        )
        if matched:
            filtered.append(HelpSection(section.module_id, section.title, matched))
    return filtered


class HelpScreen(ModalScreen[None]):
    """按功能模块分组展示真实快捷键的居中模态弹窗。"""

    BINDINGS: ClassVar[list[BindingType]] = [*HELP_MODAL_BINDINGS]

    DEFAULT_CSS = f"""
    HelpScreen {{ align: center middle; }}
    HelpScreen CenterMiddle {{ width: 100%; height: 100%; }}
    HelpScreen #help-dialog {{
        width: 78%;
        height: 80%;
        min-width: 36;
        min-height: 14;
        max-width: 92%;
        max-height: 86%;
        border: round $accent;
        background: $surface;
        padding: 1 1 1 2;
    }}
    HelpScreen #help-title {{
        width: 100%;
        height: auto;
        text-style: bold;
        margin: 0 0 1 0;
        padding-right: {SCROLLBAR_CONTENT_GAP};
    }}
    HelpScreen #help-search {{
        margin-right: {SCROLLBAR_CONTENT_GAP};
    }}
    HelpScreen #help-body {{
        width: 100%;
        height: 1fr;
    }}
    HelpScreen #help-empty {{
        width: 100%;
        height: 1fr;
        content-align: center middle;
        display: none;
        padding-right: {SCROLLBAR_CONTENT_GAP};
    }}
    HelpScreen .help-section {{
        width: 100%;
        height: auto;
        margin: 0 0 1 0;
        padding-right: {SCROLLBAR_CONTENT_GAP};
    }}
    HelpScreen .help-section-title {{
        width: 100%;
        height: auto;
        text-style: bold underline;
    }}
    HelpScreen .help-section-title.-current {{
        color: $accent;
    }}
    HelpScreen .help-entry {{
        width: 100%;
        height: auto;
    }}
    HelpScreen .help-key {{
        width: 38%;
        min-width: 12;
        max-width: 28;
        height: auto;
        text-style: bold;
    }}
    HelpScreen .help-desc {{
        width: 1fr;
        height: auto;
    }}
    """

    def __init__(
        self,
        current_module: str | None = None,
        *,
        activity: Callable[[], None] | None = None,
    ) -> None:
        """current_module 指定置顶标注的当前页面模块，activity 在阅读中打开帮助时刷新阅读活动时间。"""
        super().__init__()
        self.current_module = current_module
        self.activity = activity
        self._sections = build_help_sections(current_module)
        self._query = ""

    def compose(self) -> ComposeResult:
        """居中构建帮助弹窗、顶部隐藏搜索栏、可滚动模块区与空态提示。"""
        with CenterMiddle():
            with Vertical(id="help-dialog"):
                yield Static("快捷键帮助", id="help-title", markup=False)
                yield SearchBar(placeholder="搜索模块、按键或说明…", id="help-search")
                with VimScroll(id="help-body"):
                    yield from self._build_section_widgets(self._sections)
                yield Static("未找到匹配的快捷键。", id="help-empty", markup=False)
        yield MessageHost()

    def on_mount(self) -> None:
        """挂载后聚焦内容区，立即响应 Vim 滚动按键。"""
        self.query_one("#help-body", VimScroll).focus()

    def _build_section_widgets(self, sections: Sequence[HelpSection]) -> list[Widget]:
        """将帮助模块列表 sections 转换为可挂载的分组控件。"""
        widgets: list[Widget] = []
        for section in sections:
            is_current = section.module_id == self.current_module
            title_text = f"{section.title} (当前页面)" if is_current else section.title
            title_classes = "help-section-title -current" if is_current else "help-section-title"
            rows: list[Widget] = [Static(title_text, classes=title_classes, markup=False)]
            for entry in section.entries:
                rows.append(
                    Horizontal(
                        Static(entry.key, classes="help-key", markup=False),
                        Static(entry.description, classes="help-desc", markup=False),
                        classes="help-entry",
                    )
                )
            widgets.append(Vertical(*rows, classes="help-section"))
        return widgets

    async def _render_sections(self) -> None:
        """按当前搜索关键字重绘帮助内容区或切换空态提示。"""
        if not self.is_attached or not self.app.is_running:
            return
        filtered = filter_help_sections(self._sections, self._query)
        body = self.query_one("#help-body", VimScroll)
        empty = self.query_one("#help-empty", Static)
        await body.remove_children()
        if not self.is_attached or not self.app.is_running:
            return
        if filtered:
            await body.mount_all(self._build_section_widgets(filtered))
            body.scroll_home(animate=False)
            body.display = True
            empty.display = False
        else:
            body.display = False
            empty.display = True

    def _record_activity(self) -> None:
        """帮助弹窗交互时通知外部刷新阅读活动时间。"""
        if self.activity is not None:
            self.activity()

    def action_search(self) -> None:
        """在帮助弹窗顶部展开并聚焦防抖搜索框。"""
        self._record_activity()
        self.query_one("#help-search", SearchBar).open()

    async def on_search_bar_changed(self, event: SearchBar.Changed) -> None:
        """收到防抖搜索事件 event 后过滤并更新帮助内容。"""
        if event.query == self._query:
            return
        self._query = event.query
        await self._render_sections()

    def on_search_bar_submitted(self) -> None:
        """搜索框按 Enter 或 ↓ 后将焦点切回帮助内容区以便滚动查阅。"""
        body = self.query_one("#help-body", VimScroll)
        if body.display:
            body.focus()

    async def action_cancel(self) -> None:
        """搜索框展开时先清空并关闭搜索恢复全部模块；否则关闭帮助弹窗。"""
        self._record_activity()
        search = self.query_one("#help-search", SearchBar)
        if search.active:
            had_query = search.close(emit=False)
            if had_query or self._query:
                self._query = ""
                await self._render_sections()
            self.query_one("#help-body", VimScroll).focus()
            return
        self.dismiss(None)

    def action_close_help(self) -> None:
        """在非搜索输入状态下直接关闭帮助弹窗。"""
        self._record_activity()
        self.dismiss(None)
