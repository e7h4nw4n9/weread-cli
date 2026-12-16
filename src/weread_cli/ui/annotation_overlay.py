"""注释选取模式角标覆盖层：仅复制当前可见页位图并绘制反色角标，不修改原图或重排 PDF。"""

from collections.abc import Mapping, Sequence
from pathlib import Path

from PIL import Image as PillowImage
from PIL import ImageDraw, ImageFont
from textual_image.widget import AutoImage, Image, SixelImage

from weread_cli.core.annotations import Annotation
from weread_cli.rendering.terminal_image import composite_sixel_edges
from weread_cli.ui.overlay_lifecycle import (
    DeferredSlotCleaner,
    StaleSlotResources,
    detach_slot_renderable,
    update_slot_image,
)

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
        self._cleaner = DeferredSlotCleaner()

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
        stale_batch = StaleSlotResources(renderables=[], bitmaps=list(self.bitmaps))
        self.bitmaps.clear()
        is_sixel = Image is SixelImage
        used_slots = 0

        for page_index, items in sorted(hints_by_page.items()):
            if used_slots >= MAX_VISIBLE_HINT_PAGES:
                break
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
            if is_sixel:
                composed = composite_sixel_edges(bitmap, background)
                bitmap.close()
                bitmap = composed
            slot = self.slots[used_slots]
            old_renderable = detach_slot_renderable(slot)
            if old_renderable is not None:
                stale_batch.renderables.append(old_renderable)
            update_slot_image(
                slot,
                bitmap,
                width_cols=page_width_cols,
                height_rows=page_rows,
                offset=page_offsets[page_index],
                is_sixel=is_sixel,
            )
            self.bitmaps.append(bitmap)
            used_slots += 1

        for unused_index in range(used_slots, MAX_VISIBLE_HINT_PAGES):
            self._cleaner.clear_slot(self.slots[unused_index], None, stale_batch)

        self._cleaner.defer_or_release(self.slots, stale_batch, immediate=False)

    def clear(self, *, immediate: bool = False) -> None:
        """脱离协议图像并隐藏全部角标槽位；immediate=True 时同步释放所有旧图与旧位图。"""
        stale_batch = StaleSlotResources(renderables=[], bitmaps=list(self.bitmaps))
        self.bitmaps.clear()
        for widget in self.slots:
            self._cleaner.clear_slot(widget, None, stale_batch)
        if immediate:
            self._cleaner.release_all()
        self._cleaner.defer_or_release(self.slots, stale_batch, immediate=immediate)
