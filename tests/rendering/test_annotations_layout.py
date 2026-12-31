"""验证书籍注释提取、三种注释分类、排版坐标及角标编码契约。"""

from pathlib import Path

import pypdfium2 as pdfium  # type: ignore[import-untyped]
import pytest

from weread_cli.core.annotations import assign_hint_labels
from weread_cli.reading.source_positions import prepare_document
from weread_cli.rendering.graphics_render import RenderSession, RenderWorkerProcess
from weread_cli.rendering.render_spec import PageRenderSpec


def test_assign_hint_labels_uses_single_keys_then_prefix_free_pairs() -> None:
    """35 个以内使用 1-9 与 a-z 单键直达，超出后切换为无前缀歧义的双字母编码。"""
    assert assign_hint_labels(0) == []
    assert assign_hint_labels(1) == ["1"]
    assert assign_hint_labels(9) == ["1", "2", "3", "4", "5", "6", "7", "8", "9"]
    assert assign_hint_labels(10) == ["1", "2", "3", "4", "5", "6", "7", "8", "9", "a"]

    for count in (35, 36, 100):
        labels = assign_hint_labels(count)
        assert len(labels) == count
        assert len(set(labels)) == count
        assert not any(
            other.startswith(item) for item in labels for other in labels if item != other
        )

    thirty_five = assign_hint_labels(35)
    assert all(len(label) == 1 for label in thirty_five)
    assert thirty_five[0] == "1" and thirty_five[-1] == "z"

    thirty_six = assign_hint_labels(36)
    assert all(len(label) == 2 for label in thirty_six)
    assert thirty_six[:2] == ["aa", "ab"]


@pytest.mark.macos_native
@pytest.mark.asyncio(loop_scope="module")
async def test_qqreader_footnote_extracts_popup_annotation_and_preserves_anchors(
    tmp_path: Path,
    native_render_worker: RenderWorkerProcess,
) -> None:
    """情况 1：非空 qqreader-footnote 排为紧凑 [注] 角标并提取为弹窗注释，且不破坏原文锚点与有效插图统计。"""
    source = '<p>前文<img alt="详细注释文本" class="qqreader-footnote" src="../Images/note.png"/>后文</p>'
    prepared = prepare_document(source)
    before_anchor = prepared.anchor_from_source(source.index("前文"))
    after_anchor = prepared.anchor_from_source(source.index("后文"))
    session = RenderSession(tmp_path, worker=native_render_worker)
    try:
        count = await session.paginate(
            prepared, spec=PageRenderSpec(width=320, height=400), stylesheet="", images={}
        )
        assert count == 1
        assert session.page_map is not None
        assert session.page_map.locate(before_anchor) == 0
        assert session.page_map.locate(after_anchor) == 0
        assert prepared.source_offset(before_anchor) == source.index("前文")
        assert prepared.source_offset(after_anchor) == source.index("后文")
        assert not session.page_map.readable_images(0, 0, 400)

        annotations = session.page_map.annotations
        assert len(annotations) == 1
        note = annotations[0]
        assert note.kind == "popup"
        assert note.text == "详细注释文本"
        assert note.page == 0
        assert note.width > 0 and note.height > 0
        assert session.page_map.visible_annotations(0, 0, 400) == [note]
        assert session.page_map.visible_annotations(0, 300, 400) == []
        with pdfium.PdfDocument(await session.export_pdf()) as document:
            page = document[0]
            text = page.get_textpage()
            try:
                rendered = text.get_text_range()
                assert "[注]" in rendered
                assert "图片未加载" not in rendered
                assert "详细注释文本" not in rendered
            finally:
                text.close()
                page.close()
    finally:
        await session.close()


@pytest.mark.macos_native
@pytest.mark.asyncio(loop_scope="module")
async def test_anchor_links_resolve_jump_hidden_popup_and_filter_non_interactive_markers(
    tmp_path: Path,
    native_render_worker: RenderWorkerProcess,
) -> None:
    """覆盖情况 1（隐藏脚注兼容）、情况 2（章内可见与空锚点跳转）及情况 3（仅标记与不可解析链接过滤）。"""
    source = (
        "<p>正文"
        '<a href="#note-1"><sup>[1]</sup></a>'
        '<a href="#note-empty"><sup>[2]</sup></a>'
        '<a href="#note-name"><sup>[3]</sup></a>'
        '<a href="#hidden-fn"><sup>[4]</sup></a>'
        '<a href="#missing"><sup>[5]</sup></a>'
        '<a href="ch2.xhtml#other"><sup>[6]</sup></a>'
        '<a href="https://example.invalid/note"><sup>[7]</sup></a>'
        '<img alt="   " class="qqreader-footnote" src="../Images/note.png"/>'
        "<sup>[8]</sup>"
        '<a href="#note-1"><img alt="嵌套弹窗" class="qqreader-footnote" src="../Images/note.png"/></a>'
        "</p>"
        '<div style="page-break-before: always;"></div>'
        '<p id="note-1">1. 第一条章尾注释。</p>'
        '<p><a id="note-empty"></a>2. 空锚点之后的章尾注释。</p>'
        '<p><a name="note-name"></a>3. name 属性锚点注释。</p>'
        '<aside id="hidden-fn" style="display: none;">这是隐藏的 EPUB3 脚注正文。</aside>'
    )
    prepared = prepare_document(source)
    session = RenderSession(tmp_path, worker=native_render_worker)
    try:
        count = await session.paginate(
            prepared, spec=PageRenderSpec(width=320, height=300), stylesheet="", images={}
        )
        assert count >= 2
        assert session.page_map is not None
        annotations = session.page_map.annotations
        # 有效注释共 5 条：note-1 跳转、note-empty 跳转、note-name 跳转、hidden-fn 隐藏弹窗、嵌套 qqreader-footnote 弹窗（去重）。
        assert len(annotations) == 5
        assert [item.kind for item in annotations] == ["jump", "jump", "jump", "popup", "popup"]

        jumps = [item for item in annotations if item.kind == "jump"]
        assert all(item.page == 0 for item in jumps)
        assert all(item.target_page == 1 for item in jumps)
        assert jumps[0].target_top is not None
        assert jumps[1].target_top is not None
        assert jumps[2].target_top is not None
        assert jumps[0].target_top < jumps[1].target_top < jumps[2].target_top

        popups = [item for item in annotations if item.kind == "popup"]
        assert [item.text for item in popups] == ["这是隐藏的 EPUB3 脚注正文。", "嵌套弹窗"]
    finally:
        await session.close()


@pytest.mark.macos_native
@pytest.mark.asyncio(loop_scope="module")
async def test_relative_xhtml_href_targeting_same_chapter_resolves_as_jump(
    tmp_path: Path,
    native_render_worker: RenderWorkerProcess,
) -> None:
    """带自身相对路径前缀的同章锚点（如 ../Text/ch01.xhtml#b1）应识别为章内跳转，跨章链接记录为跨章页。"""
    source = (
        "<p>正文"
        '<a href="../Text/03-4-Section007.xhtml#b1" id="a1"><sup>[1]</sup></a>'
        '<a href="../Text/page_1_split_7.xhtml#other-chap-id"><sup>[2]</sup></a>'
        "</p>"
        '<div style="page-break-before: always;"></div>'
        '<p><a id="b1"></a>1. 本章尾注内容。</p>'
    )
    prepared = prepare_document(source)
    session = RenderSession(tmp_path, worker=native_render_worker)
    try:
        count = await session.paginate(
            prepared, spec=PageRenderSpec(width=320, height=300), stylesheet="", images={}
        )
        assert count >= 2
        assert session.page_map is not None
        assert len(session.page_map.annotations) == 1
        jump = session.page_map.annotations[0]
        assert jump.kind == "jump"
        assert jump.page == 0
        assert jump.target_page == 1
        assert 0 in session.page_map.cross_chapter_pages
    finally:
        await session.close()
