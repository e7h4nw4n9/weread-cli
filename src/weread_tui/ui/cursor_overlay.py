"""逐字光标覆盖层，只复制当前页位图，不修改原图或重新排版 PDF。"""

from pathlib import Path

from PIL import Image as PillowImage
from PIL import ImageDraw
from textual_image.widget import Image

from weread_tui.core.positions import CharacterBox


class CursorOverlay:
    """保留一张光标覆盖图，移动或退出时释放旧图像协议及内存。"""

    def __init__(self) -> None:
        """初始化隐藏覆盖层，不提前生成图片。"""
        self.widget = Image(id="reading-cursor")
        self.widget.display = False
        self.bitmap: PillowImage.Image | None = None
        self.key: tuple[CharacterBox, Path, str] | None = None

    def paint(self, cell: CharacterBox, path: Path, foreground: str) -> None:
        """按 cell 的原生像素坐标在 path 副本画前景色光标，不触碰缓存原图。"""
        key = cell, path, foreground
        if self.key != key:
            self.clear()
            with PillowImage.open(path) as page:
                bitmap = page.convert("RGBA")
            x, top = round(cell.x), round(cell.top)
            ImageDraw.Draw(bitmap).line(
                (x, top, x, round(cell.top + cell.height)), fill=foreground, width=2
            )
            self.bitmap, self.key = bitmap, key
            self.widget.image = bitmap
        self.widget.display = True

    def clear(self) -> None:
        """先释放协议图像，再关闭由本组件持有的位图。"""
        self.widget.image = None
        self.widget.display = False
        if self.bitmap is not None:
            self.bitmap.close()
        self.bitmap = None
        self.key = None
