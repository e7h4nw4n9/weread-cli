"""章节切换与章内注释跳转的明确目标与返回点。"""

from dataclasses import dataclass
from typing import Literal

from weread_cli.core.models import Chapter
from weread_cli.core.positions import ContentAnchor


@dataclass(frozen=True)
class ChapterTarget:
    """chapter 指定目标章节；landing 指定章首或最后一个布局页。"""

    chapter: Chapter
    landing: Literal["start", "end"] = "start"


@dataclass(frozen=True)
class JumpOrigin:
    """章内注释跳转前记录的原位置；未重排时优先回到原行，重排后按 anchor 精确恢复。"""

    anchor: ContentAnchor | None
    row: int
    generation: int
