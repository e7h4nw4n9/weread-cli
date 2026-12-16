"""验证统一选区覆层的连续高亮条带、抗锯齿反色块状光标、原图只读与位图释放。"""

from pathlib import Path

import pytest
from PIL import Image as PillowImage

from weread_cli.reading.text_selection import SelectionGlyph
from weread_cli.ui.selection_overlay import (
    SELECTION_HIGHLIGHT_ALPHA,
    PageSelectionRender,
    SelectionOverlay,
)


def _glyph(
    index: int,
    *,
    x: float,
    top: float,
    width: float = 20.0,
    height: float = 20.0,
    line_index: int = 0,
    page: int = 0,
    text: str = "字",
) -> SelectionGlyph:
    """构造测试用最小 SelectionGlyph。"""
    return SelectionGlyph(
        index=index,
        line_index=line_index,
        column_index=index,
        page=page,
        run_id="t0",
        start=index,
        end=index + 1,
        paragraph_id=0,
        text=text,
        x=x,
        top=top,
        width=width,
        height=height,
    )


def test_selection_overlay_draws_antialiased_inverse_cursor_and_preserves_cached_png(
    tmp_path: Path,
) -> None:
    """反色块状光标按原字形 alpha 通道在前景/背景色间像素插值，绝不改写磁盘缓存原图。"""
    page_path = tmp_path / "page-0.png"
    base = PillowImage.new("RGBA", (120, 80), (0, 0, 0, 0))
    # 在光标区域 (20..40, 10..30) 内绘制实心笔画 (alpha=255) 与抗锯齿边缘 (alpha=128)。
    base.putpixel((25, 15), (255, 255, 255, 255))
    base.putpixel((26, 15), (255, 255, 255, 128))
    base.save(page_path)
    original_bytes = page_path.read_bytes()

    cursor = _glyph(0, x=20.0, top=10.0, width=20.0, height=20.0)
    overlay = SelectionOverlay()
    overlay.paint(
        [PageSelectionRender(page=0, path=page_path, cursor=cursor, offset=(4, 0))],
        page_width_cols=15,
        page_rows=5,
        foreground="#ffffff",
        background="#203040",
    )

    assert overlay.active
    assert overlay.slots[0].display is True
    assert overlay.slots[1].display is False
    bitmap = overlay.bitmaps[0]
    assert bitmap is not None

    # 透明背景处变纯前景色，实心笔画处变纯背景色，半透明边缘处平滑插值且不透明。
    assert bitmap.getpixel((21, 15)) == (255, 255, 255, 255)
    assert bitmap.getpixel((25, 15)) == (32, 48, 64, 255)
    mid_r, mid_g, mid_b, mid_a = bitmap.getpixel((26, 15))  # type: ignore[misc]
    assert mid_a == 255
    assert 130 <= mid_r <= 155
    assert 140 <= mid_g <= 165
    assert 145 <= mid_b <= 170

    # 光标区域外保持透明，磁盘原图字节零改动。
    assert bitmap.getpixel((5, 5)) == (0, 0, 0, 0)
    assert page_path.read_bytes() == original_bytes
    overlay.clear()


def test_selection_overlay_merges_same_line_highlight_seamlessly_and_releases_bitmaps(
    tmp_path: Path,
) -> None:
    """同行相邻选中字素合并为无微缝连续半透明条带，相同输入复用位图，clear 彻底释放所有位图。"""
    page_path = tmp_path / "page-0.png"
    base = PillowImage.new("RGBA", (140, 80), (0, 0, 0, 0))
    # 第一个选中字素内画一处实心笔画以验证文字叠在半透明选区之上。
    base.putpixel((25, 35), (255, 255, 255, 255))
    base.save(page_path)

    g0 = _glyph(0, x=20.0, top=30.0, width=20.0, height=20.0, line_index=0)
    g1 = _glyph(1, x=44.0, top=30.0, width=20.0, height=20.0, line_index=0)
    req = PageSelectionRender(page=0, path=page_path, cursor=g1, selected_glyphs=(g0, g1))

    overlay = SelectionOverlay()
    overlay.paint(
        [req],
        page_width_cols=18,
        page_rows=5,
        foreground="#ffffff",
        background="#101820",
    )
    first_bitmap = overlay.bitmaps[0]
    assert first_bitmap is not None

    # 两字素之间的 4px 字间距空隙 (x=42, y=40) 同样连片着半透明高亮底色。
    assert first_bitmap.getpixel((42, 40)) == (255, 255, 255, SELECTION_HIGHLIGHT_ALPHA)
    # 选中字素的实心文字笔画保持不透明前景色，不被底块冲淡。
    assert first_bitmap.getpixel((25, 35)) == (255, 255, 255, 255)
    # 活动光标所在字素绘制反色块状光标。
    assert first_bitmap.getpixel((50, 40)) == (255, 255, 255, 255)

    # 相同输入增量跳过重绘，沿用同一位图对象。
    overlay.paint(
        [req],
        page_width_cols=18,
        page_rows=5,
        foreground="#ffffff",
        background="#101820",
    )
    assert overlay.bitmaps[0] is first_bitmap

    # clear 先清空协议图并隐藏槽位，再关闭当前位图与全部底图缓存。
    overlay.clear()
    assert not overlay.active
    assert all(slot.image is None and not slot.display for slot in overlay.slots)
    assert all(item is None for item in overlay.bitmaps)
    with pytest.raises((ValueError, AttributeError)):
        first_bitmap.getpixel((0, 0))
