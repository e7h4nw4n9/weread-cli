"""阅读位置与同步事件模型，不依赖存储或界面。"""

import json
from dataclasses import asdict, dataclass, field
from typing import Literal

from weread_tui.core.positions import ContentAnchor

NoticeLevel = Literal["information", "warning", "error"]
TimeSettlementStatus = Literal["accepted", "unknown", "local", "rolled_back", "skipped"]


@dataclass(frozen=True)
class ReadingProgress:
    """account_id/book_id/chapter_uid 标识内容，anchor 定位字符，updated_at 为实际阅读时间，0 表示未知。"""

    account_id: str
    book_id: str
    chapter_uid: str
    anchor: ContentAnchor
    updated_at: float


@dataclass(frozen=True)
class CloudProgress:
    """账号、书籍和章节标识位置；chapter_offset 为待转换的云端坐标，updated_at 为 Unix 秒。"""

    account_id: str
    book_id: str
    chapter_uid: str
    chapter_offset: int
    updated_at: float | None
    percentage: int | None = field(default=None, compare=False)


@dataclass(frozen=True)
class PendingPosition:
    """event_id 区分实际阅读事件；position 保留实际时间，offset 为原文 UTF-16 坐标。"""

    event_id: str
    position: "ReadingProgress"
    offset: int

    def encode(self) -> str:
        """序列化当前位置，不包含原文或网页上下文。"""
        return json.dumps(asdict(self))

    @classmethod
    def decode(cls, value: str) -> "PendingPosition":
        """从数据库 value 恢复阅读事件。"""
        data = json.loads(value)
        position = data["position"]
        position["anchor"] = ContentAnchor(**position["anchor"])
        return cls(data["event_id"], ReadingProgress(**position), data["offset"])


@dataclass(frozen=True)
class PositionFingerprint:
    """用于拒绝阻塞匹配的位置指纹，忽略随机事件标识与阅读时间戳。"""

    account_id: str
    book_id: str
    chapter_uid: str
    offset: int
    anchor: ContentAnchor

    @classmethod
    def from_event(cls, event: PendingPosition) -> "PositionFingerprint":
        """从待同步位置事件提取稳定位置指纹。"""
        position = event.position
        return cls(
            position.account_id,
            position.book_id,
            position.chapter_uid,
            event.offset,
            position.anchor,
        )

    def encode(self) -> str:
        """序列化位置指纹，不包含事件标识、时间戳或正文。"""
        return json.dumps(asdict(self), sort_keys=True)

    @classmethod
    def decode(cls, value: str) -> "PositionFingerprint | None":
        """解析新版位置指纹或旧版 PendingPosition 载荷；损坏记录返回 None。"""
        try:
            data = json.loads(value)
        except ValueError:
            return None
        if not isinstance(data, dict):
            return None
        # 兼容既有本地库中直接写入 PendingPosition.encode() 的旧格式阻塞记录。
        source = data.get("position") if "position" in data else data
        if not isinstance(source, dict):
            return None
        anchor_data = source.get("anchor")
        offset = data.get("offset")
        if (
            not isinstance(anchor_data, dict)
            or not isinstance(offset, int)
            or isinstance(offset, bool)
        ):
            return None
        account_id = source.get("account_id")
        book_id = source.get("book_id")
        chapter_uid = source.get("chapter_uid")
        run_id = anchor_data.get("run_id")
        text_offset = anchor_data.get("text_offset")
        revision = anchor_data.get("revision")
        if (
            not isinstance(account_id, str)
            or not isinstance(book_id, str)
            or not isinstance(chapter_uid, str)
            or not isinstance(run_id, str)
            or not isinstance(revision, str)
            or not isinstance(text_offset, int)
            or isinstance(text_offset, bool)
        ):
            return None
        return cls(
            account_id,
            book_id,
            chapter_uid,
            offset,
            ContentAnchor(run_id, text_offset, revision),
        )


@dataclass(frozen=True)
class SyncOutcome:
    """单次位置同步或在线时长结算的不可变结果。

    status 为界面展示提示文案，notice_level 为通知级别，remote 为本轮采用的较新云端进度，
    authentication_expired 与 key_expired 分别标记网页会话与官方 API Key 是否已失效，
    time_status 为时长结算终态（纯位置同步为 None）。
    """

    status: str
    notice_level: NoticeLevel = "information"
    remote: CloudProgress | None = None
    authentication_expired: bool = False
    key_expired: bool = False
    time_status: TimeSettlementStatus | None = None
