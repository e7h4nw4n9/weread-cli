"""从官网静态证据独立实现的写回报文，供验证工具与阅读位置同步调用。"""

from dataclasses import dataclass, field
from functools import reduce
from hashlib import sha256

from weread_cli.weread.chapter_protocol import encode_id, signature
from weread_cli.weread.constants import USER_AGENT


def utf16_length(text: str) -> int:
    """返回 text 在网页字符串中的 UTF-16 单元数量。"""
    return len(text.encode("utf-16-le")) // 2


def web_app_id(user_agent: str) -> str:
    """由实际发送的 user_agent 计算网页 appId。"""
    raw = user_agent.encode("utf-16-le")
    units = [int.from_bytes(raw[index : index + 2], "little") for index in range(0, len(raw), 2)]
    digest = reduce(lambda value, unit: (value * 131 + unit) & 0x7FFFFFFF, units, 0)
    lengths = "".join(str(utf16_length(word) % 10) for word in user_agent.split(" ")[:12])
    return f"wb{lengths}h{digest}"


def annotation_range(source: str, first_offset: int, last_offset: int, last_text: str) -> str:
    """source 为原文；两个 offset 为首末对象的原文码点位置，last_text 为末对象的显示文字。"""
    if not 0 <= first_offset <= last_offset < len(source) or not last_text:
        raise ValueError("选区对象不在当前原文中。")
    start = utf16_length(source[:first_offset])
    end = utf16_length(source[:last_offset]) + utf16_length(last_text)
    return f"{start}-{end}"


@dataclass(frozen=True)
class WriteContext:
    """书籍章节标识来自实际阅读页，psvts/pclts/token 仅保留内存且不参与 repr。"""

    book_id: str
    chapter_uid: str
    chapter_idx: int
    book_version: int
    psvts: str = field(repr=False)
    pclts: str | int | None = field(repr=False)
    token: str = field(repr=False)
    user_agent: str = USER_AGENT


def position_fields(
    context: WriteContext, offset: int, progress: int, timestamp: int, summary: str = ""
) -> dict[str, str | int | bool]:
    """为 context 构造字段；offset 为 UTF-16 坐标，progress 为 0–100 百分比，timestamp 为 Unix 秒，summary 为原文摘要。"""
    if (
        not context.psvts
        or context.pclts is None
        or context.pclts == ""
        or type(context.pclts) not in (str, int)
    ):
        raise ValueError("阅读页未提供完整写回上下文，不使用猜测值。")
    if offset < 0 or not 0 <= progress <= 100:
        raise ValueError("进度坐标或百分比无效。")
    return {
        "appId": web_app_id(context.user_agent),
        "b": encode_id(context.book_id),
        "c": encode_id(context.chapter_uid),
        "ci": context.chapter_idx,
        "co": offset,
        "sm": summary,
        "pr": progress,
        "ct": timestamp,
        "ps": context.psvts,
        "pc": context.pclts,
    }


def enter_payload(
    context: WriteContext, offset: int, progress: int, timestamp: int, summary: str = ""
) -> dict[str, str | int | bool]:
    """进入 context 的 offset（UTF-16）位置，progress 为百分比，timestamp 为 Unix 秒，summary 为摘要，不声明新增时长。"""
    fields = position_fields(context, offset, progress, timestamp, summary)
    return {**fields, "s": signature(fields, safe="-_.!~*'()")}


def reading_payload(
    context: WriteContext,
    offset: int,
    progress: int,
    seconds: int,
    timestamp_ms: int,
    nonce: int,
    summary: str = "",
) -> dict[str, str | int | bool]:
    """为 context 的 offset（UTF-16）/progress（百分比）构造实际 seconds 报文；timestamp_ms 为 Unix 毫秒，nonce 为随机整数，summary 为摘要。"""
    if not context.token or seconds < 0:
        raise ValueError("缺少官网 token 或实际阅读时长无效。")
    fields = position_fields(context, offset, progress, timestamp_ms // 1000, summary)
    fields.update(
        rt=seconds,
        ts=timestamp_ms,
        rn=nonce,
        sg=sha256(f"{timestamp_ms}{nonce}{context.token}".encode()).hexdigest(),
    )
    return {**fields, "s": signature(fields, safe="-_.!~*'()")}
