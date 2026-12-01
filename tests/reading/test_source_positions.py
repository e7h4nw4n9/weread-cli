"""验证源字符坐标与独立于排版的正文片段锚点。"""

from pathlib import Path
from typing import Any, cast

import pytest

from weread_tui.reading.source_positions import prepare_document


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

    from weread_tui.core.positions import PageMap, PageSpan, PositionError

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
    assert as_txt.revision == first.revision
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

    from weread_tui.account.credentials import Credentials
    from weread_tui.core.models import Book, Chapter, ChapterDocument
    from weread_tui.reading import source_positions
    from weread_tui.storage.progress import ProgressStore
    from weread_tui.sync.position_sync import PositionSync
    from weread_tui.terminal.terminal import TerminalCapabilities
    from weread_tui.ui.graphics_screen import GraphicsScreen
    from weread_tui.weread.provider import WereadProvider
    from weread_tui.weread.write_protocol import utf16_length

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
        provider, document, TerminalCapabilities(8, 16, True), progress=store, sync=sync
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
