"""阅读控制器按真实帧累计，并按章节保存独立区间。"""

from pathlib import Path
from types import SimpleNamespace
from typing import Any

from weread_cli.account.account import AccountService
from weread_cli.account.credentials import Credentials, CredentialStore
from weread_cli.core.models import Book, Chapter, ChapterDocument
from weread_cli.core.positions import ContentAnchor
from weread_cli.reading.reading_clock import ReadingClock
from weread_cli.storage.progress import ProgressStore
from weread_cli.ui.reader import ReaderScreen
from weread_cli.weread.provider import WereadProvider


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


async def test_reader_rolls_fractional_remainder_rolls_back_presend_failure_and_isolates_offline(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """阅读器按整数秒冻结、小数余量滚存，发送前失败无损滚回，离线降级阅读绝不混入在线上报。"""
    import json
    from time import time

    import httpx
    import pytest

    from weread_cli.reading.source_positions import prepare_document

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(ReaderScreen, "on_mount", lambda self: None)
    book = Book("reader", "1", "书")
    online_ch = Chapter("2", "在线章")
    offline_ch = Chapter("3", "离线章")
    online_doc = ChapterDocument(book, online_ch, "甲😀乙丙", "txt", from_cache=False)
    offline_doc = ChapterDocument(book, offline_ch, "离线正文", "txt", from_cache=True)
    anchor = prepare_document(online_doc.source, "txt").anchor_from_source(2)
    stamp = time() - 30
    cloud: dict[str, int | float] = {
        "chapterUid": 2,
        "chapterOffset": 0,
        "updateTime": stamp - 60,
        "progress": 17,
    }
    fail_presend = True
    writes: list[dict[str, object]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """首次网关断网模拟发送前失败，恢复后放行在线整数秒上报。"""
        if request.url.path == "/api/agent/gateway":
            if fail_presend:
                raise httpx.ConnectError("offline", request=request)
            return httpx.Response(200, json={"bookId": "1", "book": cloud})
        if request.url.path == "/api/skills/apikeyGet":
            return httpx.Response(200, json={"apikey": "key"})
        if request.url.path == "/web/login/renewal":
            return httpx.Response(200, json={"succ": 1})
        if request.method == "GET":
            state = {
                "reader": {
                    "psvts": "state-1",
                    "bookInfo": {"bookId": "1", "version": 3},
                    "currentChapter": {"chapterUid": 2, "chapterIdx": 1},
                    "token": "token-1",
                }
            }
            return httpx.Response(
                200, text=f"<script>window.__INITIAL_STATE__={json.dumps(state)};</script>"
            )
        body = json.loads(request.content)
        writes.append(body)
        cloud.update(chapterOffset=int(body["co"]), updateTime=time())
        return httpx.Response(200, json={"succ": 1})

    transport = httpx.MockTransport(respond)
    provider = WereadProvider(Credentials(vid="reader", skey="test", api_key="key"), transport)
    account = AccountService(CredentialStore(), transport)
    store = ProgressStore(tmp_path / "progress.sqlite3")
    reader = ReaderScreen(provider, account, book, online_ch, [online_ch, offline_ch], store)
    assert reader.sync is not None
    reader.document = online_doc
    reader.sync.record(online_doc, anchor, updated_at=stamp)
    reader.graphic_screen = SimpleNamespace(reading_anchor=anchor, is_attached=False, closing=False)  # type: ignore[assignment]

    from weread_cli.ui.app import WereadApp

    monkeypatch.setattr(WereadApp, "on_mount", lambda self: None)
    app = WereadApp(account, store)
    async with app.run_test():
        await app.push_screen(reader)

        # 1. 累计 60.75s 在线阅读后遇到发送前网络失败 -> 60s 滚回活跃在线桶，0.75s 余量仍在，零 local 死行
        reader.reading_clock.total = 60.75
        await reader.settle_current_time()
        assert writes == []
        records_after_fail = store.time_intervals("reader", "1")
        assert all(item.status != "local" for item in records_after_fail)
        assert sum(item.seconds for item in records_after_fail) == pytest.approx(60.75)

        # 2. 切入离线降级章再读 70.25s -> 全部独立记为 local，不混入在线桶，也不触发在线上报
        reader.document = offline_doc
        reader.reading_clock.total += 70.25
        assert reader.flush_reading_time()
        assert reader.close_time_interval(local_only=False) is None
        assert writes == []

        # 3. 切回在线章再读 3.5s（在线总计 60.75 + 3.5 = 64.25s）并恢复网络 -> 仅提交 64 整数秒，0.25s 留在线桶
        fail_presend = False
        reader.document = online_doc
        reader.reading_clock.total += 3.5
        await reader.settle_current_time()
        assert len(writes) == 1
        assert writes[0]["rt"] == 64
        records = store.time_intervals("reader", "1")
        accepted = [item for item in records if item.status == "accepted"]
        local_rows = [item for item in records if item.status == "local"]
        assert [item.seconds for item in accepted] == [64.0]
        assert len(local_rows) == 1
        assert local_rows[0].seconds == pytest.approx(70.25)
        assert reader.time_ledger.online_seconds == pytest.approx(0.25)

        # 4. 累计不足 1 秒时离书结算仍须经离书队列同步待同步位置（无 rt 字段），且 0.25s 余量不丢
        writes.clear()
        anchor_next = prepare_document(online_doc.source, "txt").anchor_from_source(3)
        reader.sync.record(online_doc, anchor_next, updated_at=stamp + 50)
        await reader.close_reader()
        assert await app.exit_sync_queue.drain(timeout=2.0)
        assert len(writes) == 1 and "rt" not in writes[0]
        assert reader.time_ledger.online_seconds == pytest.approx(0.25)
    await provider.aclose()
