"""注释选取模式角标覆盖层：仅复制当前可见页位图并绘制反色角标，不修改原图或重排 PDF。"""

from collections.abc import Mapping, Sequence
from pathlib import Path

from PIL import Image as PillowImage
from PIL import ImageDraw, ImageFont
from textual_image.widget import AutoImage, Image, SixelImage

from weread_cli.core.annotations import Annotation
from weread_cli.rendering.terminal_image import composite_sixel_edges

MAX_VISIBLE_HINT_PAGES = 4
MIN_HINT_FONT_SIZE = 12


def _draw_badges(
    bitmap: PillowImage.Image,
    items: Sequence[tuple[str, Annotation]],
    *,
    font_size: int,
    foreground: str,
    background: str,
) -> None:
    """在 bitmap 上按目标角标字号 font_size 与 foreground/background 绘制 items 终端反色角标。"""
    draw = ImageDraw.Draw(bitmap)
    badge_font_size = max(MIN_HINT_FONT_SIZE, font_size)
    font = ImageFont.load_default(size=badge_font_size)
    pad_x = max(3, badge_font_size // 4)
    pad_y = max(2, badge_font_size // 6)
    radius = max(3, badge_font_size // 5)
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
        draw.rounded_rectangle(
            (x, y, x + badge_width, y + badge_height),
            radius=radius,
            fill=foreground,
            outline=background,
            width=1,
        )
        text_x = x + pad_x - left_box
        text_y = y + pad_y - top_box
        draw.text((text_x, text_y), label, fill=background, font=font)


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
        font_size: int,
        foreground: str,
        background: str,
        page_width_cols: int,
        page_offsets: Mapping[int, tuple[int, int]],
    ) -> None:
        """按 hints_by_page 与 page_paths，在 page_rows/font_size 及 foreground/background 下绘制角标；page_width_cols 与 page_offsets 对齐单/双页槽位。"""
        self.clear()
        for slot, (page_index, items) in zip(
            self.slots, sorted(hints_by_page.items()), strict=False
        ):
            path = page_paths.get(page_index)
            if not items or path is None or not path.is_file():
                continue
            with PillowImage.open(path) as page_image:
                bitmap = page_image.convert("RGBA")
            _draw_badges(
                bitmap,
                items,
                font_size=font_size,
                foreground=foreground,
                background=background,
            )
            if Image is SixelImage:
                composed = composite_sixel_edges(bitmap, background)
                bitmap.close()
                bitmap = composed
            slot.styles.width = page_width_cols
            slot.styles.height = page_rows
            slot.styles.offset = page_offsets[page_index]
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
