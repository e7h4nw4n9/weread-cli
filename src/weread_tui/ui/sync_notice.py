"""同步结果通知，不改变同步请求与持久队列。"""

from typing import Literal

from textual.message import Message


class SyncNotice(Message):
    """将账号内书籍的同步结果交给应用统一显示。"""

    def __init__(
        self,
        account: str,
        book: str,
        text: str,
        level: Literal["information", "warning", "error"],
        manual: bool,
    ) -> None:
        """account/book 隔离去重，text/level 表示结果，manual 强制反馈。"""
        super().__init__()
        self.account, self.book, self.text = account, book, text
        self.level, self.manual = level, manual
