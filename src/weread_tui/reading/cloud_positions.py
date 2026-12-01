"""云端坐标到原文锚点的转换。"""

import re

from weread_tui.core.models import ChapterDocument
from weread_tui.core.positions import ContentAnchor, PositionError
from weread_tui.reading.source_positions import prepare_document
from weread_tui.sync.models import CloudProgress


def cloud_anchor(document: ChapterDocument, position: CloudProgress) -> ContentAnchor:
    """将 position 的完整原文 UTF-16 坐标转换为 document 的本地字符锚点。"""
    if (position.account_id, position.book_id, position.chapter_uid) != (
        document.book.account_id,
        document.book.book_id,
        document.chapter.uid,
    ):
        raise PositionError("云端位置不属于当前账号、书籍或章节。")
    raw = document.source.encode("utf-16-le")
    end = position.chapter_offset * 2
    if not 0 <= end <= len(raw):
        raise PositionError("云端偏移超出当前章节，未近似恢复。")
    try:
        offset = len(raw[:end].decode("utf-16-le"))
    except UnicodeDecodeError as error:
        raise PositionError("云端偏移位于 UTF-16 字符中间，无法准确恢复。") from error
    if document.format == "epub" and offset:
        bodies = list(
            re.finditer(r"<body\b[^>]*>.*?</body\s*>", document.source, re.IGNORECASE | re.DOTALL)
        )
        if bodies and not any(body.start() <= offset < body.end() for body in bodies):
            raise PositionError("云端偏移不在章节正文中，未用附近文字冒充恢复。")
    return prepare_document(document.source, document.format).anchor_from_source(offset)
