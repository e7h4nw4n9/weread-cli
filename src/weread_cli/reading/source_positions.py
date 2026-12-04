"""规范化正文片段并保留实体、换行与原始字符坐标的映射。"""

from collections import OrderedDict
from hashlib import sha256
from html import escape, unescape
from html.parser import HTMLParser
from types import MappingProxyType
from typing import Any

from weread_cli.core.positions import LAYOUT_WHITESPACE, PreparedDocument, SourceRun
from weread_cli.reading.document import is_footnote_marker

HTML_VOID_ELEMENTS = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)
FOREIGN_ROOT_ELEMENTS = frozenset({"svg", "math"})
_HIDDEN_SKIP_TAGS = frozenset({"head", "script", "style"})
# head/script/style 整体不计入正文版本；svg 根节点计为对象占位，其内部子树同样隐藏跳过。
_HIDDEN_CONTAINER_TAGS = _HIDDEN_SKIP_TAGS | frozenset({"svg"})
_CANONICAL_VERSION_PREFIX = b"weread-html-v1\n"
_TOKEN_TEXT = "T"
_TOKEN_VOID = "V"
_TOKEN_START = "S"
_TOKEN_END = "E"
_PREPARED_CACHE_LIMIT = 16
_PREPARED_CACHE: OrderedDict[tuple[str, str], PreparedDocument] = OrderedDict()


def _update_canonical_token(digest: Any, *parts: str) -> None:
    """以长度前缀编码将 parts 写入 digest，消除字段拼接歧义。"""
    digest.update(f"{len(parts)}:".encode("ascii"))
    for part in parts:
        encoded = part.encode("utf-8")
        digest.update(f"{len(encoded)}:".encode("ascii"))
        digest.update(encoded)
    digest.update(b"\n")


def normalize_characters(characters: list[str], spans: list[tuple[int, int]]) -> SourceRun:
    """规范化 characters 及对应 spans，保留普通空白供 CSS 排版。"""
    text: list[str] = []
    positions: list[tuple[int, int]] = []
    index = 0
    while index < len(characters):
        character = characters[index]
        start, end = spans[index]
        if character == "\r":
            if index + 1 < len(characters) and characters[index + 1] == "\n":
                index += 1
                end = spans[index][1]
            character = "\n"
        if character not in ("\u00ad", "\ufeff"):
            text.append(character)
            positions.append((start, end))
        index += 1
    return SourceRun("".join(text), tuple(positions))


class SourceParser(HTMLParser):
    """按原始文本节点标记来源，不逐字插入元素，也不执行页面脚本。"""

    def __init__(self, source: str) -> None:
        """source 为未经显示转换的章节 XHTML。"""
        super().__init__(convert_charrefs=False)
        self.source = source
        self.lines = [0] + [
            index + 1 for index, character in enumerate(source) if character == "\n"
        ]
        self.output: list[str] = []
        self.runs: dict[str, SourceRun] = {}
        self.characters: list[str] = []
        self.spans: list[tuple[int, int]] = []
        self.hidden = 0
        self.foreign = 0
        self._canonical = sha256(_CANONICAL_VERSION_PREFIX)

    @property
    def canonical_revision(self) -> str:
        """返回基于可见正文片段与结构骨架计算的规范化正文版本。"""
        return self._canonical.hexdigest()

    def current_source_offset(self) -> int:
        """返回当前回调在原始 Unicode 字符串中的位置。"""
        line, column = self.getpos()
        return self.lines[line - 1] + column

    def flush_text(self) -> None:
        """将一个原始文本节点规范化为单一来源片段。"""
        run = normalize_characters(self.characters, self.spans)
        self.characters, self.spans = [], []
        if run.text and not run.text.strip(LAYOUT_WHITESPACE):
            # 表格等结构标签之间的空白不能包入自定义元素。
            self.output.append(escape(run.text, quote=False))
        elif run.text:
            run_id = f"t{len(self.runs)}"
            self.runs[run_id] = run
            _update_canonical_token(self._canonical, _TOKEN_TEXT, run_id, run.text)
            self.output.append(
                f'<weread-text data-weread-run="{run_id}">{escape(run.text, quote=False)}</weread-text>'
            )

    def handle_data(self, data: str) -> None:
        """data 是原始文本；隐藏范围保持原样但不产生阅读锚点。"""
        if self.hidden:
            self.output.append(data)
        else:
            start = self.current_source_offset()
            self.characters.extend(data)
            self.spans.extend((start + index, start + index + 1) for index in range(len(data)))

    def entity(self, prefix: str, name: str) -> None:
        """记录 prefix/name 组成的实体，展开字符共同指向原始实体范围。"""
        start = self.current_source_offset()
        end = start + len(prefix) + len(name)
        if self.source[end : end + 1] == ";":
            end += 1
        raw = self.source[start:end]
        if self.hidden:
            self.output.append(raw)
        else:
            value = unescape(raw)
            self.characters.extend(value)
            self.spans.extend([(start, end)] * len(value))

    def handle_entityref(self, name: str) -> None:
        """解码 name 对应的 HTML 命名实体。"""
        self.entity("&", name)

    def handle_charref(self, name: str) -> None:
        """解码 name 对应的十进制或十六进制字符实体。"""
        self.entity("&#", name)

    def marked_tag(self, tag: str) -> tuple[str, str | None]:
        """保留 tag 的原始写法，仅给图片或 SVG 根节点附加来源标识并返回 (标签原文, run_id)。"""
        raw = self.get_starttag_text()
        assert raw is not None
        run_id: str | None = None
        if not self.hidden and tag in ("img", "svg"):
            run_id = f"i{len(self.runs)}"
            start = self.current_source_offset()
            self.runs[run_id] = SourceRun("\ufffc", ((start, start + len(raw)),))
            end = raw.rfind("/>") if raw.endswith("/>") else len(raw) - 1
            raw = raw[:end] + f' data-weread-run="{run_id}"' + raw[end:]
        return raw, run_id

    def _record_tag(
        self,
        tag: str,
        attrs: list[tuple[str, str | None]],
        run_id: str | None,
        *,
        self_closing: bool,
    ) -> None:
        """将可见结构标签 tag、attrs 中的脚注注释文本及可选 run_id 纳入规范化摘要；self_closing 为真时补记结束标记，忽略动态图片地址与非内容属性。"""
        if tag in HTML_VOID_ELEMENTS:
            if tag == "img" and run_id is not None:
                attributes = dict(attrs)
                if is_footnote_marker(attributes):
                    note_text = (
                        (attributes.get("alt") or "").replace("\r\n", "\n").replace("\r", "\n")
                    )
                    _update_canonical_token(
                        self._canonical, _TOKEN_VOID, "img", run_id, "footnote", note_text
                    )
                else:
                    _update_canonical_token(self._canonical, _TOKEN_VOID, "img", run_id)
            else:
                _update_canonical_token(self._canonical, _TOKEN_VOID, tag)
            return
        if run_id is not None:
            _update_canonical_token(self._canonical, _TOKEN_START, tag, run_id)
        else:
            _update_canonical_token(self._canonical, _TOKEN_START, tag)
        if self_closing:
            _update_canonical_token(self._canonical, _TOKEN_END, tag)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """保留 tag/attrs，头部与脚本样式及 SVG 内部不改写文本。"""
        self.flush_text()
        raw, run_id = self.marked_tag(tag)
        self.output.append(raw)
        # svg 根节点在进入 hidden 前记录对象骨架，其内部动态图片引用等子节点随后跳过；head/script/style 整体跳过。
        if not self.hidden and tag not in _HIDDEN_SKIP_TAGS:
            self._record_tag(tag, attrs, run_id, self_closing=False)
        if tag in _HIDDEN_CONTAINER_TAGS:
            self.hidden += 1
        if tag in FOREIGN_ROOT_ELEMENTS:
            self.foreign += 1

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """HTML 非 void 自闭合标签在排版输入中展开，void 与 SVG/Math 外来元素保持原样。"""
        self.flush_text()
        raw, run_id = self.marked_tag(tag)
        if not self.hidden and tag not in _HIDDEN_SKIP_TAGS:
            self._record_tag(tag, attrs, run_id, self_closing=True)
        # WeasyPrint 使用 HTML5 解析器，非 void 自闭合标签（如 <title/>）会吞掉后续正文。
        if not self.foreign and tag not in HTML_VOID_ELEMENTS and tag not in FOREIGN_ROOT_ELEMENTS:
            raw = f"{raw[:-2]}></{tag}>"
        self.output.append(raw)

    def handle_endtag(self, tag: str) -> None:
        """结束 tag 的作用范围，保留原始结束标签。"""
        self.flush_text()
        start = self.current_source_offset()
        self.output.append(self.source[start : self.source.index(">", start) + 1])
        if tag in _HIDDEN_CONTAINER_TAGS:
            self.hidden = max(0, self.hidden - 1)
        if tag in FOREIGN_ROOT_ELEMENTS:
            self.foreign = max(0, self.foreign - 1)
        # 仅当退出最外层可见元素（包括 svg 根节点）时补记结束骨架，跳过 head/script/style 与 void 标签。
        if not self.hidden and tag not in _HIDDEN_SKIP_TAGS and tag not in HTML_VOID_ELEMENTS:
            _update_canonical_token(self._canonical, _TOKEN_END, tag)

    def handle_comment(self, data: str) -> None:
        """保留注释 data，不将其计入可见片段。"""
        self.flush_text()
        self.output.append(f"<!--{data}-->")

    def handle_decl(self, decl: str) -> None:
        """保留文档声明 decl。"""
        self.flush_text()
        self.output.append(f"<!{decl}>")

    def handle_pi(self, data: str) -> None:
        """保留 XML 处理声明 data，不执行。"""
        self.flush_text()
        self.output.append(f"<?{data}>")


def prepare_document(source: str, format_name: str = "epub") -> PreparedDocument:
    """按原始正文 source 与 format_name 建立并按有界 LRU 复用不可变源位置映射，正文版本按规范化语义计算。"""
    raw_revision = sha256(source.encode()).hexdigest()
    key = (raw_revision, format_name)
    cached = _PREPARED_CACHE.get(key)
    if cached is not None:
        _PREPARED_CACHE.move_to_end(key)
        return cached
    if format_name == "txt":
        run = normalize_characters(
            list(source), [(index, index + 1) for index in range(len(source))]
        )
        html = f'<html><body><div style="white-space:pre-wrap"><weread-text data-weread-run="t0">{escape(run.text)}</weread-text></div></body></html>'
        prepared = PreparedDocument(
            html,
            MappingProxyType({"t0": run}),
            raw_revision,
            len(source),
            legacy_revision=raw_revision,
        )
    else:
        parser = SourceParser(source)
        parser.feed(source)
        parser.close()
        parser.flush_text()
        prepared = PreparedDocument(
            "".join(parser.output),
            MappingProxyType(parser.runs),
            parser.canonical_revision,
            len(source),
            legacy_revision=raw_revision,
        )
    _PREPARED_CACHE[key] = prepared
    if len(_PREPARED_CACHE) > _PREPARED_CACHE_LIMIT:
        _PREPARED_CACHE.popitem(last=False)
    return prepared
