"""阅读中的层级目录弹窗，取消不修改任何阅读位置。"""

from collections.abc import Callable
from textual.app import ComposeResult
from weread_tui.ui.task_messages import MessageHost, TaskNotice
from textual.containers import CenterMiddle, Vertical
from textual.screen import ModalScreen
from textual.widgets import Label, ListItem, ListView, Static

from weread_tui.core.models import Chapter
from weread_tui.ui.help_screen import HelpScreen
from weread_tui.ui.navigation import CATALOGUE_BINDINGS, NavigationList


class CatalogueScreen(ModalScreen[Chapter | None]):
    """仅返回明确选中的章节；下层阅读操作由模态屏隔离。"""

    BINDINGS = [*CATALOGUE_BINDINGS]
    DEFAULT_CSS = """
    CatalogueScreen { align: center middle; }
    CatalogueScreen CenterMiddle { width: 100%; height: 100%; }
    CatalogueScreen #catalogue-dialog {
        width: 75%;
        height: 80%;
        min-width: 32;
        min-height: 12;
        max-width: 90%;
        max-height: 85%;
        border: round $accent;
        background: $surface;
    }
    CatalogueScreen #toc-chapters { height: 1fr; }
    CatalogueScreen Static { height: auto; padding: 0 1; }
    """

    def __init__(self, chapters: list[Chapter], current_uid: str, *, activity: Callable[[], None] | None = None) -> None:
        """chapters 保持原目录顺序和层级，current_uid 决定初始高亮章节。"""
        super().__init__()
        self.chapters = chapters
        self.current_uid = current_uid
        self.activity = activity

    def compose(self) -> ComposeResult:
        """目录只展示章节，Enter 选章，Esc/q 取消。"""
        index = next((index for index, chapter in enumerate(self.chapters) if chapter.uid == self.current_uid), 0)
        with CenterMiddle():
            with Vertical(id="catalogue-dialog"):
                yield Static("目录")
                yield NavigationList(*(ListItem(Label("  " * max(0, chapter.level - 1) + chapter.title, markup=False))
                                       for chapter in self.chapters), initial_index=index, id="toc-chapters")
        yield MessageHost()

    def on_mount(self) -> None:
        """将键盘焦点交给目录列表。"""
        self.query_one("#toc-chapters", ListView).focus()

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        """event 指定用户明确选择的章节，包括当前章重新从起点阅读。"""
        if self.activity is not None:
            self.activity()
        self.dismiss(self.chapters[event.index])

    def action_cancel(self) -> None:
        """返回原图形页，不触发切章或保存。"""
        if self.activity is not None:
            self.activity()
        self.dismiss(None)

    def action_help(self) -> None:
        """打开居中模块化帮助弹窗并将目录模块置顶。"""
        if self.activity is not None:
            self.activity()
        self.app.push_screen(HelpScreen(current_module="catalogue", activity=self.activity))

    def on_list_view_highlighted(self, event: ListView.Highlighted) -> None:
        """目录高亮操作刷新活动时间，继续使用打开前正文的内容量。"""
        if self.activity is not None:
            self.activity()
