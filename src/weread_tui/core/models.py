"""阅读领域的书架、章节与原始正文。"""

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Book:
    """账号内条目；kind 区分类型，pinned 为云端置顶，read_updated_at 为实际阅读 Unix 时间（0 未知）。"""

    account_id: str
    book_id: str
    title: str
    author: str = ""
    kind: str = "book"
    pinned: bool = False
    read_updated_at: float = 0


@dataclass(frozen=True)
class Chapter:
    """章节 uid 是稳定身份，level 仅决定目录层级。"""

    uid: str
    title: str
    level: int = 1


@dataclass(frozen=True)
class ChapterDocument:
    """保留 book/chapter 的 source/format；from_cache 标记离线降级回退，verified_online 标记是否经在线核实，均不改变内容身份。"""

    book: Book
    chapter: Chapter
    source: str
    format: str
    from_cache: bool = field(default=False, compare=False)
    verified_online: bool = field(default=True, compare=False)

    @property
    def revision(self) -> str:
        """返回规范化后的正文版本，忽略动态图片地址与非内容属性变化。"""
        from weread_tui.reading.source_positions import prepare_document

        return prepare_document(self.source, self.format).revision
