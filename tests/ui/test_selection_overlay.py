"""验证统一选区覆层的连续高亮条带、抗锯齿反色块状光标、原图只读与位图释放。"""

from pathlib import Path

import pytest
from PIL import Image as PillowImage
from support.ui_harness import wait_until

from weread_cli.reading.text_selection import SelectionGlyph, SelectionLine
from weread_cli.ui.selection_overlay import (
    LINE_NUMBER_DIM_ALPHA,
    SELECTION_HIGHLIGHT_ALPHA,
    PageSelectionRender,
    SelectionOverlay,
    format_hybrid_line_number,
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


def _max_alpha_in_rect(bitmap: PillowImage.Image, x0: int, y0: int, x1: int, y1: int) -> int:
    """返回矩形区域 [x0, x1) x [y0, y1) 内的最大像素 alpha 值，用于验证行号亮度与留白边界。"""
    crop = bitmap.crop((x0, y0, x1, y1))
    try:
        alpha = crop.getchannel("A")
        try:
            low, high = alpha.getextrema()
            del low
            assert isinstance(high, (int, float))
            return int(high)
        finally:
            alpha.close()
    finally:
        crop.close()


def test_selection_overlay_draws_hybrid_relative_line_numbers_in_left_margin_only(
    tmp_path: Path,
) -> None:
    """混合相对行号仅绘制在左侧留白：当前行 100% 前景绝对号，其余行弱化相对距，且绝不侵占正文区。"""
    assert format_hybrid_line_number(2, 2) == ("3", True)
    assert format_hybrid_line_number(0, 2) == ("2", False)
    assert format_hybrid_line_number(4, 2) == ("2", False)

    page_path = tmp_path / "page-0.png"
    PillowImage.new("RGBA", (220, 140), (0, 0, 0, 0)).save(page_path)

    lines = (
        SelectionLine(
            index=0, page=0, top=10.0, bottom=34.0, start_glyph=0, end_glyph=1, left=48.0
        ),
        SelectionLine(
            index=1, page=0, top=46.0, bottom=70.0, start_glyph=1, end_glyph=2, left=48.0
        ),
        SelectionLine(
            index=2, page=0, top=82.0, bottom=106.0, start_glyph=2, end_glyph=3, left=48.0
        ),
    )
    cursor_line1 = _glyph(1, x=48.0, top=46.0, width=20.0, height=24.0, line_index=1)

    overlay = SelectionOverlay()
    overlay.paint(
        [
            PageSelectionRender(
                page=0,
                path=page_path,
                cursor=cursor_line1,
                lines=lines,
                current_line_index=1,
                font_size=20,
            )
        ],
        page_width_cols=28,
        page_rows=9,
        foreground="#f0f0f0",
        background="#101820",
    )
    bitmap = overlay.bitmaps[0]
    assert bitmap is not None

    # 当前行（第 1 行）左侧留白以全不透明前景色绘制绝对行号（抗锯齿核心接近 255）；其余行以弱化半透明绘制相对距离。
    current_alpha = _max_alpha_in_rect(bitmap, 0, 46, 44, 70)
    assert current_alpha >= 240
    dim_alpha_top = _max_alpha_in_rect(bitmap, 0, 10, 44, 34)
    dim_alpha_bottom = _max_alpha_in_rect(bitmap, 0, 82, 44, 106)
    assert 0 < dim_alpha_top <= LINE_NUMBER_DIM_ALPHA < current_alpha
    assert 0 < dim_alpha_bottom <= LINE_NUMBER_DIM_ALPHA < current_alpha

    # 留白间隙及正文左边界（x >= 44 在非光标行）保持完全透明，不压字。
    assert _max_alpha_in_rect(bitmap, 44, 10, 220, 34) == 0
    assert _max_alpha_in_rect(bitmap, 44, 82, 220, 106) == 0

    # 左侧留白不足时不压字（跳过行号绘制）。
    tight_lines = (
        SelectionLine(index=0, page=0, top=10.0, bottom=34.0, start_glyph=0, end_glyph=1, left=4.0),
    )
    overlay.paint(
        [
            PageSelectionRender(
                page=0,
                path=page_path,
                cursor=None,
                lines=tight_lines,
                current_line_index=0,
                font_size=20,
            )
        ],
        page_width_cols=28,
        page_rows=9,
        foreground="#f0f0f0",
        background="#101820",
    )
    tight_bitmap = overlay.bitmaps[0]
    assert tight_bitmap is not None
    assert _max_alpha_in_rect(tight_bitmap, 0, 0, 220, 140) == 0
    overlay.clear()


def test_selection_overlay_dual_page_slots_and_sixel_edge_compositing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """双页对开同步渲染左右两槽连续行号与跨页选区，切回单页自动清空次槽；Sixel 模式执行边缘抗锯齿合成。"""
    from textual_image.widget import SixelImage

    from weread_cli.ui import selection_overlay as overlay_module

    left_path = tmp_path / "page-0.png"
    right_path = tmp_path / "page-1.png"
    PillowImage.new("RGBA", (220, 120), (0, 0, 0, 0)).save(left_path)
    PillowImage.new("RGBA", (220, 120), (0, 0, 0, 0)).save(right_path)

    left_line = SelectionLine(
        index=0, page=0, top=16.0, bottom=40.0, start_glyph=0, end_glyph=1, left=48.0
    )
    right_line = SelectionLine(
        index=1, page=1, top=16.0, bottom=40.0, start_glyph=1, end_glyph=2, left=48.0
    )
    left_glyph = _glyph(0, x=48.0, top=16.0, width=20.0, height=24.0, line_index=0, page=0)
    right_glyph = _glyph(1, x=48.0, top=16.0, width=20.0, height=24.0, line_index=1, page=1)

    overlay = SelectionOverlay()
    overlay.paint(
        [
            PageSelectionRender(
                page=0,
                path=left_path,
                cursor=None,
                selected_glyphs=(left_glyph,),
                lines=(left_line,),
                current_line_index=1,
                font_size=20,
                offset=(2, 0),
            ),
            PageSelectionRender(
                page=1,
                path=right_path,
                cursor=right_glyph,
                selected_glyphs=(right_glyph,),
                lines=(right_line,),
                current_line_index=1,
                font_size=20,
                offset=(34, 0),
            ),
        ],
        page_width_cols=28,
        page_rows=8,
        foreground="#ffffff",
        background="#102030",
    )
    assert overlay.slots[0].display is True and overlay.slots[1].display is True
    assert overlay.slots[0].styles.offset.x.value == 2
    assert overlay.slots[1].styles.offset.x.value == 34
    assert overlay.bitmaps[0] is not None and overlay.bitmaps[1] is not None
    # 左页绘制半透明选区底块与弱化相对行号，右页绘制当前行高亮行号与反色光标。
    assert overlay.bitmaps[0].getpixel((55, 25)) == (255, 255, 255, SELECTION_HIGHLIGHT_ALPHA)
    assert _max_alpha_in_rect(overlay.bitmaps[0], 0, 16, 44, 40) <= LINE_NUMBER_DIM_ALPHA
    assert _max_alpha_in_rect(overlay.bitmaps[1], 0, 16, 44, 40) >= 240

    # 切回单页（如奇数末页右页留白）时自动清理并隐藏次槽位。
    overlay.paint(
        [
            PageSelectionRender(
                page=0,
                path=left_path,
                cursor=left_glyph,
                lines=(left_line,),
                current_line_index=0,
                font_size=20,
                offset=(2, 0),
            )
        ],
        page_width_cols=28,
        page_rows=8,
        foreground="#ffffff",
        background="#102030",
    )
    assert overlay.slots[0].display is True
    assert overlay.slots[1].display is False and overlay.bitmaps[1] is None

    # Sixel 模式下执行 composite_sixel_edges：半透明选区像素与背景色预合成且转为不透明。
    monkeypatch.setattr(overlay_module, "Image", SixelImage)
    overlay.paint(
        [
            PageSelectionRender(
                page=0,
                path=left_path,
                cursor=None,
                selected_glyphs=(left_glyph,),
                lines=(left_line,),
                current_line_index=0,
                font_size=20,
                offset=(2, 0),
            )
        ],
        page_width_cols=28,
        page_rows=8,
        foreground="#ffffff",
        background="#102030",
    )
    sixel_bitmap = overlay.bitmaps[0]
    assert sixel_bitmap is not None
    pixel = sixel_bitmap.getpixel((55, 25))
    assert isinstance(pixel, tuple) and len(pixel) == 4
    r, g, b, a = pixel
    assert a == 255
    assert r > 16 and g > 32 and b > 48
    overlay.clear()


async def test_selection_overlay_tgp_defers_old_image_delete_until_after_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TGP 模式下光标跳转与退出须在新帧上屏后再释放旧图与旧位图，防止同步 a=d 引发整页闪烁。"""
    import textual_image.renderable.tgp as tgp_mod
    import textual_image.widget as ti_widget
    from textual.app import App, ComposeResult
    from textual.containers import Vertical

    from weread_cli.ui import selection_overlay as overlay_module

    events: list[tuple[str, int | None]] = []

    def fake_send_tgp(*, payload: str | None = None, **kwargs: object) -> None:
        del payload
        action = kwargs.get("a")
        img_id = kwargs.get("i") or kwargs.get("I")
        id_int = int(img_id) if isinstance(img_id, int) else None
        if action in {"p", "d"}:
            events.append((str(action), id_int))

    fake_cell = type("CellSize", (), {"width": 10, "height": 20})()
    monkeypatch.setattr(tgp_mod, "_send_tgp_message", fake_send_tgp)
    monkeypatch.setattr(tgp_mod, "get_cell_size", lambda: fake_cell)
    monkeypatch.setattr(ti_widget._base, "get_cell_size", lambda: fake_cell)
    monkeypatch.setattr(overlay_module, "Image", ti_widget.TGPImage)

    page_path = tmp_path / "page-0.png"
    base = PillowImage.new("RGBA", (200, 100), (0, 0, 0, 0))
    base.putpixel((25, 15), (255, 255, 255, 255))
    base.save(page_path)

    g0 = _glyph(0, x=20.0, top=10.0)
    g1 = _glyph(1, x=44.0, top=10.0)
    g2 = _glyph(2, x=68.0, top=10.0)
    line0 = SelectionLine(
        index=0, page=0, top=10.0, bottom=30.0, start_glyph=0, end_glyph=3, left=20.0
    )

    overlay = SelectionOverlay()

    class _OverlayApp(App[None]):
        def compose(self) -> ComposeResult:
            yield Vertical(*overlay.slots)

    app = _OverlayApp()
    async with app.run_test(size=(40, 10)) as pilot:
        # 首次进入光标态并渲染首帧。
        overlay.paint(
            [
                PageSelectionRender(
                    page=0, path=page_path, cursor=g0, lines=(line0,), current_line_index=0
                )
            ],
            page_width_cols=20,
            page_rows=5,
            foreground="#ffffff",
            background="#101820",
        )
        await wait_until(
            pilot,
            lambda: any(action == "p" for action, _ in events),
            description="等待首次选区图像放置事件",
        )
        first_bitmap = overlay.bitmaps[0]
        assert first_bitmap is not None
        first_id = next(img_id for action, img_id in events if action == "p")
        events.clear()

        # 光标跳转 g0 -> g1：paint 返回后、下一帧上屏前绝不能同步删除旧图或隐藏槽位。
        overlay.paint(
            [
                PageSelectionRender(
                    page=0, path=page_path, cursor=g1, lines=(line0,), current_line_index=0
                )
            ],
            page_width_cols=20,
            page_rows=5,
            foreground="#ffffff",
            background="#101820",
        )
        assert overlay.slots[0].display is True
        assert not any(action == "d" for action, _ in events)

        # 下一帧上屏后：先放置新图 (a=p)，再删除旧图 (a=d)，且旧位图已关闭释放。
        await wait_until(
            pilot,
            lambda: any(action == "d" and img_id == first_id for action, img_id in events),
            description="等待选区跳转后旧图延迟删除",
        )
        placed_idx = next(idx for idx, (action, _) in enumerate(events) if action == "p")
        deleted_idx = next(
            idx
            for idx, (action, img_id) in enumerate(events)
            if action == "d" and img_id == first_id
        )
        assert placed_idx < deleted_idx
        with pytest.raises((ValueError, AttributeError)):
            first_bitmap.getpixel((0, 0))

        # 快速连续两次跳转（g1 -> g2 在同一帧前）同样不抢跑删图且最终释放全部旧位图。
        second_bitmap = overlay.bitmaps[0]
        assert second_bitmap is not None
        second_id = events[placed_idx][1]
        events.clear()

        overlay.paint(
            [
                PageSelectionRender(
                    page=0, path=page_path, cursor=g0, lines=(line0,), current_line_index=0
                )
            ],
            page_width_cols=20,
            page_rows=5,
            foreground="#ffffff",
            background="#101820",
        )
        mid_bitmap = overlay.bitmaps[0]
        assert mid_bitmap is not None
        overlay.paint(
            [
                PageSelectionRender(
                    page=0, path=page_path, cursor=g2, lines=(line0,), current_line_index=0
                )
            ],
            page_width_cols=20,
            page_rows=5,
            foreground="#ffffff",
            background="#101820",
        )
        assert not any(action == "d" for action, _ in events)
        await wait_until(
            pilot,
            lambda: any(action == "d" and img_id == second_id for action, img_id in events),
            description="等待连续跳转后旧图延迟删除",
        )
        placed_idx2 = next(idx for idx, (action, _) in enumerate(events) if action == "p")
        deleted_idx2 = next(
            idx
            for idx, (action, img_id) in enumerate(events)
            if action == "d" and img_id == second_id
        )
        assert placed_idx2 < deleted_idx2
        for stale_bmp in (second_bitmap, mid_bitmap):
            with pytest.raises((ValueError, AttributeError)):
                stale_bmp.getpixel((0, 0))

        # 退出模式 clear() 也延迟到隐藏帧刷新后再删图；immediate=True 同步清空。
        third_id = events[placed_idx2][1]
        events.clear()
        overlay.clear()
        assert not overlay.active
        assert not any(action == "d" for action, _ in events)
        await wait_until(
            pilot,
            lambda: ("d", third_id) in events,
            description="等待退出 clear 后延迟删除选区图像",
        )
        assert ("d", third_id) in events


def test_selection_overlay_caches_line_number_strip_on_horizontal_move_and_closes_on_clear(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """横向移动行号不变时应复用窄条带缓存；纵向换行时替换并关闭旧条带；clear 时全部关闭清空。"""
    from PIL import ImageFont

    page_path = tmp_path / "page-0.png"
    PillowImage.new("RGBA", (220, 140), (0, 0, 0, 0)).save(page_path)

    lines = (
        SelectionLine(
            index=0, page=0, top=10.0, bottom=34.0, start_glyph=0, end_glyph=2, left=48.0
        ),
        SelectionLine(
            index=1, page=0, top=46.0, bottom=70.0, start_glyph=2, end_glyph=4, left=48.0
        ),
    )
    g0 = _glyph(0, x=48.0, top=10.0, line_index=0)
    g1 = _glyph(1, x=72.0, top=10.0, line_index=0)
    g2 = _glyph(2, x=48.0, top=46.0, line_index=1)

    font_loads = 0
    original_load = ImageFont.load_default

    def spy_load_default(*args: object, **kwargs: object) -> object:
        nonlocal font_loads
        font_loads += 1
        return original_load(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(ImageFont, "load_default", spy_load_default)

    overlay = SelectionOverlay()
    overlay.paint(
        [
            PageSelectionRender(
                page=0, path=page_path, cursor=g0, lines=lines, current_line_index=0, font_size=20
            )
        ],
        page_width_cols=28,
        page_rows=9,
        foreground="#f0f0f0",
        background="#101820",
    )
    assert font_loads >= 1
    first_strip = next(iter(overlay._line_number_cache.values()))
    assert first_strip is not None
    # 窄条带宽度远小于整页宽度 220。
    assert first_strip.size[0] < 60
    assert first_strip.size[1] == 140

    # 横向移动 g0 -> g1（同一行）：命中条带缓存，不再重新加载字体绘制行号。
    font_loads = 0
    overlay.paint(
        [
            PageSelectionRender(
                page=0, path=page_path, cursor=g1, lines=lines, current_line_index=0, font_size=20
            )
        ],
        page_width_cols=28,
        page_rows=9,
        foreground="#f0f0f0",
        background="#101820",
    )
    assert font_loads == 0
    assert next(iter(overlay._line_number_cache.values())) is first_strip

    # 纵向移动 g1 -> g2（换行）：重绘新条带并同步关闭旧条带位图。
    overlay.paint(
        [
            PageSelectionRender(
                page=0, path=page_path, cursor=g2, lines=lines, current_line_index=1, font_size=20
            )
        ],
        page_width_cols=28,
        page_rows=9,
        foreground="#f0f0f0",
        background="#101820",
    )
    assert font_loads >= 1
    second_strip = next(iter(overlay._line_number_cache.values()))
    assert second_strip is not None and second_strip is not first_strip
    with pytest.raises((ValueError, AttributeError)):
        first_strip.getpixel((0, 0))

    # clear 后彻底关闭并清空条带缓存。
    overlay.clear(immediate=True)
    assert overlay._line_number_cache == {}
    with pytest.raises((ValueError, AttributeError)):
        second_strip.getpixel((0, 0))


async def test_selection_overlay_same_geometry_update_skips_full_relayout_except_sixel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """非 Sixel 同几何同尺寸增量更新应仅触发 refresh(layout=False)；几何变化或 Sixel 走完整布局更新。"""
    import textual_image.renderable.tgp as tgp_mod
    import textual_image.widget as ti_widget
    from textual.app import App, ComposeResult
    from textual.containers import Vertical

    from weread_cli.ui import selection_overlay as overlay_module

    fake_cell = type("CellSize", (), {"width": 10, "height": 20})()
    monkeypatch.setattr(tgp_mod, "_send_tgp_message", lambda **kwargs: None)
    monkeypatch.setattr(tgp_mod, "get_cell_size", lambda: fake_cell)
    monkeypatch.setattr(ti_widget._base, "get_cell_size", lambda: fake_cell)
    monkeypatch.setattr(overlay_module, "Image", ti_widget.TGPImage)

    page_path = tmp_path / "page-0.png"
    PillowImage.new("RGBA", (200, 100), (0, 0, 0, 0)).save(page_path)
    g0 = _glyph(0, x=20.0, top=10.0)
    g1 = _glyph(1, x=44.0, top=10.0)
    g2 = _glyph(2, x=68.0, top=10.0)

    overlay = SelectionOverlay()

    class _OverlayApp(App[None]):
        def compose(self) -> ComposeResult:
            yield Vertical(*overlay.slots)

    async with _OverlayApp().run_test(size=(40, 10)) as pilot:
        overlay.paint(
            [PageSelectionRender(page=0, path=page_path, cursor=g0, offset=(2, 1))],
            page_width_cols=20,
            page_rows=5,
            foreground="#ffffff",
            background="#101820",
        )
        await pilot.pause()

        slot = overlay.slots[0]
        refresh_layouts: list[bool] = []
        original_refresh = slot.refresh

        def spy_refresh(*args: object, layout: bool = False, **kwargs: object) -> object:
            refresh_layouts.append(layout)
            return original_refresh(*args, layout=layout, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(slot, "refresh", spy_refresh)

        # 1. 同几何、同像素尺寸更新：跳过 layout=True，仅局部重绘 layout=False。
        overlay.paint(
            [PageSelectionRender(page=0, path=page_path, cursor=g1, offset=(2, 1))],
            page_width_cols=20,
            page_rows=5,
            foreground="#ffffff",
            background="#101820",
        )
        assert refresh_layouts == [False]
        await pilot.pause()

        # 2. 偏移量变化：必须走完整布局更新 layout=True。
        refresh_layouts.clear()
        overlay.paint(
            [PageSelectionRender(page=0, path=page_path, cursor=g2, offset=(4, 1))],
            page_width_cols=20,
            page_rows=5,
            foreground="#ffffff",
            background="#101820",
        )
        assert True in refresh_layouts
        await pilot.pause()

        # 3. Sixel 模式即使几何不变也走标准布局更新路径。
        monkeypatch.setattr(overlay_module, "Image", ti_widget.SixelImage)
        refresh_layouts.clear()
        overlay.paint(
            [PageSelectionRender(page=0, path=page_path, cursor=g0, offset=(4, 1))],
            page_width_cols=20,
            page_rows=5,
            foreground="#ffffff",
            background="#101820",
        )
        assert True in refresh_layouts
        overlay.clear(immediate=True)


def test_selection_overlay_solid_highlight_color_and_cache_invalidation(tmp_path: Path) -> None:
    """复制闪烁模式应以 100% 实底 highlight_color 绘制背景并保留原前景色字形，且能触发同选区重绘。"""
    page_path = tmp_path / "page-0.png"
    base = PillowImage.new("RGBA", (80, 40), (0, 0, 0, 0))
    # 在字素区域内画一个前景色字形像素 (15, 15)，其余留透明底。
    base.putpixel((15, 15), (240, 240, 240, 255))
    base.save(page_path)

    glyph = _glyph(0, x=10.0, top=10.0, width=12.0, height=16.0, text="甲")
    overlay = SelectionOverlay()

    # 1. 先按普通可视选区半透明绘制。
    overlay.paint(
        [PageSelectionRender(page=0, path=page_path, cursor=None, selected_glyphs=(glyph,))],
        page_width_cols=10,
        page_rows=4,
        foreground="#f0f0f0",
        background="#101820",
    )
    normal_bitmap = overlay.bitmaps[0]
    assert normal_bitmap is not None
    assert normal_bitmap.getpixel((11, 11)) == (240, 240, 240, 64)

    # 2. 同字素切换为不透明 ansi_blue 闪烁高亮：必须命中缓存失效并重绘实底蓝 + 原前景色文字。
    overlay.paint(
        [PageSelectionRender(page=0, path=page_path, cursor=None, selected_glyphs=(glyph,))],
        page_width_cols=10,
        page_rows=4,
        foreground="#f0f0f0",
        background="#101820",
        highlight_color="#1a5fb4",
        highlight_alpha=255,
    )
    flash_bitmap = overlay.bitmaps[0]
    assert flash_bitmap is not None
    assert flash_bitmap.getpixel((11, 11)) == (0x1A, 0x5F, 0xB4, 255)
    assert flash_bitmap.getpixel((15, 15)) == (240, 240, 240, 255)
    # 选区外仍保持透明
    assert flash_bitmap.getpixel((2, 2)) == (0, 0, 0, 0)
    overlay.clear(immediate=True)
