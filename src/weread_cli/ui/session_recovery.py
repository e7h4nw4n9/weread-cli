"""阅读授权失效事件及仅在内存保留的恢复目标。"""

from dataclasses import dataclass
from typing import TYPE_CHECKING

from textual.message import Message

from weread_cli.reading.reading_resume import ResumePoint
from weread_cli.rendering.letter_spacing import DEFAULT_LETTER_SPACING_SCALE

if TYPE_CHECKING:
    from weread_cli.ui.graphics_screen import GraphicsScreen
    from weread_cli.ui.reader import ReaderScreen


class SessionExpired(Message):
    """reader 指定仍属于当前阅读任务的恢复目标。"""

    def __init__(self, reader: "ReaderScreen") -> None:
        """保留 reader 身份，用于忽略过期回调。"""
        super().__init__()
        self.reader = reader


class ReadingReady(Message):
    """screen 已成功显示重新授权后的书页。"""

    def __init__(self, screen: "GraphicsScreen") -> None:
        """screen 标识实际完成的图形任务。"""
        super().__init__()
        self.screen = screen


@dataclass
class ReadingRecovery:
    """保留原 reader、位置与排版设置，取消扫码后仍可手动恢复。"""

    reader: "ReaderScreen"
    point: ResumePoint | None
    font_scale: float
    line_height: float
    letter_spacing_scale: float = DEFAULT_LETTER_SPACING_SCALE
