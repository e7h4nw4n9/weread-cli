"""阅读锚点与当前分页结果，统一使用 Unicode 码点索引。"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import cached_property

from weread_cli.core.annotations import Annotation

LAYOUT_WHITESPACE = " \t\r\n\f"


class PositionError(ValueError):
    """正文版本或布局无法准确定位，调用者不得猜测替代位置。"""


@dataclass(frozen=True)
class ContentAnchor:
    """run_id 标识正文片段，text_offset 为其字符偏移，revision 为原文版本。"""

    run_id: str
    text_offset: int
    revision: str


@dataclass(frozen=True)
class SourceRun:
    """text 与原始 source_spans 对应；图片使用对象占位字符；其余字段仅用于选区文本还原，不影响正文版本。"""

    text: str
    source_spans: tuple[tuple[int, int], ...]
    paragraph_id: int = 0
    hard_breaks_before: int = 0
    whitespace_before: bool = False
    preserve_newlines: bool = False


@dataclass(frozen=True)
class PreparedDocument:
    """html 为带来源标记的排版输入，runs 保留原文与规范化文本的只读关联，legacy_revision 记录旧版原始字节哈希。"""

    html: str
    runs: Mapping[str, SourceRun]
    revision: str
    source_length: int
    legacy_revision: str = ""

    def anchor_from_source(self, offset: int) -> ContentAnchor:
        """把原始 offset 转为内容锚点，标签位置接续后面的字符。"""
        if not 0 <= offset <= self.source_length:
            raise PositionError("源位置超出当前章节范围。")
        following: ContentAnchor | None = None
        last: ContentAnchor | None = None
        for run_id, run in self.runs.items():
            for index, (start, end) in enumerate(run.source_spans):
                anchor = ContentAnchor(run_id, index, self.revision)
                if start <= offset < end:
                    return anchor
                if following is None and start >= offset:
                    following = anchor
                last = anchor
        result = following if following is not None else last
        if result is None:
            raise PositionError("当前章节没有可定位的可见内容。")
        return result

    def accepts_revision(self, revision: str) -> bool:
        """判断 revision 是否匹配当前规范化正文版本或兼容的旧版原始字节哈希。"""
        return revision == self.revision or (
            bool(self.legacy_revision) and revision == self.legacy_revision
        )

    def normalize_anchor(self, anchor: ContentAnchor) -> ContentAnchor:
        """校验 anchor 版本与片段边界；若为兼容旧版原始字节哈希则规范化为当前正文版本。"""
        if not self.accepts_revision(anchor.revision):
            raise PositionError("正文版本已变化，旧锚点不能直接复用。")
        run = self.runs.get(anchor.run_id)
        if run is None or not 0 <= anchor.text_offset < len(run.source_spans):
            raise PositionError("阅读锚点不属于当前章节。")
        if anchor.revision != self.revision:
            return ContentAnchor(anchor.run_id, anchor.text_offset, self.revision)
        return anchor

    def source_offset(self, anchor: ContentAnchor) -> int:
        """把 anchor 转回原始正文坐标，不将实体展开误当成原文长度。"""
        normalized = self.normalize_anchor(anchor)
        return self.runs[normalized.run_id].source_spans[normalized.text_offset][0]


@dataclass(frozen=True)
class PageSpan:
    """run_id 的 start/end 字符区间实际出现在 page 页。"""

    run_id: str
    start: int
    end: int
    page: int
    line: int = -1
    top: float = 0
    bottom: float = 0
    nonblank_characters: int = 0
    cells: list[dict[str, int | float]] = field(default_factory=list)
    image_kind: str | None = None


@dataclass(frozen=True)
class VisibleLine:
    """最终布局行的 anchor/page、像素 top/bottom 与非空白 Unicode 码点数量。"""

    anchor: ContentAnchor
    page: int
    top: float
    bottom: float
    nonblank_characters: int


@dataclass(frozen=True)
class CharacterBox:
    """anchor/end 标识原文字素区间，page/x/top/width/height 来自原生排版像素矩形。"""

    anchor: ContentAnchor
    end: int
    page: int
    x: float
    top: float
    width: float
    height: float


@dataclass(frozen=True)
class PageMap:
    """仅保存当前排版的字符区间与可交互注释，不把页码当作持久化进度。"""

    revision: str
    spans: list[PageSpan]
    annotations: tuple[Annotation, ...] = ()
    cross_chapter_pages: tuple[int, ...] = ()

    def visible_annotations(self, page: int, top: float, bottom: float) -> list[Annotation]:
        """返回 page 内与像素区间 top/bottom 相交的可交互注释，保持阅读顺序。"""
        return [
            item
            for item in self.annotations
            if item.page == page and (item.top + max(item.height, 1.0)) > top and item.top < bottom
        ]

    def locate(self, anchor: ContentAnchor) -> int:
        """返回实际包含 anchor 的页面；无法匹配时明确失败。"""
        if anchor.revision != self.revision:
            raise PositionError("正文版本已变化，无法沿用旧阅读位置。")
        for span in self.spans:
            if span.run_id == anchor.run_id and span.start <= anchor.text_offset < span.end:
                return span.page
        raise PositionError("当前排版无法定位原字符，未退回章节或段落开头。")

    def first_anchor(self, page: int) -> ContentAnchor | None:
        """优先以 page 内首段文字定位，纯图片页使用图片对象锚点。"""
        candidates = [span for span in self.spans if span.page == page]
        if not candidates:
            return None
        first = next(
            (span for span in candidates if not span.run_id.startswith("i")), candidates[0]
        )
        return ContentAnchor(first.run_id, first.start, self.revision)

    @cached_property
    def _lines(self) -> dict[tuple[int, int], VisibleLine]:
        """合并同一原生行的源片段，图片保留对象锚点且字符数为零。"""
        groups: dict[tuple[int, int], list[PageSpan]] = {}
        for index, span in enumerate(self.spans):
            key = span.page, span.line if span.line >= 0 else -index - 1
            groups.setdefault(key, []).append(span)
        return {
            key: VisibleLine(
                ContentAnchor(parts[0].run_id, parts[0].start, self.revision),
                parts[0].page,
                min(part.top for part in parts),
                max(part.bottom for part in parts),
                sum(part.nonblank_characters for part in parts),
            )
            for key, parts in groups.items()
        }

    def visible_lines(self, page: int, top: float, bottom: float) -> list[VisibleLine]:
        """返回 page 内与像素区间 top/bottom 相交的最终行，不按页比例估计字符。"""
        return [
            line
            for line in self._lines.values()
            if line.page == page and line.bottom > top and line.top < bottom
        ]

    def readable_images(self, page: int, top: float, bottom: float) -> list[PageSpan]:
        """返回 page 中与实际视口 top/bottom 相交的成功图片；缺图占位不计入。"""
        return [
            span
            for span in self.spans
            if span.page == page
            and span.image_kind == "image"
            and span.bottom > top
            and span.top < bottom
        ]

    def line_for(self, anchor: ContentAnchor) -> VisibleLine:
        """定位实际包含 anchor 的布局行；版本不符或内容不可见时拒绝猜测。"""
        page = self.locate(anchor)
        index, span = next(
            (index, span)
            for index, span in enumerate(self.spans)
            if span.page == page
            and span.run_id == anchor.run_id
            and span.start <= anchor.text_offset < span.end
        )
        return self._lines[page, span.line if span.line >= 0 else -index - 1]

    @cached_property
    def characters(self) -> list[CharacterBox]:
        """保留实际显示的字素顺序和源身份，图片不作为文字光标停靠点。"""
        return [
            CharacterBox(
                ContentAnchor(span.run_id, int(cell["start"]), self.revision),
                int(cell["end"]),
                span.page,
                float(cell["x"]),
                float(cell["top"]),
                float(cell["width"]),
                float(cell["height"]),
            )
            for span in self.spans
            for cell in span.cells
        ]

    @cached_property
    def _character_indices(self) -> dict[ContentAnchor, int]:
        """为逐字移动建立字素起点索引，不反复扫描整章。"""
        return {cell.anchor: index for index, cell in enumerate(self.characters)}

    def character_for(self, anchor: ContentAnchor) -> CharacterBox | None:
        """定位 anchor 所属字素，组合字符内部的锚点仍指向完整字素矩形。"""
        if anchor.revision != self.revision:
            raise PositionError("正文版本已变化，无法定位光标。")
        index = self._character_indices.get(anchor)
        if index is not None:
            return self.characters[index]
        return next(
            (
                cell
                for cell in self.characters
                if cell.anchor.run_id == anchor.run_id
                and cell.anchor.text_offset <= anchor.text_offset < cell.end
            ),
            None,
        )

    def adjacent_character(self, anchor: ContentAnchor, offset: int) -> CharacterBox | None:
        """沿实际字素顺序从 anchor 移动 offset；边界不猜测其他章节内容。"""
        cell = self.character_for(anchor)
        if cell is None:
            return None
        target = self._character_indices[cell.anchor] + offset
        return self.characters[target] if 0 <= target < len(self.characters) else None
