"""验证纯领域选区快照、单页逐字/逐行移动与原文纯文本还原。"""

from support.fake_layout import layout_html

from weread_cli.core.positions import PageMap, PageSpan
from weread_cli.reading.source_positions import prepare_document
from weread_cli.reading.text_selection import (
    TextSelectionSession,
    build_selection_snapshot,
    extract_text,
)
from weread_cli.rendering.graphics_render import build_page_map


def _build_map(
    source: str,
    *,
    format_name: str = "epub",
    width: int = 240,
    height: int = 320,
    font_size: float = 20.0,
) -> tuple[PageMap, int]:
    """用确定性内存分页引擎为 source 构建 PageMap 与总页数。"""
    prepared = prepare_document(source, format_name)
    result = layout_html(
        prepared.html,
        stylesheet="",
        images={},
        runs={run_id: run.text for run_id, run in prepared.runs.items()},
        width=width,
        height=height,
        font_size=font_size,
    )
    page_map = build_page_map(
        prepared.revision,
        {
            "spans": result.spans,
            "annotations": result.annotations,
            "cross_chapter_pages": result.cross_chapter_pages,
        },
    )
    return page_map, result.page_count


def test_snapshot_filters_images_footnotes_and_restricts_to_single_visible_page() -> None:
    """纯图片页无可选字素；多页文档单页快照严格排除图片/脚注占位与其他页内容。"""
    pure_image = '<p><img src="cover.jpg"/></p>'
    img_prepared = prepare_document(pure_image, "epub")
    img_map, _ = _build_map(pure_image)
    empty_snapshot = build_selection_snapshot(img_prepared, img_map, [(0, 0.0, 320.0)])
    assert empty_snapshot.glyphs == ()
    assert empty_snapshot.lines == ()

    session = TextSelectionSession()
    assert not session.enter_cursor(empty_snapshot)
    assert not session.enter_visual(empty_snapshot)
    assert not session.active

    # 构造足够长以跨两页的文本，并夹入图片与脚注标记。
    body = (
        '<p>首句<img class="qqreader-footnote" alt="注释内容" src="note.png"/>'
        '插图前<img src="pic.jpg"/>插图后' + "甲乙丙丁戊己庚辛" * 16 + "</p>"
    )
    prepared = prepare_document(body, "epub")
    page_map, page_count = _build_map(body, width=200, height=160, font_size=20.0)
    assert page_count >= 2

    snap_p0 = build_selection_snapshot(prepared, page_map, [(0, 0.0, 160.0)])
    assert snap_p0.pages == (0,)
    assert all(glyph.page == 0 for glyph in snap_p0.glyphs)
    text_p0 = extract_text(snap_p0, 0, len(snap_p0.glyphs) - 1)
    assert text_p0.startswith("首句插图前插图后")
    assert "\ufffc" not in text_p0
    assert "[注]" not in text_p0
    assert "注释内容" not in text_p0


def test_cursor_movement_curswant_clamping_and_visual_selection_lifecycle() -> None:
    """验证单页逐字/逐行移动、纵向保留期望水平列感、页首尾严格钳制与三态流转。"""
    # 三行：第 0 行 6 字、第 1 行短行 2 字、第 2 行 6 字。
    source = "<p>一二三四五六<br/>甲乙<br/>子丑寅卯辰巳</p>"
    prepared = prepare_document(source, "epub")
    page_map, _ = _build_map(source, width=400, height=320, font_size=20.0)
    snapshot = build_selection_snapshot(prepared, page_map, [(0, 0.0, 320.0)])
    assert len(snapshot.lines) == 3

    session = TextSelectionSession()
    assert session.status_suffix() == ""
    assert session.enter_cursor(snapshot)
    assert str(session.mode) == "cursor"
    assert session.cursor_glyph is not None and session.cursor_glyph.text == "一"
    assert "光标定位" in session.status_suffix()

    # 页首向左、向上严格钳制。
    assert not session.move_horizontal(-1)
    assert not session.move_vertical(-1)
    assert session.cursor_index == 0

    # 向右移动 4 步到达第 0 行「五」（列索引 4）。
    for _ in range(4):
        assert session.move_horizontal(1)
    assert session.cursor_glyph.text == "五"

    # 向下到短行第 1 行落在最右侧「乙」，再向下到第 2 行恢复期望列感落回「辰」（列索引 4）。
    assert session.move_vertical(1)
    assert session.cursor_glyph.text == "乙"
    assert session.move_vertical(1)
    assert session.cursor_glyph.text == "辰"

    # 末行继续向下钳制；向右移到页尾「巳」后继续向右钳制。
    assert not session.move_vertical(1)
    assert session.move_horizontal(1)
    assert session.cursor_glyph.text == "巳"
    assert not session.move_horizontal(1)

    # 在「巳」处起选并反向扩展至「卯」（含 3 字：卯辰巳）。
    assert session.enter_visual()
    assert str(session.mode) == "visual"
    assert session.selected_text() == "巳"
    assert "已选 1 字" in session.status_suffix()

    assert session.move_horizontal(-1)
    assert session.move_horizontal(-1)
    assert session.selected_text() == "卯辰巳"
    assert session.selected_char_count() == 3
    assert "已选 3 字" in session.status_suffix()

    # 跨行向上扩展选区覆盖第 1 行至第 2 行部分内容。
    assert session.move_vertical(-1)
    assert session.selected_text() == "乙\n子丑寅卯辰巳"

    # 从可视选区退回光标态再退回普通态。
    assert session.exit_to_cursor()
    assert str(session.mode) == "cursor"
    assert session.selection_range() is None
    assert session.exit()
    assert not session.active
    assert session.status_suffix() == ""


def test_extract_text_handles_soft_wrap_cjk_english_br_pre_txt_and_paragraphs() -> None:
    """准确还原同段软换行（中无缝/英留空）、显式 <br>、多段 \\n 及 <pre>/txt 字面换行。"""
    # 1. 中文长段软换行无缝拼接 + 多段 \n + <br> 硬换行。
    html_cn = "<p>春眠不觉晓处处闻啼鸟夜来风雨声花落知多少</p><p>第一行<br/>第二行</p>"
    prep_cn = prepare_document(html_cn, "epub")
    # 窄宽度迫使第一段软折为多行。
    map_cn, _ = _build_map(html_cn, width=180, height=400, font_size=20.0)
    snap_cn = build_selection_snapshot(prep_cn, map_cn, [(0, 0.0, 400.0)])
    assert len(snap_cn.lines) >= 4
    assert (
        extract_text(snap_cn, 0, len(snap_cn.glyphs) - 1)
        == "春眠不觉晓处处闻啼鸟夜来风雨声花落知多少\n第一行\n第二行"
    )

    # 2. 英文同段软换行（模拟排版层在折行处丢弃行尾空格后仍恢复词间单空格）及行内标签间空白。
    html_en = "<p><span>hello</span> <span>world</span></p>"
    prep_en = prepare_document(html_en, "epub")
    map_en, _ = _build_map(html_en, width=400, height=200, font_size=20.0)
    snap_en = build_selection_snapshot(prep_en, map_en, [(0, 0.0, 200.0)])
    assert extract_text(snap_en, 0, len(snap_en.glyphs) - 1) == "hello world"

    # 构造折行丢弃空格的 PageMap（贴合 WeasyPrint 真实行尾去空格行为）。
    soft_en = "<p>hello world</p>"
    prep_soft = prepare_document(soft_en, "epub")
    dropped_space_map = PageMap(
        revision=prep_soft.revision,
        spans=[
            PageSpan(
                run_id="t0",
                start=0,
                end=5,
                page=0,
                line=0,
                top=24.0,
                bottom=44.0,
                nonblank_characters=5,
                cells=[
                    {
                        "start": i,
                        "end": i + 1,
                        "x": 32.0 + i * 11.0,
                        "top": 24.0,
                        "width": 11.0,
                        "height": 20.0,
                    }
                    for i in range(5)
                ],
            ),
            PageSpan(
                run_id="t0",
                start=6,
                end=11,
                page=0,
                line=1,
                top=56.0,
                bottom=76.0,
                nonblank_characters=5,
                cells=[
                    {
                        "start": 6 + i,
                        "end": 7 + i,
                        "x": 32.0 + i * 11.0,
                        "top": 56.0,
                        "width": 11.0,
                        "height": 20.0,
                    }
                    for i in range(5)
                ],
            ),
        ],
    )
    snap_dropped = build_selection_snapshot(prep_soft, dropped_space_map, [(0, 0.0, 200.0)])
    assert extract_text(snap_dropped, 0, len(snap_dropped.glyphs) - 1) == "hello world"

    # 3. <pre> 与 TXT 保留字面换行与缩进。
    html_pre = "<pre>def f():\n    return 1</pre>"
    prep_pre = prepare_document(html_pre, "epub")
    map_pre, _ = _build_map(html_pre, width=400, height=200, font_size=20.0)
    snap_pre = build_selection_snapshot(prep_pre, map_pre, [(0, 0.0, 200.0)])
    assert extract_text(snap_pre, 0, len(snap_pre.glyphs) - 1) == "def f():\n    return 1"

    txt_src = "第一行内容\n第二行内容\n\n第三段"
    prep_txt = prepare_document(txt_src, "txt")
    map_txt, _ = _build_map(txt_src, format_name="txt", width=400, height=300, font_size=20.0)
    snap_txt = build_selection_snapshot(prep_txt, map_txt, [(0, 0.0, 300.0)])
    assert extract_text(snap_txt, 0, len(snap_txt.glyphs) - 1) == txt_src
