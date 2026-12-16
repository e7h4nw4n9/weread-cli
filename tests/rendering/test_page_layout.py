"""验证自适应行宽与单/双页几何布局计算、DPI 无关性与页码/槽位映射。"""

from weread_cli.core.config import has_sufficient_viewport
from weread_cli.rendering.page_layout import (
    PageLayoutGeometry,
    resolve_page_layout,
    row_to_page_for_columns,
    spread_pages_for_index,
    visible_pages_for_columns,
)


def test_auto_layout_switches_across_narrow_center_and_dual_spread() -> None:
    """auto 模式下按视口列宽自动在窄屏铺满、中屏单栏居中与宽屏双页对开之间切换。"""
    # cell_width=10, font_size=18.0, line_width=36, margin_x=32:
    # 单页目标宽 = ceil((36 * 18.0 * 1.16 + 64) / 10) = 82 列，中缝 = 2 列，双页阈值 = 166 列。
    narrow = resolve_page_layout(
        viewport_cols=70,
        viewport_rows=40,
        cell_width=10,
        cell_height=20,
        font_size=18.0,
        margin_x=32,
        line_width=36,
        page_layout="auto",
    )
    assert narrow == PageLayoutGeometry(
        columns=1,
        page_cols=70,
        page_width=700,
        page_height=800,
        left_pad_cols=0,
        gutter_cols=0,
    )

    centered = resolve_page_layout(
        viewport_cols=120,
        viewport_rows=40,
        cell_width=10,
        cell_height=20,
        font_size=18.0,
        margin_x=32,
        line_width=36,
        page_layout="auto",
    )
    assert centered == PageLayoutGeometry(
        columns=1,
        page_cols=82,
        page_width=820,
        page_height=800,
        left_pad_cols=19,
        gutter_cols=0,
    )

    spread_threshold = resolve_page_layout(
        viewport_cols=166,
        viewport_rows=40,
        cell_width=10,
        cell_height=20,
        font_size=18.0,
        margin_x=32,
        line_width=36,
        page_layout="auto",
    )
    assert spread_threshold == PageLayoutGeometry(
        columns=2,
        page_cols=82,
        page_width=820,
        page_height=800,
        left_pad_cols=0,
        gutter_cols=2,
    )

    ultrawide = resolve_page_layout(
        viewport_cols=200,
        viewport_rows=40,
        cell_width=10,
        cell_height=20,
        font_size=18.0,
        margin_x=32,
        line_width=36,
        page_layout="auto",
    )
    assert ultrawide == PageLayoutGeometry(
        columns=2,
        page_cols=82,
        page_width=820,
        page_height=800,
        left_pad_cols=17,
        gutter_cols=2,
    )
    # 单栏居中与双页对开保持相同单页像素宽，可直接复用会话渲染缓存。
    assert centered.page_width == ultrawide.page_width == 820


def test_center_full_and_unlimited_line_width_modes() -> None:
    """center 始终单栏居中，full 与 line_width=0 均回退为整屏单栏铺满。"""
    center_only = resolve_page_layout(
        viewport_cols=200,
        viewport_rows=40,
        cell_width=10,
        cell_height=20,
        font_size=18.0,
        margin_x=32,
        line_width=36,
        page_layout="center",
    )
    assert center_only == PageLayoutGeometry(
        columns=1,
        page_cols=82,
        page_width=820,
        page_height=800,
        left_pad_cols=59,
        gutter_cols=0,
    )

    full_mode = resolve_page_layout(
        viewport_cols=200,
        viewport_rows=40,
        cell_width=10,
        cell_height=20,
        font_size=18.0,
        margin_x=32,
        line_width=36,
        page_layout="full",
    )
    unlimited = resolve_page_layout(
        viewport_cols=200,
        viewport_rows=40,
        cell_width=10,
        cell_height=20,
        font_size=18.0,
        margin_x=32,
        line_width=0,
        page_layout="auto",
    )
    expected_full = PageLayoutGeometry(
        columns=1,
        page_cols=200,
        page_width=2000,
        page_height=800,
        left_pad_cols=0,
        gutter_cols=0,
    )
    assert full_mode == expected_full
    assert unlimited == expected_full


def test_line_width_preserves_cjk_chars_per_line_across_1x_and_2x_dpi() -> None:
    """1x 与 2x Retina 屏幕下相同 line_width 均提供约 36 个汉字的净内容宽度。"""
    low_dpi = resolve_page_layout(
        viewport_cols=120,
        viewport_rows=40,
        cell_width=9,
        cell_height=18,
        font_size=16.2,
        margin_x=32,
        line_width=36,
        page_layout="auto",
    )
    retina_dpi = resolve_page_layout(
        viewport_cols=120,
        viewport_rows=40,
        cell_width=18,
        cell_height=36,
        font_size=32.4,
        margin_x=32,
        line_width=36,
        page_layout="auto",
    )
    low_chars = (low_dpi.page_width - 64) / (16.2 * 1.16)
    retina_chars = (retina_dpi.page_width - 64) / (32.4 * 1.16)
    assert 36.0 <= low_chars < 37.0
    assert 36.0 <= retina_chars < 37.0


def test_zoomed_font_degrades_from_dual_spread_to_centered_single_page() -> None:
    """在宽屏下放大字号使双页超出视口时，自动退化为单栏居中并保留足够内容宽度。"""
    layout = resolve_page_layout(
        viewport_cols=180,
        viewport_rows=40,
        cell_width=10,
        cell_height=20,
        font_size=27.0,
        margin_x=32,
        line_width=36,
        page_layout="auto",
    )
    assert layout == PageLayoutGeometry(
        columns=1,
        page_cols=120,
        page_width=1200,
        page_height=800,
        left_pad_cols=30,
        gutter_cols=0,
    )


def test_small_line_width_with_large_margin_respects_minimum_content_floor() -> None:
    """小行宽叠加超大 margin_x 时仍保证单页净内容区不跌破最低排版尺寸阈值。"""
    layout = resolve_page_layout(
        viewport_cols=100,
        viewport_rows=40,
        cell_width=8,
        cell_height=16,
        font_size=3.0,
        margin_x=180,
        line_width=20,
        page_layout="center",
    )
    assert layout.page_width == 456
    assert has_sufficient_viewport(layout.page_width, layout.page_height, margin_x=180, margin_y=24)


def test_geometry_helpers_map_spread_offsets_visible_pages_and_rows() -> None:
    """验证单/双页的对开总数、页槽偏移、可见页区间与锚点定位行号。"""
    spread = PageLayoutGeometry(
        columns=2,
        page_cols=82,
        page_width=820,
        page_height=800,
        left_pad_cols=17,
        gutter_cols=2,
    )
    assert spread.spread_count(0) == 0
    assert spread.spread_count(4) == 2
    assert spread.spread_count(5) == 3
    assert spread.page_offset(0, 40) == (17, 0)
    assert spread.page_offset(1, 40) == (101, 0)
    assert spread.page_offset(2, 40) == (17, 40)
    assert spread.page_offset(3, 40) == (101, 40)
    assert visible_pages_for_columns(0, 40, 40, 5, 2) == range(2)
    assert visible_pages_for_columns(40, 40, 40, 5, 2) == range(2, 4)
    assert visible_pages_for_columns(80, 40, 40, 5, 2) == range(4, 5)
    assert row_to_page_for_columns(40, 40, 5, 2) == 2
    assert row_to_page_for_columns(80, 40, 5, 2) == 4
    assert spread_pages_for_index(1, 5, 2) == [0, 1]
    assert spread_pages_for_index(4, 5, 2) == [4]
    # 双页定位至包含目标页的整对开起始行，不产生半截切页。
    assert spread.page_to_row(3, 250.0, page_rows=40, cell_height=20) == 40

    single = PageLayoutGeometry(
        columns=1,
        page_cols=82,
        page_width=820,
        page_height=800,
        left_pad_cols=19,
        gutter_cols=0,
    )
    assert single.spread_count(5) == 5
    assert single.page_offset(2, 40) == (19, 80)
    assert visible_pages_for_columns(80, 40, 40, 5, 1) == range(2, 3)
    assert row_to_page_for_columns(80, 40, 5, 1) == 2
    assert single.page_to_row(2, 250.0, page_rows=40, cell_height=20) == 92
