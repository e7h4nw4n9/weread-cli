"""阅读控制器按真实帧累计，并按章节保存独立区间。"""

from pathlib import Path
from types import SimpleNamespace
from typing import Any

from weread_tui.account.account import AccountService
from weread_tui.account.credentials import Credentials, CredentialStore
from weread_tui.core.models import Book, Chapter, ChapterDocument
from weread_tui.core.positions import ContentAnchor
from weread_tui.reading.reading_clock import ReadingClock
from weread_tui.storage.progress import ProgressStore
from weread_tui.ui.reader import ReaderScreen
from weread_tui.weread.provider import WereadProvider


def test_reader_cross_chapter_checkpoint_and_debug(tmp_path: Path, monkeypatch: Any) -> None:
    """tmp_path/monkeypatch 隔离缓存；跨章不清零本书累计，关闭区间不改绑位置。"""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    account = AccountService(CredentialStore())
    provider = WereadProvider(Credentials(vid="a", skey="test"))
    book = Book("a", "b", "书")
    first, second = Chapter("1", "一"), Chapter("2", "二")
    store = ProgressStore(tmp_path / "progress.sqlite3")
    reader = ReaderScreen(provider, account, book, first, [first, second], store)
    current = [0.0]
    reader.reading_clock = ReadingClock(lambda: current[0])
    reader.document = ChapterDocument(book, first, "<p>正文</p>", "html")
    reader.graphic_screen = SimpleNamespace(
        reading_anchor=ContentAnchor("r1", 0, reader.document.revision)
    )  # type: ignore[assignment]
    reader.reading_clock.frame(300, False)
    current[0] = 5.25
    closed = reader.close_time_interval()
    reader.reading_clock.pause("加载")
    reader.document = ChapterDocument(book, second, "<p>正文</p>", "html")
    reader.graphic_screen = SimpleNamespace(
        reading_anchor=ContentAnchor("r2", 1, reader.document.revision)
    )  # type: ignore[assignment]
    current[0] = 50
    reader.reading_clock.frame(300, False, activity=True)
    current[0] = 55.5
    reader.flush_reading_time()
    records = store.time_intervals("a", "b")
    assert [(item.chapter_uid, item.seconds) for item in records] == [("1", 5.25), ("2", 5.5)]
    assert records[0].interval_id == closed
    assert '"run_id": "r1"' in records[0].anchor
    assert "有效 10秒" in reader.reading_time_status()
    assert reader.reading_clock.total == 10.75
