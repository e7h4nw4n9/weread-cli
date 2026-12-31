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
    assert session.status_text() == ""
    assert session.enter_cursor(snapshot)
    assert str(session.mode) == "cursor"
    assert session.cursor_glyph is not None and session.cursor_glyph.text == "一"
    assert session.status_text().startswith("光标定位")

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
    assert session.status_text().startswith("可视选区") and "已选 1 字" in session.status_text()

    assert session.move_horizontal(-1)
    assert session.move_horizontal(-1)
    assert session.selected_text() == "卯辰巳"
    assert session.selected_char_count() == 3
    assert session.status_text().startswith("可视选区") and "已选 3 字" in session.status_text()

    # 跨行向上扩展选区覆盖第 1 行至第 2 行部分内容。
    assert session.move_vertical(-1)
    assert session.selected_text() == "乙\n子丑寅卯辰巳"

    # 从可视选区退回光标态再退回普通态。
    assert session.exit_to_cursor()
    assert str(session.mode) == "cursor"
    assert session.selection_range() is None
    assert session.exit()
    assert not session.active
    assert session.status_text() == ""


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


def test_vim_line_viewport_goto_and_visual_swap_motions() -> None:
    """验证 0/$ 行首尾、H/M/L 视口顶中底、gg/{count}G/G 1-based 钳制直达与可视选区 o 换端。"""
    source = "<p>第一行甲乙</p><p>第二行丙丁</p><p>第三行戊己</p><p>第四行庚辛</p><p>第五行壬癸</p>"
    prepared = prepare_document(source, "epub")
    page_map, _ = _build_map(source, width=400, height=400, font_size=20.0)
    snapshot = build_selection_snapshot(prepared, page_map, [(0, 0.0, 400.0)])
    assert len(snapshot.lines) == 5
    assert all(line.left > 0 for line in snapshot.lines)

    session = TextSelectionSession()
    assert session.enter_cursor(snapshot)
    assert session.cursor_glyph is not None and session.cursor_glyph.text == "第"

    # $ 行尾、0 行首。
    assert session.move_line_end()
    assert session.cursor_glyph.text == "乙"
    assert session.move_line_start()
    assert session.cursor_glyph.text == "第"

    # L 末行、M 中间行（第 3 行）、H 首行。
    assert session.move_viewport_bottom()
    assert session.cursor_glyph.line_index == 4
    assert session.cursor_glyph.text == "第"
    assert session.move_viewport_middle()
    assert session.cursor_glyph.line_index == 2
    assert session.move_viewport_top()
    assert session.cursor_glyph.line_index == 0

    # {count}G 与越界钳制。
    assert session.goto_line(4)
    assert session.cursor_glyph.line_index == 3
    assert session.goto_line(999)
    assert session.cursor_glyph.line_index == 4
    assert session.goto_line(1)
    assert session.cursor_glyph.line_index == 0

    # 可视选区态 o 交换起止端点，继续移动可从另一端微调。
    assert session.enter_visual()
    assert session.move_horizontal(3)
    assert session.selected_text() == "第一行甲"
    assert session.swap_selection_ends()
    assert session.cursor_glyph.text == "第"
    assert session.move_horizontal(1)
    assert session.selected_text() == "一行甲"


def test_vim_word_motions_across_cjk_punctuation_and_ascii() -> None:
    """验证 w/b/e 在中文连续子句、中英标点与 ASCII 词间的轻量分词跳转与倍数支持。"""
    source = "<p>你好，世界！hello world.</p>"
    prepared = prepare_document(source, "epub")
    page_map, _ = _build_map(source, width=600, height=200, font_size=20.0)
    snapshot = build_selection_snapshot(prepared, page_map, [(0, 0.0, 200.0)])

    session = TextSelectionSession()
    assert session.enter_cursor(snapshot)
    assert session.cursor_glyph is not None and session.cursor_glyph.text == "你"

    # w 依次跳至「，」「世」「！」「h」「w」「.」。
    expected_w = ["，", "世", "！", "h", "w", "."]
    for expected in expected_w:
        assert session.move_word_forward()
        assert session.cursor_glyph.text == expected
    assert not session.move_word_forward()

    # 2b 一次回跳两个词首：. -> w -> h。
    assert session.move_word_backward(2)
    assert session.cursor_glyph.text == "h"
    assert session.move_word_backward(4)
    assert session.cursor_glyph.text == "你"
    assert not session.move_word_backward()

    # e 依次跳至词尾：好 -> ， -> 界 -> ！ -> o -> d -> .。
    expected_e = ["好", "，", "界", "！", "o", "d", "."]
    for expected in expected_e:
        assert session.move_word_end()
        assert session.cursor_glyph.text == expected
    assert not session.move_word_end()


def test_paragraph_motions_and_line_paragraph_yank_respect_page_truncation() -> None:
    """验证 {/} 段首跳转、yy/{count}yy 行复制与 yip/yap 段复制，且截断段落严格限定在当前可见页。"""
    multi_para = "<p>第一段甲乙</p><p>第二段丙丁</p><p>第三段戊己</p>"
    prep = prepare_document(multi_para, "epub")
    page_map, _ = _build_map(multi_para, width=400, height=400, font_size=20.0)
    snap = build_selection_snapshot(prep, page_map, [(0, 0.0, 400.0)])

    session = TextSelectionSession()
    assert session.enter_cursor(snap)
    assert session.yank_lines_text(1) == "第一段甲乙"
    assert session.yank_lines_text(2) == "第一段甲乙\n第二段丙丁"
    assert session.yank_lines_text(99) == "第一段甲乙\n第二段丙丁\n第三段戊己"

    # } 跳至下一段首，{ 回到上一段首。
    assert session.move_paragraph_forward()
    assert session.cursor_glyph is not None and session.cursor_glyph.text == "第"
    assert session.cursor_glyph.line_index == 1
    assert session.yank_paragraph_text() == "第二段丙丁"
    assert session.move_paragraph_forward(2)
    assert session.cursor_index == len(snap.glyphs) - 1
    assert session.move_paragraph_backward()
    assert session.cursor_glyph.line_index == 2
    assert session.cursor_glyph.column_index == 0
    assert session.move_paragraph_backward()
    assert session.cursor_glyph.line_index == 1

    # 单页截断段落：长段跨页后，当前页内的 yip/yap 与 {/} 严格限定在当前可见页内。
    long_para = "<p>开头段落</p><p>" + "一二三四五六七八九十" * 12 + "</p>"
    prep_long = prepare_document(long_para, "epub")
    map_long, page_count = _build_map(long_para, width=200, height=160, font_size=20.0)
    assert page_count >= 2
    snap_p0 = build_selection_snapshot(prep_long, map_long, [(0, 0.0, 160.0)])
    full_long_p0 = extract_text(snap_p0, 0, len(snap_p0.glyphs) - 1)
    assert full_long_p0.startswith("开头段落\n一二三")
    visible_second_para = full_long_p0.split("\n", 1)[1]
    assert len(visible_second_para) < 120

    trunc_session = TextSelectionSession()
    assert trunc_session.enter_cursor(snap_p0)
    assert trunc_session.move_paragraph_forward()
    assert trunc_session.yank_paragraph_text() == visible_second_para
    assert trunc_session.move_paragraph_forward()
    assert trunc_session.cursor_index == len(snap_p0.glyphs) - 1
    assert all(glyph.page == 0 for glyph in snap_p0.glyphs)


def test_dual_page_spread_switch_page_cross_page_navigation_and_clamped_paragraph_yank() -> None:
    """双页对开快照支持连续行号、Tab 切页、跨左右页移动/选区，以及跨左右页但截断在当前对开的 yip/yap。"""
    # 构造至少 3 页：第 1 段在第 0 页，第 2 段从第 0 页跨到第 1 页并继续延伸到第 2 页（下一对开）。
    html = "<p>左页引子</p><p>" + "甲乙丙丁戊己庚辛" * 16 + "</p>"
    prep = prepare_document(html, "epub")
    page_map, page_count = _build_map(html, width=180, height=150, font_size=20.0)
    assert page_count >= 3

    # 对开 0 包含左页 0 与右页 1（不含页 2）。
    snap_spread = build_selection_snapshot(prep, page_map, [(0, 0.0, 150.0), (1, 0.0, 150.0)])
    assert snap_spread.pages == (0, 1)
    left_lines = [line for line in snap_spread.lines if line.page == 0]
    right_lines = [line for line in snap_spread.lines if line.page == 1]
    assert left_lines and right_lines
    assert [line.index for line in snap_spread.lines] == list(range(len(snap_spread.lines)))
    assert right_lines[0].index == len(left_lines)

    session = TextSelectionSession()
    assert session.enter_cursor(snap_spread)
    assert session.cursor_glyph is not None and session.cursor_glyph.page == 0

    # Tab 一键切换至右页首字，再按 Tab 切回左页首字。
    assert session.switch_page() is True
    assert session.cursor_glyph.page == 1
    assert session.cursor_index == right_lines[0].start_glyph
    assert session.switch_page() is True
    assert session.cursor_glyph.page == 0
    assert session.cursor_index == left_lines[0].start_glyph

    # {count}G 直接跨页落点至右页首行，{count}k 跨页回到左页。
    assert session.goto_line(len(left_lines) + 1) is True
    assert session.cursor_glyph.page == 1
    assert session.move_vertical(-1) is True
    assert session.cursor_glyph.page == 0

    # 跨左右页的逻辑段落：yip 完整合并左右两页文本，但严格截断在当前对开（不含第 2 页）。
    assert session.move_paragraph_forward() is True
    yanked = session.yank_paragraph_text()
    full_spread_text = extract_text(snap_spread, 0, len(snap_spread.glyphs) - 1)
    expected_visible_para = full_spread_text.split("\n", 1)[1]
    assert yanked == expected_visible_para
    assert len(yanked) < len("甲乙丙丁戊己庚辛" * 16)
    assert "\n" not in yanked

    # 单页或奇数末页（仅 1 页）时 switch_page 安全无操作。
    snap_single = build_selection_snapshot(prep, page_map, [(2, 0.0, 150.0)])
    assert snap_single.pages == (2,)
    single_session = TextSelectionSession()
    assert single_session.enter_cursor(snap_single)
    assert single_session.switch_page() is False
    assert single_session.cursor_index == 0


def test_yank_word_motions_and_word_text_objects() -> None:
    """验证 yw/ye/yb（含屏首空操作、屏末含末字与计数）以及 yiw/yaw（含尾随/前导空白回退）。"""
    source = "<p>你好，世界！hello world.</p>"
    prepared = prepare_document(source, "epub")
    page_map, _ = _build_map(source, width=600, height=200, font_size=20.0)
    snapshot = build_selection_snapshot(prepared, page_map, [(0, 0.0, 200.0)])

    session = TextSelectionSession()
    assert session.enter_cursor(snapshot)

    # 屏首：yw 复制当前中文子句，2yw 含后续标点，ye 复制至词尾，yb 边界空操作，且均不移动光标。
    assert session.yank_motion_text("w") == "你好"
    assert session.yank_motion_text("w", count=2) == "你好，"
    assert session.yank_motion_text("e") == "你好"
    assert session.yank_motion_text("b") == ""
    assert session.cursor_index == 0

    # 移至 "hello" 的 'h'：yw 排他包含后续空格（停在 'w' 前），ye 仅含 "hello"，yiw/yaw 区分空格。
    assert session.move_word_forward(4)
    assert session.cursor_glyph is not None and session.cursor_glyph.text == "h"
    assert session.yank_motion_text("w") == "hello "
    assert session.yank_motion_text("w", count=2) == "hello world"
    assert session.yank_motion_text("e") == "hello"
    assert session.yank_motion_text("e", count=2) == "hello world"
    assert session.yank_motion_text("b") == "！"
    assert session.yank_word_text(around=False) == "hello"
    assert session.yank_word_text(around=True) == "hello "

    # 移至 "world" 中间的 'r'：yiw 扩展完整词，yaw 因右侧无空格回退吸收左侧空格。
    assert session.move_word_forward(1)
    assert session.move_horizontal(2)
    assert session.cursor_glyph.text == "r"
    assert session.yank_word_text(around=False) == "world"
    assert session.yank_word_text(around=True) == " world"

    # 移至末字 '.'：yw 到达可见屏末字时应包含末字自身。
    assert session.move_line_end()
    assert session.cursor_glyph.text == "."
    assert session.yank_motion_text("w") == "."
    assert session.yank_motion_text("e") == "."
    assert session.yank_motion_text("b") == "world"


def test_yank_char_line_viewport_goto_and_paragraph_motions() -> None:
    """验证 y0/y$/yh/yl 字符级、yj/yk/ygg/yG/yH/yM/yL 整行级与 y{/y} 段级复制规则。"""
    source = "<p>第一行甲乙</p><p>第二行丙丁</p><p>第三行戊己</p><p>第四行庚辛</p><p>第五行壬癸</p>"
    prepared = prepare_document(source, "epub")
    page_map, _ = _build_map(source, width=400, height=400, font_size=20.0)
    snapshot = build_selection_snapshot(prepared, page_map, [(0, 0.0, 400.0)])
    assert len(snapshot.lines) == 5

    session = TextSelectionSession()
    assert session.enter_cursor(snapshot)

    # 屏首：y0/yh/y{ 均为空操作；yl/2yl/y$/yj/y} 正常工作。
    assert session.yank_motion_text("0") == ""
    assert session.yank_motion_text("h") == ""
    assert session.yank_motion_text("{") == ""
    assert session.yank_motion_text("l") == "第"
    assert session.yank_motion_text("l", count=3) == "第一行"
    assert session.yank_motion_text("$") == "第一行甲乙"
    assert session.yank_motion_text("j") == "第一行甲乙\n第二行丙丁"
    assert session.yank_motion_text("j", count=2) == "第一行甲乙\n第二行丙丁\n第三行戊己"
    assert session.yank_motion_text("}") == "第一行甲乙"
    assert session.yank_motion_text("}", count=2) == "第一行甲乙\n第二行丙丁"

    # 移至第 3 行（索引 2）第 3 字「行」：验证反向/正向行内、整行与段级复制。
    assert session.goto_line(3)
    assert session.move_horizontal(2)
    assert session.cursor_glyph is not None and session.cursor_glyph.text == "行"
    assert session.yank_motion_text("0") == "第三"
    assert session.yank_motion_text("$") == "行戊己"
    assert session.yank_motion_text("h") == "三"
    assert session.yank_motion_text("h", count=2) == "第三"
    assert session.yank_motion_text("l", count=2) == "行戊"
    assert session.yank_motion_text("k") == "第二行丙丁\n第三行戊己"
    assert session.yank_motion_text("gg") == "第一行甲乙\n第二行丙丁\n第三行戊己"
    assert session.yank_motion_text("gg", count=4, explicit_count=True) == "第三行戊己\n第四行庚辛"
    assert session.yank_motion_text("G") == "第三行戊己\n第四行庚辛\n第五行壬癸"
    assert session.yank_motion_text("G", count=2, explicit_count=True) == "第二行丙丁\n第三行戊己"
    assert session.yank_motion_text("H") == "第一行甲乙\n第二行丙丁\n第三行戊己"
    assert session.yank_motion_text("H", count=2) == "第二行丙丁\n第三行戊己"
    assert session.yank_motion_text("M") == "第三行戊己"
    assert session.yank_motion_text("L") == "第三行戊己\n第四行庚辛\n第五行壬癸"
    assert session.yank_motion_text("L", count=2) == "第三行戊己\n第四行庚辛"
    assert session.yank_motion_text("{") == "第三"
    assert session.yank_motion_text("{", count=2) == "第二行丙丁\n第三"

    # 末段：y} 钳制至可见屏末字时应包含末字自身。
    assert session.goto_line(5)
    assert session.move_horizontal(2)
    assert session.yank_motion_text("}") == "行壬癸"


def test_yank_results_return_matching_glyph_slices() -> None:
    """所有 yank 入口应同时返回提取纯文本与对应的精确字素切片，空操作返回空字素元组。"""
    source = "<p>第一行甲乙</p><p>hello world.</p>"
    prepared = prepare_document(source, "epub")
    page_map, _ = _build_map(source, width=400, height=400, font_size=20.0)
    snapshot = build_selection_snapshot(prepared, page_map, [(0, 0.0, 400.0)])

    session = TextSelectionSession()
    assert session.enter_cursor(snapshot)

    line_yank = session.yank_lines(1)
    assert line_yank.text == "第一行甲乙"
    assert "".join(g.text for g in line_yank.glyphs) == "第一行甲乙"

    para_yank = session.yank_paragraph()
    assert para_yank.text == "第一行甲乙"
    assert para_yank.glyphs == line_yank.glyphs

    motion_yank = session.yank_motion("l", count=3)
    assert motion_yank.text == "第一行"
    assert "".join(g.text for g in motion_yank.glyphs) == "第一行"

    empty_yank = session.yank_motion("h")
    assert empty_yank.text == ""
    assert empty_yank.glyphs == ()

    # 切到第二行验证 yiw 与可视选区 yank_selection
    assert session.goto_line(2)
    word_yank = session.yank_word(around=False)
    assert word_yank.text == "hello"
    assert "".join(g.text for g in word_yank.glyphs) == "hello"

    assert session.enter_visual()
    assert session.move_horizontal(4)
    visual_yank = session.yank_selection()
    assert visual_yank.text == "hello"
    assert visual_yank.glyphs == session.selected_glyphs()

    # 双页对开跨页选区：yank_selection 返回的字素应同时覆盖左右两页。
    spread_source = "".join(f"<p>第{idx}段跨页测试文本</p>" for idx in range(1, 9))
    spread_prepared = prepare_document(spread_source, "epub")
    spread_map, _ = _build_map(spread_source, width=240, height=120, font_size=20.0)
    spread_snapshot = build_selection_snapshot(
        spread_prepared, spread_map, [(0, 0.0, 120.0), (1, 0.0, 120.0)]
    )
    assert spread_snapshot.pages == (0, 1)
    spread_session = TextSelectionSession()
    assert spread_session.enter_visual(spread_snapshot)
    assert spread_session.switch_page()
    spread_yank = spread_session.yank_selection()
    assert spread_yank.text
    assert {g.page for g in spread_yank.glyphs} == {0, 1}
