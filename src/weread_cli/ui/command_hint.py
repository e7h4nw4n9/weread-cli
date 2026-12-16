"""右下角按需浮现的轻量 Vim 命令前缀提示浮层（零常驻布局占位）。"""

from textual.widgets import Static


class CommandHint(Static):
    """仅在存在挂起数字或单键 g 前缀时贴边浮现于屏幕右下角，清空后立即隐藏。"""

    DEFAULT_CSS = """
    CommandHint {
        layer: overlay;
        overlay: screen;
        position: absolute;
        width: auto;
        height: 1;
        padding: 0 1;
        background: $surface;
        color: $text-muted;
        display: none;
    }
    """

    def __init__(self, *, id: str = "command-hint", bottom_inset: int = 0) -> None:
        """id 指定控件标识；bottom_inset 指定需要避让的底部行高（如 --debug 底栏）。"""
        super().__init__("", id=id, markup=False)
        self._bottom_inset = max(0, bottom_inset)

    def set_prefix(self, text: str) -> None:
        """根据挂起前缀文本 text 切换显隐并更新右下角贴边坐标。"""
        if not text:
            self.update("")
            self.display = False
            return
        self.update(text)
        self.display = True
        self.reposition()

    def reposition(self) -> None:
        """按当前屏幕尺寸与文本宽度贴齐右下角，自动避让底部状态栏。"""
        if not self.is_attached or not self.display:
            return
        width = len(str(self.content)) + 2
        x = max(0, self.screen.size.width - width)
        y = max(0, self.screen.size.height - 1 - self._bottom_inset)
        self.styles.offset = (x, y)
