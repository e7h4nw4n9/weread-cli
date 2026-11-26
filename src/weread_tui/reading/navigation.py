"""章节切换的明确目标与首帧落点。"""

from dataclasses import dataclass
from typing import Literal

from weread_tui.core.models import Chapter


@dataclass(frozen=True)
class ChapterTarget:
    """chapter 指定目标章节；landing 指定章首或最后一个布局页。"""

    chapter: Chapter
    landing: Literal["start", "end"] = "start"
