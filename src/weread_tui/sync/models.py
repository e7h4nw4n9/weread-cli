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
