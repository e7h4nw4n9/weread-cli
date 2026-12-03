"""无 I/O 的进度来源与本机回执判定。"""

import json
from dataclasses import asdict
from math import isfinite
from typing import Literal

from weread_tui.sync.models import CloudProgress, PendingPosition, ReadingProgress


def cloud_fingerprint(cloud: CloudProgress) -> str:
    """序列化 cloud 的身份、坐标和更新时间，不将百分比或请求时间作为阅读指纹。"""
    return json.dumps(
        {key: value for key, value in asdict(cloud).items() if key != "percentage"}, sort_keys=True
    )


def choose_progress(
    local: ReadingProgress | None,
    cloud: CloudProgress | None,
    *,
    now: float,
    receipt: str | None = None,
) -> Literal["local", "cloud"] | None:
    """比较 local/cloud 的实际阅读时间；now 仅用于识别未来时间，不写入记录。"""
    if cloud is None:
        return "local" if local is not None else None
    if local is None:
        return "cloud"
    if receipt == cloud_fingerprint(cloud):
        return "local"
    cloud_time = cloud.updated_at
    if cloud_time is None:
        return "local"
    for stamp in (local.updated_at, cloud_time):
        if not isfinite(stamp) or not 0 < stamp <= now:
            return "local"
    return "cloud" if cloud_time > local.updated_at else "local"


def matches_position(event: PendingPosition, cloud: CloudProgress | None) -> bool:
    """核对 event 与 cloud 的账号、书籍、章节及源坐标。"""
    position = event.position
    return cloud is not None and (
        position.account_id,
        position.book_id,
        position.chapter_uid,
        event.offset,
    ) == (cloud.account_id, cloud.book_id, cloud.chapter_uid, cloud.chapter_offset)


def readback_matches_write(
    event: PendingPosition,
    returned: CloudProgress | None,
    *,
    previous_cloud: CloudProgress | None = None,
) -> bool:
    """核对写后读回 returned 是否已反映本次 event 写入；同页写回额外要求云端更新时间严格推进。"""
    if not matches_position(event, returned):
        return False
    assert returned is not None
    if (
        previous_cloud is not None
        and matches_position(event, previous_cloud)
        and previous_cloud.updated_at is not None
    ):
        return returned.updated_at is not None and returned.updated_at > previous_cloud.updated_at
    return True
