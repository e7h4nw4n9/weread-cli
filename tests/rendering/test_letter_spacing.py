"""验证双基准阅读字间距计算、字符三分类与渲染输入层非破坏性分段行为。"""

import xml.etree.ElementTree as ET
from pathlib import Path

import pypdfium2  # type: ignore[import-untyped]
import pytest

from weread_cli.reading.source_positions import prepare_document
from weread_cli.rendering.graphics_render import RenderSession, RenderWorkerProcess
from weread_cli.rendering.letter_spacing import (
    DEFAULT_LETTER_SPACING_SCALE,
    apply_letter_spacing_spans,
    classify_spacing_char,
    effective_letter_spacing,
)
from weread_cli.rendering.render_spec import PageRenderSpec


def test_effective_letter_spacing_scales_cjk_and_latin_baselines() -> None:
    """阅读字间距倍率按中英文各自基准等比例缩放，支持归零并拒绝负值。"""
    assert DEFAULT_LETTER_SPACING_SCALE == 1.0
    assert effective_letter_spacing(0.0) == (0.0, 0.0)
    assert effective_letter_spacing(1.0) == (0.16, 0.02)
    assert effective_letter_spacing(1.2) == (0.192, 0.024)
    assert effective_letter_spacing(2.0) == (0.32, 0.04)
    with pytest.raises(ValueError, match="不能小于零"):
        effective_letter_spacing(-0.2)


def test_classify_spacing_char_separates_cjk_punctuation_and_latin() -> None:
    """东亚方块字归入 cjk，中文全角标点与破折号/省略号归入 punct，英文数字归入 latin。"""
    for character in ("汉", "〇", "㐀", "あ", "カ", "한"):
        assert classify_spacing_char(character) == "cjk", character
    for character in ("，", "。", "！", "《", "》", "—", "…", "“", "”", "　", "・"):
        assert classify_spacing_char(character) == "punct", character
    for character in ("A", "z", "0", " ", ",", ".", "-", "("):
        assert classify_spacing_char(character) == "latin", character


def test_apply_letter_spacing_spans_splits_weread_text_preserving_run_and_tail() -> None:
    """混合文本的 weread-text 原地拆分为同 data-weread-run 节点并保留 tail 与纯文本顺序。"""
    root = ET.fromstring(
        '<div><p><weread-text data-weread-run="t0">中文——Python，测试</weread-text>tail</p></div>'
    )
    apply_letter_spacing_spans(root)
    paragraph = root.find("p")
    assert paragraph is not None
    nodes = list(paragraph)
    assert [
        (node.tag, node.get("data-weread-run"), node.get("class"), node.text) for node in nodes
    ] == [
        ("weread-text", "t0", "weread-cjk", "中文"),
        ("weread-text", "t0", "weread-punct", "——"),
        ("weread-text", "t0", None, "Python"),
        ("weread-text", "t0", "weread-punct", "，"),
        ("weread-text", "t0", "weread-cjk", "测试"),
    ]
    assert nodes[-1].tail == "tail"


def test_apply_letter_spacing_spans_marks_single_category_in_place() -> None:
    """单一分类的 weread-text 仅原地加类而不拆建多余节点，纯英文节点保持原样。"""
    root = ET.fromstring(
        "<div>"
        '<weread-text data-weread-run="t0">纯中文</weread-text>'
        '<weread-text data-weread-run="t1">ASCII 123</weread-text>'
        "</div>"
    )
    apply_letter_spacing_spans(root)
    nodes = list(root)
    assert len(nodes) == 2
    assert nodes[0].get("class") == "weread-cjk"
    assert nodes[1].get("class") is None


def test_apply_letter_spacing_spans_skips_code_svg_and_footnote_markers() -> None:
    """代码块、SVG、样式脚本、XML 注释与脚注标记子树不参与字间距节点拆分。"""
    root = ET.fromstring(
        "<div>"
        '<pre><weread-text data-weread-run="t0">中文代码</weread-text></pre>'
        '<code><weread-text data-weread-run="t1">内联中文</weread-text></code>'
        '<span class="weread-footnote-marker" data-weread-run="i0">[注]</span>'
        "<svg><text>图内中文</text></svg>"
        "<style>.a { color: red; }</style>"
        "</div>"
    )
    comment = ET.Comment("中文注释内容")
    root.append(comment)
    apply_letter_spacing_spans(root)
    pre_node = root.find("./pre/weread-text")
    code_node = root.find("./code/weread-text")
    footnote_node = root.find("./span")
    svg_text = root.find("./svg/text")
    assert pre_node is not None and pre_node.get("class") is None
    assert code_node is not None and code_node.get("class") is None
    assert footnote_node is not None and footnote_node.get("class") == "weread-footnote-marker"
    assert svg_text is not None and len(list(svg_text)) == 0
    assert comment.text == "中文注释内容" and len(list(comment)) == 0


def test_apply_letter_spacing_spans_wraps_plain_html_text_without_span_tag() -> None:
    """无 weread-text 的普通 HTML 使用自定义 weread-ls 包裹中文与标点，英文保持裸文本。"""
    root = ET.fromstring("<div><p>中文<em>测试</em>ABC，好</p></div>")
    apply_letter_spacing_spans(root)
    paragraph = root.find("p")
    assert paragraph is not None
    assert "".join(paragraph.itertext()) == "中文测试ABC，好"
    tags_and_classes = [
        (node.tag, node.get("class"), "".join(node.itertext()), node.tail) for node in paragraph
    ]
    assert tags_and_classes == [
        ("weread-ls", "weread-cjk", "中文", None),
        ("em", None, "测试", "ABC"),
        ("weread-ls", "weread-punct", "，", None),
        ("weread-ls", "weread-cjk", "好", None),
    ]
    em = paragraph.find("em")
    assert em is not None
    assert [(child.tag, child.get("class"), child.text) for child in em] == [
        ("weread-ls", "weread-cjk", "测试")
    ]


def _middle_char_width(session: RenderSession, index: int) -> float:
    """读取已分页会话中第 index 个字符的真实字素矩形宽度（含整份 letter-spacing）。"""
    assert session.page_map is not None
    return session.page_map.characters[index].width


def _dash_ink_segments(pdf_path: Path) -> int:
    """统计 PDF 首页中破折号墨迹在水平投影上的连通段数。"""
    document = pypdfium2.PdfDocument(pdf_path)
    try:
        bitmap = document[0].render(scale=2.0).to_pil().convert("L")
    finally:
        document.close()
    width, height = bitmap.size
    pixels = bitmap.load()
    assert pixels is not None
    columns = [any(int(pixels[x, y]) < 200 for y in range(height)) for x in range(width)]
    return sum(
        1
        for index, active in enumerate(columns)
        if active and (index == 0 or not columns[index - 1])
    )


@pytest.mark.macos_native
@pytest.mark.asyncio(loop_scope="module")
async def test_render_scales_cjk_and_latin_spacing_and_strips_book_override(
    tmp_path: Path,
    native_render_worker: RenderWorkerProcess,
) -> None:
    """真实排版下中英文按各自基准随倍率同步变化，且原书 letter-spacing 覆盖被剥离。"""
    source = (
        '<p class="tight">甲乙丙丁</p>'
        '<p class="tight" style="letter-spacing: 0px !important;">ABCD</p>'
    )
    stylesheet = (
        ".tight { font-family: 'Verdana', 'Songti SC', serif; letter-spacing: 0px !important; }"
    )
    prepared = prepare_document(source)
    measurements: dict[float, tuple[float, float]] = {}

    for scale in (0.0, 1.0, 2.0):
        session = RenderSession(tmp_path / f"scale-{scale}", worker=native_render_worker)
        try:
            await session.paginate(
                prepared,
                spec=PageRenderSpec(
                    width=480,
                    height=320,
                    font_size=20,
                    line_height=1.6,
                    letter_spacing_scale=scale,
                    foreground="#000000",
                ),
                stylesheet=stylesheet,
                images={},
            )
            # 索引 2 为中间汉字「丙」，索引 6 为中间英文「C」（首字受 ::first-letter 独立成盒）。
            measurements[scale] = (
                _middle_char_width(session, 2),
                _middle_char_width(session, 6),
            )
        finally:
            await session.close()

    cjk_0, latin_0 = measurements[0.0]
    cjk_1, latin_1 = measurements[1.0]
    cjk_2, latin_2 = measurements[2.0]
    assert cjk_0 == pytest.approx(20.0, abs=0.05)
    assert cjk_1 - cjk_0 == pytest.approx(3.2, abs=0.05)
    assert cjk_2 - cjk_0 == pytest.approx(6.4, abs=0.05)
    assert latin_1 - latin_0 == pytest.approx(0.4, abs=0.05)
    assert latin_2 - latin_0 == pytest.approx(0.8, abs=0.05)


@pytest.mark.macos_native
@pytest.mark.asyncio(loop_scope="module")
async def test_render_keeps_em_dash_connected_and_exempts_code_and_footnotes(
    tmp_path: Path,
    native_render_worker: RenderWorkerProcess,
) -> None:
    """破折号在多倍字间距下保持单一连通墨迹，代码块与脚注角标不受字间距拉宽且锚点注释准确。"""
    dash_prepared = prepare_document("<p>——</p>")
    for scale in (1.0, 2.0):
        session = RenderSession(tmp_path / f"dash-{scale}", worker=native_render_worker)
        try:
            await session.paginate(
                dash_prepared,
                spec=PageRenderSpec(
                    width=240,
                    height=160,
                    font_size=20,
                    letter_spacing_scale=scale,
                    foreground="#000000",
                ),
                stylesheet="",
                images={},
                write_pdf=True,
            )
            assert _dash_ink_segments(await session.export_pdf()) == 1
        finally:
            await session.close()

    mixed_source = (
        '<p class="drop">中文——Python，测试'
        '<img class="qqreader-footnote" alt="脚注说明"/>'
        '<a href="#n1">注1</a></p>'
        "<pre>甲乙丙丁</pre>"
        "<p><code>戊己庚辛</code></p>"
        '<p id="n1">目标注释</p>'
    )
    mixed_prepared = prepare_document(mixed_source)
    pre_anchor = mixed_prepared.anchor_from_source(mixed_source.index("丙"))
    code_anchor = mixed_prepared.anchor_from_source(mixed_source.index("庚"))
    exempt_metrics: dict[float, tuple[float, float, float]] = {}
    for scale in (0.0, 2.0):
        session = RenderSession(tmp_path / f"mixed-{scale}", worker=native_render_worker)
        try:
            await session.paginate(
                mixed_prepared,
                spec=PageRenderSpec(
                    width=480,
                    height=400,
                    font_size=20,
                    letter_spacing_scale=scale,
                    foreground="#000000",
                ),
                stylesheet="p.drop { text-indent: 2em; } p.drop::first-letter { font-size: 1.5em; }",
                images={},
            )
            mapping = session.page_map
            assert mapping is not None
            assert len(mapping.annotations) == 2
            popup_marker = next(item for item in mapping.annotations if item.kind == "popup")
            pre_cell = mapping.character_for(pre_anchor)
            code_cell = mapping.character_for(code_anchor)
            assert pre_cell is not None and code_cell is not None
            exempt_metrics[scale] = (pre_cell.width, code_cell.width, popup_marker.width)
        finally:
            await session.close()
    assert exempt_metrics[2.0] == pytest.approx(exempt_metrics[0.0], abs=0.01)
