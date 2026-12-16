"""阅读中的层级目录弹窗，取消不修改任何阅读位置。"""

from collections.abc import Callable
from typing import ClassVar

from textual.app import ComposeResult
from textual.binding import BindingType
from textual.containers import CenterMiddle, Vertical
from textual.screen import ModalScreen
from textual.widgets import Label, ListItem, ListView, Static

from weread_cli.core.models import Chapter
from weread_cli.ui.command_hint import CommandHint
from weread_cli.ui.help_screen import HelpScreen
from weread_cli.ui.keybindings import CATALOGUE_BINDINGS
from weread_cli.ui.navigation import NavigationList
from weread_cli.ui.search import SearchBar, matches_query
from weread_cli.ui.task_messages import MessageHost


class CatalogueScreen(ModalScreen[Chapter | None]):
    """仅返回明确选中的章节；下层阅读操作由模态屏隔离。"""

    BINDINGS: ClassVar[list[BindingType]] = [*CATALOGUE_BINDINGS]
    DEFAULT_CSS = """
    CatalogueScreen { align: center middle; layers: base overlay; }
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
    CatalogueScreen #catalogue-empty {
        width: 100%;
        height: 1fr;
        content-align: center middle;
    }
    """

    def __init__(
        self,
        chapters: list[Chapter],
        current_uid: str,
        *,
        activity: Callable[[], None] | None = None,
    ) -> None:
        """chapters 保持原目录顺序和层级，current_uid 决定初始高亮章节，activity 用于刷新阅读活动状态。"""
        super().__init__()
        self.chapters = chapters
        self.visible_chapters: list[Chapter] = list(chapters)
        self.current_uid = current_uid
        self.activity = activity
        self.search_query = ""

    @staticmethod
    def _chapter_item(chapter: Chapter) -> ListItem:
        """按 chapter 的层级生成带缩进的目录列表项。"""
        return ListItem(Label("  " * max(0, chapter.level - 1) + chapter.title, markup=False))

    def _current_index(self) -> int:
        """返回当前章节在 visible_chapters 中的索引，缺失时回退为首项。"""
        return next(
            (
                index
                for index, chapter in enumerate(self.visible_chapters)
                if chapter.uid == self.current_uid
            ),
            0,
        )

    def _record_activity(self) -> None:
        """目录交互时通知外部刷新阅读活动时间。"""
        if self.activity is not None:
            self.activity()

    def compose(self) -> ComposeResult:
        """目录展示标题、顶部隐藏搜索框、空态提示与章节列表；Enter 选章，Esc/q 取消。"""
        index = self._current_index()
        with CenterMiddle():
            with Vertical(id="catalogue-dialog"):
                yield Static("目录")
                yield SearchBar(placeholder="搜索章节…", id="catalogue-search")
                empty = Static("未找到匹配的章节。", id="catalogue-empty", markup=False)
                empty.display = False
                yield empty
                yield NavigationList(
                    *(self._chapter_item(chapter) for chapter in self.visible_chapters),
                    initial_index=index,
                    id="toc-chapters",
                )
        yield MessageHost()
        yield CommandHint(
            id="command-hint",
            bottom_inset=1 if getattr(self.app, "debug_mode", False) else 0,
        )

    def on_mount(self) -> None:
        """将键盘焦点交给目录列表。"""
        self.query_one("#toc-chapters", ListView).focus()

    def on_resize(self) -> None:
        """窗口缩放时同步重算右下角按需命令提示位置。"""
        self.query_one("#command-hint", CommandHint).reposition()

    def on_navigation_list_prefix_changed(self, event: NavigationList.PrefixChanged) -> None:
        """同步右下角按需命令前缀提示浮层。"""
        self.query_one("#command-hint", CommandHint).set_prefix(event.text)

    async def apply_chapter_filter(self) -> None:
        """按当前搜索关键字忽略大小写过滤章节并保留缩进层级，批量刷新目录列表。"""
        if not self.is_attached or not self.app.is_running:
            return
        toc = self.query_one("#toc-chapters", ListView)
        empty = self.query_one("#catalogue-empty", Static)
        self.visible_chapters = [
            chapter for chapter in self.chapters if matches_query(chapter.title, self.search_query)
        ]
        items = [self._chapter_item(chapter) for chapter in self.visible_chapters]
        await toc.clear()
        if not self.is_attached or not self.app.is_running:
            return
        if items:
            await toc.extend(items)
            if not self.is_attached or not self.app.is_running:
                return
            target = 0 if self.search_query.strip() else self._current_index()
            toc.index = target
            toc.scroll_to_widget(toc.children[target], animate=False)
        toc.display = bool(self.visible_chapters)
        empty.display = not self.visible_chapters

    async def on_search_bar_changed(self, event: SearchBar.Changed) -> None:
        """按防抖后的关键字 event.query 实时过滤目录章节。"""
        self._record_activity()
        if event.query == self.search_query:
            return
        self.search_query = event.query
        await self.apply_chapter_filter()

    def on_search_bar_submitted(self) -> None:
        """搜索框确认后，若存在匹配章节则将焦点切回目录列表。"""
        self._record_activity()
        if self.visible_chapters:
            self.query_one("#toc-chapters", ListView).focus()

    def action_search(self) -> None:
        """在目录弹窗顶部展开并聚焦防抖搜索框。"""
        self._record_activity()
        self.query_one("#catalogue-search", SearchBar).open()

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        """event 指定用户在当前可见目录中明确选择的章节，包括当前章重新从起点阅读。"""
        self._record_activity()
        self.dismiss(self.visible_chapters[event.index])

    async def action_cancel(self) -> None:
        """三层取消优先级：先取消挂起数字/g 前缀，再清空关闭搜索框，最后取消目录弹窗。"""
        self._record_activity()
        if self.query_one("#toc-chapters", NavigationList).cancel_prefix():
            return
        search = self.query_one("#catalogue-search", SearchBar)
        if search.active:
            had_query = search.close(emit=False)
            if had_query or self.search_query:
                self.search_query = ""
                await self.apply_chapter_filter()
            if self.visible_chapters:
                self.query_one("#toc-chapters", ListView).focus()
            return
        self.dismiss(None)

    def action_help(self) -> None:
        """打开居中模块化帮助弹窗并将目录模块置顶。"""
        self._record_activity()
        self.app.push_screen(HelpScreen(current_module="catalogue", activity=self.activity))

    def on_list_view_highlighted(self) -> None:
        """目录高亮操作刷新活动时间，继续使用打开前正文的内容量。"""
        self._record_activity()
