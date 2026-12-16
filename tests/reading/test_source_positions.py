"""验证源字符坐标与独立于排版的正文片段锚点。"""

from pathlib import Path
from typing import Any, cast

import pytest

from weread_cli.reading.source_positions import prepare_document


def test_entities_and_unicode_keep_raw_source_coordinates() -> None:
    """实体展开按 Unicode 码点索引，同时保留其原始源范围。"""
    prepared = prepare_document("<p>甲&amp;乙😀</p>")
    run = next(iter(prepared.runs.values()))
    assert run.text == "甲&乙😀"
    assert run.source_spans == ((3, 4), (4, 9), (9, 10), (10, 11))
    anchor = prepared.anchor_from_source(6)
    assert anchor.text_offset == 1
    assert prepared.source_offset(anchor) == 4


def test_inline_boundaries_create_runs_without_splitting_each_character() -> None:
    """行内强调边界可分片，长段不逐字添加元素。"""
    prepared = prepare_document("<p>甲乙<em>丙丁</em>戊己</p>")
    assert [run.text for run in prepared.runs.values()] == ["甲乙", "丙丁", "戊己"]
    assert prepared.html.count("data-weread-run=") == 3


def test_normalization_removes_soft_hyphen_and_unifies_line_endings() -> None:
    """规范化后的索引仍可追溯到原始软连字符和 CRLF 周围的位置。"""
    prepared = prepare_document("a\u00adb\r\nc", format_name="txt")
    run = next(iter(prepared.runs.values()))
    assert run.text == "ab\nc"
    assert run.source_spans == ((0, 1), (2, 3), (3, 5), (5, 6))


def test_revision_changes_and_missing_characters_fail_explicitly() -> None:
    """跨正文版本或丢失的字符没有可猜测的替代页码。"""
    import pytest

    from weread_cli.core.positions import PageMap, PageSpan, PositionError

    prepared = prepare_document("<p>甲乙</p>")
    anchor = prepared.anchor_from_source(4)
    mapping = PageMap(prepared.revision, [PageSpan("t0", 0, 1, 0)])
    with pytest.raises(PositionError, match="无法定位"):
        mapping.locate(anchor)
    changed = prepare_document("<p>甲丙</p>")
    with pytest.raises(PositionError, match="版本已变化"):
        changed.source_offset(anchor)


def test_table_whitespace_keeps_original_structure() -> None:
    """结构标签之间的空白不产生非法行内包装元素。"""
    prepared = prepare_document("<table>\n<tr><td>内容</td></tr>\n</table>")
    assert "<table>\n<tr>" in prepared.html
    assert "</tr>\n</table>" in prepared.html
    assert [run.text for run in prepared.runs.values()] == ["内容"]


def test_xhtml_self_closing_non_void_tags_expand_without_shifting_offsets() -> None:
    """HTML 非 void 自闭合标签在排版输入中展开，但原文坐标、void 与 SVG/Math 保持原样。"""
    source = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<html xmlns="http://www.w3.org/1999/xhtml">'
        '<head><title/><link href="a.css" rel="stylesheet"/></head>'
        '<body><a id="top"/><div class="sep" /><p>甲<br/>乙<img src="x.png"/></p>'
        '<svg viewBox="0 0 10 10"><path d="M0 0"/></svg><svg/></body></html>'
    )
    prepared = prepare_document(source)
    assert "<title></title>" in prepared.html
    assert '<a id="top"></a>' in prepared.html
    assert '<div class="sep" ></div>' in prepared.html
    assert '<link href="a.css" rel="stylesheet"/>' in prepared.html
    assert "<br/>" in prepared.html
    assert '<path d="M0 0"/>' in prepared.html
    assert 'data-weread-run="i4"/>' in prepared.html
    anchor = prepared.anchor_from_source(source.index("乙"))
    assert prepared.source_offset(anchor) == source.index("乙")


def test_prepare_document_reuses_immutable_mapping_by_revision_and_format_with_bounded_cache() -> (
    None
):
    """相同正文版本与格式复用不可变映射，变更版本或格式隔离，超出容量按有界策略淘汰。"""
    source = "<p>版本复用测试甲乙丙</p>"
    first = prepare_document(source, "epub")
    second = prepare_document(source, "epub")
    assert first is second

    as_txt = prepare_document(source, "txt")
    assert as_txt is not first
    assert as_txt.revision != first.revision
    assert as_txt.revision == first.legacy_revision
    assert as_txt.html != first.html

    changed = prepare_document("<p>版本复用测试甲乙丁</p>", "epub")
    assert changed is not first
    assert changed.revision != first.revision

    first_run = next(iter(first.runs.values()))
    assert isinstance(first_run.source_spans, tuple)
    with pytest.raises(TypeError):
        cast(Any, first.runs)["extra"] = first_run

    # 超出有界容量后淘汰最久未用条目，最近条目保持复用且重新解析结果语义一致。
    oldest_source = "<p>有界淘汰样本-0</p>"
    oldest = prepare_document(oldest_source, "epub")
    newest_source = ""
    newest = oldest
    for index in range(1, 25):
        newest_source = f"<p>有界淘汰样本-{index}</p>"
        newest = prepare_document(newest_source, "epub")
    assert prepare_document(newest_source, "epub") is newest
    rebuilt_oldest = prepare_document(oldest_source, "epub")
    assert rebuilt_oldest is not oldest
    assert rebuilt_oldest == oldest


@pytest.mark.parametrize(
    "format_name,source",
    [
        ("txt", "长章正文😀甲乙丙丁戊己" * 200),
        ("epub", "<p>长章正文😀甲乙丙丁</p><p>第二段戊己庚辛</p>"),
    ],
)
def test_resume_graphics_and_position_sync_reuse_prepared_mapping(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    format_name: str,
    source: str,
) -> None:
    """tmp_path/monkeypatch 隔离进度库，format_name/source 覆盖 TXT 与 EPUB；校验续读、图形页与保存位置复用映射。"""
    import httpx

    from weread_cli.account.credentials import Credentials
    from weread_cli.core.models import Book, Chapter, ChapterDocument
    from weread_cli.reading import source_positions
    from weread_cli.storage.progress import ProgressStore
    from weread_cli.sync.position_sync import PositionSync
    from weread_cli.terminal.terminal import TerminalCapabilities
    from weread_cli.ui.graphics_screen import GraphicsScreen, GraphicsSessionOptions
    from weread_cli.weread.provider import WereadProvider
    from weread_cli.weread.write_protocol import utf16_length

    original_normalize = source_positions.normalize_characters
    normalize_calls = 0

    def tracked_normalize(characters: list[str], spans: list[tuple[int, int]]) -> Any:
        """透传 characters/spans 并统计源文本规范化次数，验证缓存命中未重新解析整章。"""
        nonlocal normalize_calls
        normalize_calls += 1
        return original_normalize(characters, spans)

    monkeypatch.setattr(source_positions, "normalize_characters", tracked_normalize)
    book = Book("reader", "book-o05", "长章测试")
    chapter = Chapter("ch-1", "第一章")
    document = ChapterDocument(book, chapter, source, format_name)

    prepared = prepare_document(document.source, document.format)
    initial_calls = normalize_calls
    assert initial_calls > 0

    first_offset = source.index("😀")
    second_offset = source.index("乙")
    third_offset = source.rindex("丁")
    first_anchor = prepared.anchor_from_source(first_offset)
    second_anchor = prepared.anchor_from_source(second_offset)
    third_anchor = prepared.anchor_from_source(third_offset)

    # 续读位置校验与图形书页初始化应直接复用同一份源映射。
    assert (
        prepare_document(document.source, document.format).source_offset(first_anchor)
        == first_offset
    )
    store = ProgressStore(tmp_path / "progress.sqlite3")
    provider = WereadProvider(
        Credentials(vid="reader", skey="session"),
        httpx.MockTransport(lambda _: httpx.Response(200, json={})),
        tmp_path / "resources",
    )
    sync = PositionSync(provider, store, book)
    screen = GraphicsScreen(
        provider,
        document,
        TerminalCapabilities(8, 16, True),
        session=GraphicsSessionOptions(progress=store, sync=sync),
    )
    assert screen.prepared is prepared

    # 连续移动位置保存本地阅读记录与待同步事件不触发重复解析，且偏移与时间保持准确。
    for anchor, expected_offset, stamp in (
        (first_anchor, first_offset, 1001.5),
        (second_anchor, second_offset, 1002.5),
        (third_anchor, third_offset, 1003.5),
    ):
        saved = sync.record(document, anchor, updated_at=stamp)
        assert saved.anchor == anchor
        assert saved.updated_at == stamp
        assert prepared.source_offset(saved.anchor) == expected_offset
        pending = store.pending_position(book.account_id, book.book_id)
        assert pending is not None
        assert pending.position == saved
        assert pending.offset == utf16_length(source[:expected_offset])

    assert normalize_calls == initial_calls


def test_canonical_revision_ignores_dynamic_image_urls_and_non_content_attributes() -> None:
    """动态图片地址、冗余排版属性、头部声明与注释变化不改变正文版本，且缓存按原始正文隔离。"""
    from hashlib import sha256

    from weread_cli.core.models import Book, Chapter, ChapterDocument
    from weread_cli.weread.write_protocol import utf16_length

    base = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        "<!DOCTYPE html>"
        '<html xmlns="http://www.w3.org/1999/xhtml">'
        "<head><title>旧标题</title><style>p{color:red}</style></head>"
        "<!-- 头部注释一 -->"
        "<body>"
        '<p class="a" data-wr-co="10" style="text-indent:2em">甲&amp;乙😀</p>'
        '<img src="https://res.weread.qq.com/wrepub/CB_1_tokenA.jpg" '
        'width="600" height="400" data-w="600px" data-ratio="1.5"/>'
        '<svg viewBox="0 0 100 100"><image xlink:href="https://res.weread.qq.com/wrepub/CB_2_a.jpg"/></svg>'
        '<p>前文<img class="qqreader-footnote" alt="脚注甲" src="../Images/note.png" width="12"/>续文</p>'
        "</body></html>"
    )
    rotated = (
        '<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="zh-CN">'
        '<head><title>新标题</title><link rel="stylesheet" href="v2.css"/></head>'
        "<body>"
        "<!-- 正文内注释 -->"
        '<p class="b" data-w-new="800px" data-wr-co="99">甲&amp;乙😀</p>'
        '<img data-ratio="1.5" data-w="600px" data-w="600px" '
        'src="https://res.weread.qq.com/wrepub/CB_1_very_long_rotated_tokenB_999999.jpg">'
        '<svg viewBox="0 0 200 200"><image xlink:href="https://res.weread.qq.com/wrepub/CB_2_b.jpg"/></svg>'
        '<p>前文<img src="https://res.weread.qq.com/note_v2.png" class="qqreader-footnote" alt="脚注甲">续文</p>'
        "</body></html>"
    )

    first = prepare_document(base, "epub")
    second = prepare_document(rotated, "epub")

    assert first.revision == second.revision
    assert first.legacy_revision == sha256(base.encode()).hexdigest()
    assert second.legacy_revision == sha256(rotated.encode()).hexdigest()
    assert first.legacy_revision != second.legacy_revision
    assert first is not second
    assert "CB_1_tokenA.jpg" in first.html
    assert "CB_1_very_long_rotated_tokenB_999999.jpg" in second.html
    assert "CB_1_tokenA.jpg" not in second.html

    # 同一正文版本但不同原始正文时，UTF-16 源偏移仍按各自当前原始正文精确计算。
    anchor = first.anchor_from_source(base.index("续文"))
    first_offset = first.source_offset(anchor)
    second_offset = second.source_offset(anchor)
    assert first_offset == base.index("续文")
    assert second_offset == rotated.index("续文")
    assert utf16_length(base[:first_offset]) != utf16_length(rotated[:second_offset])
    assert utf16_length(rotated[:second_offset]) == utf16_length(rotated[: rotated.index("续文")])

    # ChapterDocument.revision 与 PreparedDocument.revision 保持单一真相源。
    book, chapter = Book("reader", "b1", "书"), Chapter("c1", "章")
    doc_base = ChapterDocument(book, chapter, base, "epub")
    doc_rotated = ChapterDocument(book, chapter, rotated, "epub")
    assert doc_base.revision == first.revision
    assert doc_rotated.revision == second.revision
    assert doc_base.revision == doc_rotated.revision


def test_canonical_revision_changes_on_visible_content_entities_annotations_or_structure() -> None:
    """可见正文、实体展开文本、注释文本或结构标签变化必须改变版本；纯文本保持原始字节哈希兼容。"""
    from hashlib import sha256

    base = (
        "<html><body>"
        "<p>甲&amp;乙</p>"
        '<p>引文<img class="qqreader-footnote" alt="注释一" src="../Images/note.png"/>尾字</p>'
        '<aside id="fn1" style="display:none">隐藏注释一</aside>'
        "</body></html>"
    )
    base_rev = prepare_document(base, "epub").revision

    variants = {
        "visible_text": base.replace("尾字", "尾文"),
        "entity_text": base.replace("&amp;", "&lt;"),
        "footnote_alt": base.replace("注释一", "注释二"),
        "hidden_annotation_text": base.replace("隐藏注释一", "隐藏注释二"),
        "structure_tag": base.replace("<p>甲&amp;乙</p>", "<div>甲&amp;乙</div>"),
        "inline_tag": base.replace("尾字", "<em>尾字</em>"),
        "added_image": base.replace("</body>", '<img src="https://example.invalid/a.jpg"/></body>'),
    }
    for name, variant in variants.items():
        assert prepare_document(variant, "epub").revision != base_rev, name

    txt_source = "纯文本正文甲乙丙\r\n第二行"
    txt_prepared = prepare_document(txt_source, "txt")
    assert txt_prepared.revision == sha256(txt_source.encode()).hexdigest()
    assert txt_prepared.legacy_revision == txt_prepared.revision


def test_legacy_raw_hash_anchor_normalizes_and_rejects_changed_or_out_of_bounds() -> None:
    """旧版原始字节哈希锚点可无缝规范化为当前正文版本；内容真变或片段越界仍明确抛 PositionError。"""
    from weread_cli.core.positions import ContentAnchor, PositionError

    source = "<p>旧版锚点兼容测试</p>"
    prepared = prepare_document(source, "epub")
    assert prepared.legacy_revision != prepared.revision

    legacy_anchor = ContentAnchor("t0", 2, prepared.legacy_revision)
    assert prepared.accepts_revision(prepared.revision)
    assert prepared.accepts_revision(prepared.legacy_revision)
    assert not prepared.accepts_revision("unrelated-revision")

    normalized = prepared.normalize_anchor(legacy_anchor)
    assert normalized == ContentAnchor("t0", 2, prepared.revision)
    assert prepared.source_offset(legacy_anchor) == source.index("锚")

    with pytest.raises(PositionError, match="不属于当前章节"):
        prepared.normalize_anchor(ContentAnchor("t0", 99, prepared.legacy_revision))
    with pytest.raises(PositionError, match="不属于当前章节"):
        prepared.normalize_anchor(ContentAnchor("t99", 0, prepared.legacy_revision))

    changed = prepare_document("<p>旧版锚点已改测试</p>", "epub")
    with pytest.raises(PositionError, match="版本已变化"):
        changed.normalize_anchor(legacy_anchor)
    with pytest.raises(PositionError, match="版本已变化"):
        changed.source_offset(legacy_anchor)


async def test_load_resume_normalizes_legacy_local_anchor_and_preserves_changed_for_ui() -> None:
    """本地续读对匹配的旧版原始字节哈希锚点自动规范化；内容真实变化时不崩溃而交由界面保留旧记录。"""
    from weread_cli.core.models import Book, Chapter, ChapterDocument
    from weread_cli.core.positions import ContentAnchor
    from weread_cli.reading.reading_resume import ResumePlan, load_resume
    from weread_cli.sync.models import ReadingProgress

    book = Book("reader", "b1", "书")
    chapter = Chapter("c1", "章")
    source = '<p>旧版续读<img src="https://res.weread.qq.com/wrepub/CB_1.jpg"/>续文</p>'
    document = ChapterDocument(book, chapter, source, "epub")
    prepared = prepare_document(source, "epub")

    class StubProvider:
        """最小桩提供者，固定返回指定章节文档以验证 load_resume 接缝行为。"""

        using_cache = False

        async def get_chapter(
            self, target_book: Book, target_chapter: Chapter, *, prefer_cache: bool = False
        ) -> ChapterDocument:
            """返回预置章节文档。"""
            assert target_book == book and target_chapter == chapter
            return document

    legacy = ContentAnchor("t2", 1, prepared.legacy_revision)
    plan = ResumePlan(
        ReadingProgress("reader", "b1", "c1", legacy, 100.0), None, "采用本地阅读位置。"
    )
    loaded_doc, point, _ = await load_resume(cast(Any, StubProvider()), book, [chapter], plan)
    assert loaded_doc == document
    assert point.anchor == ContentAnchor("t2", 1, prepared.revision)

    # 内容真实变化时，load_resume 不应直接抛出导致加载失败，而应原样交由图形页提示并保留旧记录。
    stale = ContentAnchor("t0", 0, "stale-old-revision")
    stale_plan = ResumePlan(
        ReadingProgress("reader", "b1", "c1", stale, 100.0), None, "采用本地阅读位置。"
    )
    _, stale_point, _ = await load_resume(cast(Any, StubProvider()), book, [chapter], stale_plan)
    assert stale_point.anchor == stale


def test_prepare_document_records_paragraph_break_whitespace_and_pre_metadata_without_changing_revision_or_html() -> (
    None
):
    """源文档解析记录段落、显式硬换行、行内折叠空白与保留换行上下文，且不改变正文版本、HTML 输出与渲染缓存指纹。"""
    from hashlib import sha256

    from weread_cli.rendering.session_render_cache import build_render_fingerprint

    source = (
        "<p><span>hello</span> <span>world</span><br/>第二行"
        '<img class="qqreader-footnote" alt="注" src="n.png"/>续</p>'
        "<pre>a\nb</pre>"
    )
    prepared = prepare_document(source, "epub")

    # 严格锁死既有正文版本与 HTML 排版输出零变更。
    assert prepared.revision == "9b0b6d41ca877a3a1acdcd9e109763ded0a20a09244e7722ca182b31d34d2aee"
    assert prepared.html == (
        '<p><span><weread-text data-weread-run="t0">hello</weread-text></span> '
        '<span><weread-text data-weread-run="t1">world</weread-text></span>'
        '<br/><weread-text data-weread-run="t2">第二行</weread-text>'
        '<img class="qqreader-footnote" alt="注" src="n.png" data-weread-run="i3"/>'
        '<weread-text data-weread-run="t4">续</weread-text></p>'
        '<pre><weread-text data-weread-run="t5">a\nb</weread-text></pre>'
    )
    fingerprint = build_render_fingerprint(
        revision=prepared.revision,
        stylesheet="",
        images={},
        width=800,
        height=600,
        font_size=20.0,
        line_height=1.6,
        foreground="#ffffff",
        background="#000000",
    )
    assert fingerprint.revision == prepared.revision

    t0, t1, t2, t4, t5 = (
        prepared.runs["t0"],
        prepared.runs["t1"],
        prepared.runs["t2"],
        prepared.runs["t4"],
        prepared.runs["t5"],
    )
    assert t0.paragraph_id == t1.paragraph_id == t2.paragraph_id == t4.paragraph_id
    assert t5.paragraph_id > t4.paragraph_id
    assert t0.whitespace_before is False
    assert t1.whitespace_before is True
    assert t2.hard_breaks_before == 1 and t2.whitespace_before is False
    assert t4.hard_breaks_before == 0 and t4.whitespace_before is False
    assert t0.preserve_newlines is False and t5.preserve_newlines is True

    # 连续 <br><br>、嵌套块级元素与 <pre> 跨标签换行均准确记录。
    rich = (
        "<div><p>段一<br><br>段一末</p><p>段二</p></div>"
        "<pre><span>line1</span>\n<span>line2</span></pre>"
    )
    rich_doc = prepare_document(rich, "epub")
    assert rich_doc.runs["t0"].paragraph_id == rich_doc.runs["t1"].paragraph_id
    assert rich_doc.runs["t1"].hard_breaks_before == 2
    assert rich_doc.runs["t2"].paragraph_id > rich_doc.runs["t1"].paragraph_id
    assert rich_doc.runs["t2"].hard_breaks_before == 0
    assert rich_doc.runs["t3"].preserve_newlines is True
    assert rich_doc.runs["t4"].preserve_newlines is True
    assert rich_doc.runs["t4"].hard_breaks_before == 1

    # TXT 格式标记保留字面换行且正文版本不变。
    txt_source = "第一行\n第二行"
    txt_doc = prepare_document(txt_source, "txt")
    assert txt_doc.revision == sha256(txt_source.encode()).hexdigest()
    assert txt_doc.runs["t0"].preserve_newlines is True
    assert txt_doc.runs["t0"].paragraph_id == 0
