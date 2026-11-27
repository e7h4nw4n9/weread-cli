"""注释选取模式角标覆盖层：仅复制当前可见页位图并绘制反色角标，不修改原图或重排 PDF。"""

from collections.abc import Sequence
from pathlib import Path

from PIL import Image as PillowImage, ImageDraw, ImageFont
from textual_image.widget import AutoImage, Image, SixelImage

from weread_tui.core.annotations import Annotation
from weread_tui.rendering.terminal_image import composite_sixel_edges

MAX_VISIBLE_HINT_PAGES = 2


def _draw_badges(
    bitmap: PillowImage.Image,
    items: Sequence[tuple[str, Annotation]],
    *,
    cell_height: int,
    foreground: str,
    background: str,
    prefix: str = "",
) -> None:
    """在 bitmap 上按 cell_height、foreground/background 绘制 items 反色角标，prefix 非空时高亮匹配前缀。"""
    draw = ImageDraw.Draw(bitmap)
    font_size = max(12, min(20, round(cell_height * 0.9)))
    font = ImageFont.load_default(size=font_size)
    pad_x = max(3, font_size // 4)
    pad_y = max(2, font_size // 6)
    page_width, page_height = bitmap.size
    for label, annotation in items:
        left_box, top_box, right_box, bottom_box = font.getbbox(label)
        text_width = right_box - left_box
        text_height = bottom_box - top_box
        badge_width = text_width + pad_x * 2
        badge_height = text_height + pad_y * 2
        # 优先贴靠注释标记左上角，避免遮挡后方正文，并严格限制在页面像素范围内。
        x = max(0, min(round(annotation.x) - 2, max(0, page_width - badge_width - 1)))
        y = max(0, min(round(annotation.top) - 2, max(0, page_height - badge_height - 1)))
        highlighted = bool(prefix and label.startswith(prefix))
        draw.rounded_rectangle(
            (x, y, x + badge_width, y + badge_height),
            radius=3,
            fill=foreground,
            outline=background,
            width=2 if highlighted else 1,
        )
        text_x = x + pad_x - left_box
        text_y = y + pad_y - top_box
        draw.text((text_x, text_y), label, fill=background, font=font)
        if highlighted:
            # 为已输入的前缀字符绘制底线高亮，提示剩余待输入按键。
            prefix_box = font.getbbox(prefix)
            underline_y = min(y + badge_height - 2, text_y + bottom_box + 1)
            draw.line((x + pad_x, underline_y, x + pad_x + (prefix_box[2] - prefix_box[0]), underline_y),
                      fill=background, width=2)


class AnnotationOverlay:
    """预挂载至多两张覆盖图（对应视口内 1～2 个可见布局页），退出或翻页即释放内存。"""

    def __init__(self) -> None:
        """初始化隐藏的角标覆盖图层，不提前生成位图。"""
        self.slots: tuple[AutoImage | SixelImage, ...] = tuple(
            Image(id=f"annotation-hints-{index}", classes="annotation-hint-layer")
            for index in range(MAX_VISIBLE_HINT_PAGES)
        )
        for widget in self.slots:
            widget.display = False
        self.bitmaps: list[PillowImage.Image] = []

    @property
    def active(self) -> bool:
        """当前是否存在已显示的角标覆盖图层。"""
        return any(widget.display for widget in self.slots)

    def paint(
        self,
        hints_by_page: dict[int, list[tuple[str, Annotation]]],
        page_paths: dict[int, Path],
        *,
        page_rows: int,
        cell_height: int,
        foreground: str,
        background: str,
        prefix: str = "",
    ) -> None:
        """按 hints_by_page 与 page_paths，在 page_rows/cell_height 及 foreground/background 下绘制角标；prefix 高亮已输入前缀。"""
        self.clear()
        for slot, (page_index, items) in zip(self.slots, sorted(hints_by_page.items())):
            path = page_paths.get(page_index)
            if not items or path is None or not path.is_file():
                continue
            with PillowImage.open(path) as page_image:
                bitmap = page_image.convert("RGBA")
            _draw_badges(
                bitmap,
                items,
                cell_height=cell_height,
                foreground=foreground,
                background=background,
                prefix=prefix,
            )
            if Image is SixelImage:
                composed = composite_sixel_edges(bitmap, background)
                bitmap.close()
                bitmap = composed
            slot.styles.height = page_rows
            slot.styles.offset = (0, page_index * page_rows)
            slot.image = bitmap
            slot.display = True
            self.bitmaps.append(bitmap)

    def clear(self) -> None:
        """先释放协议图像并隐藏槽位，再关闭由本组件持有的全部位图。"""
        for widget in self.slots:
            widget.image = None
            widget.display = False
        for bitmap in self.bitmaps:
            bitmap.close()
        self.bitmaps.clear()
