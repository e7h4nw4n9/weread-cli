"""阅读页覆层（选区光标与注释角标）共享的延迟释放与免重排图像更新组件。"""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol, cast

from PIL import Image as PillowImage
from textual.css.scalar import Scalar, ScalarOffset
from textual.dom import NoScreen
from textual.geometry import Offset
from textual_image.widget import AutoImage, SixelImage

OverlaySlot = AutoImage | SixelImage


class _CleanableRenderable(Protocol):
    """可清理的终端协议图像 renderable 最小协议。"""

    def cleanup(self) -> None:
        """释放终端侧已传输的协议图像资源。"""


@dataclass
class StaleSlotResources:
    """待新帧上屏后统一释放的旧协议 renderable 与旧合成位图批次。"""

    renderables: list[_CleanableRenderable]
    bitmaps: list[PillowImage.Image]


def detach_slot_renderable(slot: OverlaySlot) -> _CleanableRenderable | None:
    """从图像控件 slot 脱离当前协议 renderable，避免替换或隐藏前同步删除终端旧图。"""
    renderable = slot._renderable
    if renderable is None:
        return None
    slot._renderable = None
    return cast(_CleanableRenderable, renderable)


def update_slot_image(
    slot: OverlaySlot,
    bitmap: PillowImage.Image,
    *,
    width_cols: int,
    height_rows: int,
    offset: tuple[int, int],
    is_sixel: bool,
) -> None:
    """更新 slot 图像；非 Sixel 且几何与位图尺寸均未变时跳过全屏布局重排，仅执行局部重绘。"""
    expected_width = Scalar.from_number(width_cols)
    expected_height = Scalar.from_number(height_rows)
    expected_offset = ScalarOffset.from_offset(Offset(offset[0], offset[1]))
    same_geometry = (
        not is_sixel
        and slot.display
        and slot.styles.width == expected_width
        and slot.styles.height == expected_height
        and slot.styles.offset == expected_offset
        and (slot._image_width, slot._image_height) == bitmap.size
    )
    if same_geometry:
        if slot._renderable is not None:
            slot._renderable.cleanup()
            slot._renderable = None
        slot._image = bitmap
        slot.refresh(layout=False)
        return

    slot.styles.width = width_cols
    slot.styles.height = height_rows
    slot.styles.offset = offset
    slot.image = bitmap
    if not slot.display:
        slot.display = True


class DeferredSlotCleaner:
    """管理覆层旧协议图像与旧位图的延迟释放，保证旧图在新帧上屏后再回收且零泄漏。"""

    def __init__(self) -> None:
        """初始化待释放批次队列。"""
        self._pending_cleanup: list[StaleSlotResources] = []

    def release_batch(self, batch: StaleSlotResources) -> None:
        """幂等释放 batch 中的旧协议图像与合成位图。"""
        if batch in self._pending_cleanup:
            self._pending_cleanup.remove(batch)
        while batch.renderables:
            batch.renderables.pop().cleanup()
        while batch.bitmaps:
            batch.bitmaps.pop().close()

    def release_all(self) -> None:
        """同步释放全部尚未执行的待清理批次，用于卸载或离书收口。"""
        for pending in list(self._pending_cleanup):
            self.release_batch(pending)

    def defer_or_release(
        self,
        slots: Sequence[OverlaySlot],
        batch: StaleSlotResources,
        *,
        immediate: bool,
    ) -> None:
        """挂载态默认延迟到下一帧刷新后再释放 batch；未挂载或 immediate=True 时同步释放。"""
        if not batch.renderables and not batch.bitmaps:
            return
        if immediate:
            self.release_batch(batch)
            return
        mounted_slot = next((slot for slot in slots if slot.is_mounted), None)
        if mounted_slot is None:
            self.release_batch(batch)
            return
        try:
            screen = mounted_slot.screen
        except NoScreen:
            self.release_batch(batch)
            return
        # 先将已挂起的局部重绘/布局请求同步推入 Screen 消息队列，再向同一 Screen 注册
        # call_after_refresh，保证 release_batch 严格晚于新帧或隐藏帧渲染完成后执行。
        for slot in slots:
            if slot.is_mounted:
                slot._check_refresh()
        self._pending_cleanup.append(batch)
        if not screen.call_after_refresh(self.release_batch, batch):
            self.release_batch(batch)

    def clear_slot(
        self,
        slot: OverlaySlot,
        bitmap: PillowImage.Image | None,
        batch: StaleSlotResources,
    ) -> None:
        """脱离 slot 的旧协议图像并连同 bitmap 转入 batch，随后隐藏该槽位。"""
        renderable = detach_slot_renderable(slot)
        if renderable is not None:
            batch.renderables.append(renderable)
        if slot.image is not None:
            slot.image = None
        if slot.display:
            slot.display = False
        if bitmap is not None:
            batch.bitmaps.append(bitmap)
