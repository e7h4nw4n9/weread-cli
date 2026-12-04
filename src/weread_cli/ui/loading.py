"""居中加载指示器与场景提示文案。"""

from textual.app import ComposeResult
from textual.containers import Vertical
from textual.widgets import LoadingIndicator, Static


class LoadingState(Vertical):
    """在当前内容区居中展示加载动画与对应中文说明。"""

    DEFAULT_CSS = """
    LoadingState {
        width: 100%;
        height: 1fr;
        align: center middle;
    }
    LoadingState LoadingIndicator {
        width: auto;
        height: 3;
    }
    LoadingState .loading-label {
        width: auto;
        height: auto;
        text-align: center;
        margin-top: 1;
        color: $text-muted;
    }
    """

    def __init__(
        self, message: str = "正在加载…", *, id: str | None = None, classes: str | None = None
    ) -> None:
        """message 为初始中文提示，id/classes 透传给布局容器。"""
        super().__init__(id=id, classes=classes)
        self._message = message

    def compose(self) -> ComposeResult:
        """组合加载动画与下方对应文案。"""
        yield LoadingIndicator()
        yield Static(self._message, classes="loading-label", markup=False)

    def show(self, message: str) -> None:
        """更新提示 message 并显示当前加载态。"""
        self._message = message
        if self.is_mounted:
            for label in self.query(".loading-label").results(Static):
                label.update(message)
        self.display = True

    def hide(self) -> None:
        """隐藏加载态。"""
        self.display = False
