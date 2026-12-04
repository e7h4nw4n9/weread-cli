"""书籍注释领域模型与无前缀歧义角标编码。"""

from dataclasses import dataclass
from typing import Literal

SINGLE_HINT_LABELS = "123456789abcdefghijklmnopqrstuvwxyz"
DOUBLE_HINT_ALPHABET = "abcdefghijklmnopqrstuvwxyz"


@dataclass(frozen=True)
class Annotation:
    """章内可交互注释项；kind 为 popup（弹窗查看）或 jump（章内锚点跳转）。"""

    annotation_id: str
    kind: Literal["popup", "jump"]
    page: int
    x: float
    top: float
    width: float
    height: float
    text: str = ""
    target_page: int | None = None
    target_top: float | None = None


def assign_hint_labels(count: int) -> list[str]:
    """为 count 个可见注释生成无前缀歧义的角标编码；35 个以内单键直达，超出切换双字母。"""
    if count <= 0:
        return []
    if count <= len(SINGLE_HINT_LABELS):
        return list(SINGLE_HINT_LABELS[:count])
    labels: list[str] = []
    for first in DOUBLE_HINT_ALPHABET:
        for second in DOUBLE_HINT_ALPHABET:
            labels.append(first + second)
            if len(labels) == count:
                return labels
    raise ValueError("当前视口注释数量超出双字母角标容量。")
