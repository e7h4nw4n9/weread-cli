"""统一选区与反色块状光标覆盖层：支持至多 2 个可见页槽位，不修改缓存原图或重排 PDF。"""

import math
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from PIL import Image as PillowImage
from PIL import ImageColor, ImageDraw, ImageFont
from textual_image.widget import AutoImage, Image, SixelImage

from weread_cli.reading.text_selection import SelectionGlyph, SelectionLine
from weread_cli.rendering.terminal_image import composite_sixel_edges
from weread_cli.ui.overlay_lifecycle import (
    DeferredSlotCleaner,
    StaleSlotResources,
    detach_slot_renderable,
    update_slot_image,
)

MAX_SELECTION_SLOTS = 2
SELECTION_HIGHLIGHT_ALPHA = 64
YANK_FLASH_HIGHLIGHT_ALPHA = 255
LINE_NUMBER_DIM_ALPHA = 112
MIN_LINE_NUMBER_FONT_SIZE = 8
MIN_LINE_NUMBER_MARGIN_PX = 10


def format_hybrid_line_number(line_index: int, current_line_index: int | None) -> tuple[str, bool]:
    """计算 line_index 的混合相对行号文本及是否当前行：当前行显示 1-based 绝对行号，其余显示相对距离。"""
    if current_line_index is not None and line_index == current_line_index:
        return (str(line_index + 1), True)
    if current_line_index is not None:
        return (str(abs(line_index - current_line_index)), False)
    return (str(line_index + 1), False)


@dataclass(frozen=True)
class PageSelectionRender:
    """单张可见页的选区高亮、反色光标、混合相对行号与画布偏移输入。"""

    page: int
    path: Path
    cursor: SelectionGlyph | None
    selected_glyphs: tuple[SelectionGlyph, ...] = ()
    lines: tuple[SelectionLine, ...] = ()
    current_line_index: int | None = None
    font_size: int = 16
    offset: tuple[int, int] = (0, 0)


def _parse_rgb(color: str) -> tuple[int, int, int]:
    """将十六进制或命名颜色 color 解析为 (R, G, B) 三元组。"""
    rgb = ImageColor.getrgb(color)
    return (int(rgb[0]), int(rgb[1]), int(rgb[2]))


def _draw_selection_bands(
    bitmap: PillowImage.Image,
    selected_glyphs: Sequence[SelectionGlyph],
    highlight_rgb: tuple[int, int, int],
    *,
    alpha: int = SELECTION_HIGHLIGHT_ALPHA,
) -> None:
    """将同行相邻选中字素合并为单一水平条带，在文字下方合成 highlight_rgb/alpha 高亮以消除微缝与叠痕。"""
    if not selected_glyphs:
        return
    page_w, page_h = bitmap.size
    grouped: dict[int, list[SelectionGlyph]] = {}
    for glyph in selected_glyphs:
        grouped.setdefault(glyph.line_index, []).append(glyph)

    highlight_rgba = (*highlight_rgb, alpha)
    for line_glyphs in grouped.values():
        x0 = max(0, math.floor(min(glyph.x for glyph in line_glyphs)))
        y0 = max(0, math.floor(min(glyph.top for glyph in line_glyphs)))
        x1 = min(page_w, math.ceil(max(glyph.x + max(glyph.width, 1.0) for glyph in line_glyphs)))
        y1 = min(
            page_h, math.ceil(max(glyph.top + max(glyph.height, 1.0) for glyph in line_glyphs))
        )
        if x1 <= x0 or y1 <= y0:
            continue
        band = PillowImage.new("RGBA", (x1 - x0, y1 - y0), highlight_rgba)
        region = bitmap.crop((x0, y0, x1, y1))
        merged = PillowImage.alpha_composite(band, region)
        try:
            bitmap.paste(merged, (x0, y0))
        finally:
            merged.close()
            region.close()
            band.close()


def _draw_inverse_cursor(
    bitmap: PillowImage.Image,
    base: PillowImage.Image,
    cursor: SelectionGlyph,
    fg_rgb: tuple[int, int, int],
    bg_rgb: tuple[int, int, int],
) -> None:
    """利用原始透明底图 base 的字形 alpha 通道在 fg_rgb/bg_rgb 间插值绘制抗锯齿反色块状光标。"""
    page_w, page_h = bitmap.size
    x0 = max(0, min(page_w - 1, math.floor(cursor.x)))
    y0 = max(0, min(page_h - 1, math.floor(cursor.top)))
    x1 = min(page_w, max(x0 + 2, math.ceil(cursor.x + max(cursor.width, 1.0))))
    y1 = min(page_h, max(y0 + 2, math.ceil(cursor.top + max(cursor.height, 1.0))))
    if x1 <= x0 or y1 <= y0:
        return
    size = (x1 - x0, y1 - y0)
    orig_crop = base.crop((x0, y0, x1, y1))
    alpha_mask = orig_crop.getchannel("A")
    fg_block = PillowImage.new("RGBA", size, (*fg_rgb, 255))
    bg_block = PillowImage.new("RGBA", size, (*bg_rgb, 255))
    cursor_block = PillowImage.composite(bg_block, fg_block, alpha_mask)
    try:
        bitmap.paste(cursor_block, (x0, y0))
    finally:
        cursor_block.close()
        bg_block.close()
        fg_block.close()
        alpha_mask.close()
        orig_crop.close()


def _render_line_number_strip(
    page_w: int,
    page_h: int,
    lines: Sequence[SelectionLine],
    current_line_index: int | None,
    fg_rgb: tuple[int, int, int],
    font_size: int,
) -> PillowImage.Image | None:
    """仅在单页左侧留白窄条带内右对齐渲染混合相对行号，绝不分配整页图层或侵占正文区域。"""
    if not lines or page_w <= 0 or page_h <= 0:
        return None
    margin_px = math.floor(min(line.left for line in lines))
    if margin_px < MIN_LINE_NUMBER_MARGIN_PX:
        return None
    gap = max(4, min(10, margin_px // 4))
    right_edge = margin_px - gap
    if right_edge <= 0:
        return None
    available_width = max(1, right_edge - 2)

    entries = [(line, *format_hybrid_line_number(line.index, current_line_index)) for line in lines]
    min_line_height = min(max(1.0, line.bottom - line.top) for line in lines)
    target_size = max(
        MIN_LINE_NUMBER_FONT_SIZE,
        min(round(font_size * 0.7), round(min_line_height * 0.72)),
    )
    font = ImageFont.load_default(size=target_size)
    max_width = max(font.getbbox(label)[2] - font.getbbox(label)[0] for _, label, _ in entries)
    while target_size > MIN_LINE_NUMBER_FONT_SIZE and max_width > available_width:
        target_size -= 1
        font = ImageFont.load_default(size=target_size)
        max_width = max(font.getbbox(label)[2] - font.getbbox(label)[0] for _, label, _ in entries)
    if max_width > right_edge:
        return None

    strip_width = min(page_w, right_edge + 2)
    strip = PillowImage.new("RGBA", (strip_width, page_h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(strip)
    for line, label, is_current in entries:
        left_box, top_box, right_box, bottom_box = font.getbbox(label)
        text_h = bottom_box - top_box
        x = max(-left_box, right_edge - right_box)
        y = round((line.top + line.bottom - text_h) / 2.0) - top_box
        if y + top_box < 0:
            y = -top_box
        elif y + bottom_box > page_h:
            y = max(-top_box, page_h - bottom_box)
        alpha = 255 if is_current else LINE_NUMBER_DIM_ALPHA
        draw.text((x, y), label, fill=(*fg_rgb, alpha), font=font)
    return strip


class SelectionOverlay:
    """预挂载至多两张覆盖图，模式活跃期缓存底图与左侧行号条带加速重绘，退出即彻底释放协议图与位图内存。"""

    def __init__(self) -> None:
        """初始化隐藏的双槽位覆盖图层，不提前生成或读取图片。"""
        self.slots: tuple[AutoImage | SixelImage, ...] = tuple(
            Image(id=f"reading-selection-{index}", classes="selection-layer")
            for index in range(MAX_SELECTION_SLOTS)
        )
        for widget in self.slots:
            widget.display = False
        self.bitmaps: list[PillowImage.Image | None] = [None] * MAX_SELECTION_SLOTS
        self._base_cache: dict[Path, PillowImage.Image] = {}
        self._line_number_cache: dict[tuple[object, ...], PillowImage.Image | None] = {}
        self._slot_keys: list[tuple[object, ...] | None] = [None] * MAX_SELECTION_SLOTS
        self._cleaner = DeferredSlotCleaner()

    @property
    def active(self) -> bool:
        """当前是否存在已显示的选区或光标覆盖图层。"""
        return any(widget.display for widget in self.slots)

    def _clear_slot(self, index: int, batch: StaleSlotResources) -> None:
        """将单个槽位的旧协议图像与位图转入 batch 并隐藏槽位，避免在隐藏帧上屏前抢跑删图。"""
        self._cleaner.clear_slot(self.slots[index], self.bitmaps[index], batch)
        self.bitmaps[index] = None
        self._slot_keys[index] = None

    def _load_base(self, path: Path) -> PillowImage.Image:
        """从内存底图缓存获取 path 的 RGBA 副本，未命中时只读打开并缓存。"""
        cached = self._base_cache.get(path)
        if cached is not None:
            return cached
        with PillowImage.open(path) as page_image:
            rgba = page_image.convert("RGBA")
        self._base_cache[path] = rgba
        return rgba

    def _get_line_number_strip(
        self,
        strip_key: tuple[object, ...],
        page_w: int,
        page_h: int,
        page_req: PageSelectionRender,
        fg_rgb: tuple[int, int, int],
    ) -> PillowImage.Image | None:
        """按 strip_key 获取或渲染左侧行号窄条带位图并写入活跃缓存。"""
        if strip_key in self._line_number_cache:
            return self._line_number_cache[strip_key]
        strip = _render_line_number_strip(
            page_w,
            page_h,
            page_req.lines,
            page_req.current_line_index,
            fg_rgb,
            page_req.font_size,
        )
        self._line_number_cache[strip_key] = strip
        return strip

    def _prune_line_number_cache(self, active_keys: set[tuple[object, ...]]) -> None:
        """淘汰并关闭不在 active_keys 中的旧行号条带位图，防止内存泄漏。"""
        for cached_key in list(self._line_number_cache):
            if cached_key not in active_keys:
                stale_strip = self._line_number_cache.pop(cached_key)
                if stale_strip is not None:
                    stale_strip.close()

    def paint(
        self,
        pages: Sequence[PageSelectionRender],
        *,
        page_width_cols: int,
        page_rows: int,
        foreground: str,
        background: str,
        highlight_color: str | None = None,
        highlight_alpha: int = SELECTION_HIGHLIGHT_ALPHA,
    ) -> None:
        """按每页变更键增量重绘 pages 中的选区高亮与反色块状光标，自动清理未用槽位与过期缓存。"""
        active_pages = [page for page in pages[:MAX_SELECTION_SLOTS] if page.path.is_file()]
        if not active_pages:
            self.clear()
            return

        active_paths = {page.path for page in active_pages}
        for cached_path in list(self._base_cache):
            if cached_path not in active_paths:
                self._base_cache.pop(cached_path).close()

        fg_rgb = _parse_rgb(foreground)
        bg_rgb = _parse_rgb(background)
        effective_highlight_color = highlight_color if highlight_color is not None else foreground
        highlight_rgb = _parse_rgb(effective_highlight_color)
        is_sixel = Image is SixelImage
        stale_batch = StaleSlotResources(renderables=[], bitmaps=[])
        active_strip_keys: set[tuple[object, ...]] = set()

        for slot_index, page_req in enumerate(active_pages):
            base = self._load_base(page_req.path)
            page_w, page_h = base.size
            strip_key: tuple[object, ...] = (
                page_req.page,
                page_req.lines,
                page_req.current_line_index,
                foreground,
                page_req.font_size,
                page_h,
            )
            active_strip_keys.add(strip_key)
            key: tuple[object, ...] = (
                page_req.page,
                page_req.path,
                page_req.cursor,
                page_req.selected_glyphs,
                page_req.lines,
                page_req.current_line_index,
                page_req.font_size,
                page_req.offset,
                page_width_cols,
                page_rows,
                foreground,
                background,
                effective_highlight_color,
                highlight_alpha,
                is_sixel,
            )
            slot = self.slots[slot_index]
            if self._slot_keys[slot_index] == key and slot.display:
                continue

            bitmap = base.copy()
            _draw_selection_bands(
                bitmap, page_req.selected_glyphs, highlight_rgb, alpha=highlight_alpha
            )
            if page_req.cursor is not None:
                _draw_inverse_cursor(bitmap, base, page_req.cursor, fg_rgb, bg_rgb)
            strip = self._get_line_number_strip(strip_key, page_w, page_h, page_req, fg_rgb)
            if strip is not None:
                bitmap.alpha_composite(strip, dest=(0, 0))
            if is_sixel:
                composed = composite_sixel_edges(bitmap, background)
                bitmap.close()
                bitmap = composed

            # 先脱离旧 renderable 再就地替换位图，保持旧图可见直到新帧上屏后再由 call_after_refresh 释放。
            old_renderable = detach_slot_renderable(slot)
            if old_renderable is not None:
                stale_batch.renderables.append(old_renderable)
            old_bitmap = self.bitmaps[slot_index]
            if old_bitmap is not None:
                stale_batch.bitmaps.append(old_bitmap)

            update_slot_image(
                slot,
                bitmap,
                width_cols=page_width_cols,
                height_rows=page_rows,
                offset=page_req.offset,
                is_sixel=is_sixel,
            )
            self.bitmaps[slot_index] = bitmap
            self._slot_keys[slot_index] = key

        self._prune_line_number_cache(active_strip_keys)
        for unused_index in range(len(active_pages), MAX_SELECTION_SLOTS):
            self._clear_slot(unused_index, stale_batch)

        self._cleaner.defer_or_release(self.slots, stale_batch, immediate=False)

    def clear(self, *, immediate: bool = False) -> None:
        """清空全部覆盖槽位与底图/行号条带缓存；immediate=True 时同步释放所有协议图像与待清理旧位图。"""
        stale_batch = StaleSlotResources(renderables=[], bitmaps=[])
        for index in range(MAX_SELECTION_SLOTS):
            self._clear_slot(index, stale_batch)
        for base in self._base_cache.values():
            base.close()
        self._base_cache.clear()
        self._prune_line_number_cache(set())
        if immediate:
            self._cleaner.release_all()
        self._cleaner.defer_or_release(self.slots, stale_batch, immediate=immediate)
