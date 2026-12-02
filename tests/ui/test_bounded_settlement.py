"""真实阅读界面与受控书籍锁验证结算时序，不访问真实云端。"""

import asyncio
import json
from dataclasses import asdict
from pathlib import Path
from time import monotonic, time

import httpx
import pytest
from test_reader_lifecycle import reader_for, reading_app, wait_for_page
from textual.app import App

from weread_tui.account.account import AccountService
from weread_tui.account.credentials import Credentials, CredentialStore
from weread_tui.core.models import Book, Chapter, ChapterDocument
from weread_tui.reading.source_positions import prepare_document
from weread_tui.storage.progress import ProgressStore
from weread_tui.ui.reader import ReaderScreen
from weread_tui.weread.provider import WereadProvider


@pytest.mark.parametrize("exit_reason", ["leave", "quit", "local"])
async def test_transition_cancels_old_sync_before_freezing_generation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    exit_reason: str,
) -> None:
    """exit_reason 覆盖离书、退出及本地收口；旧锁释放后才能收口退出。"""
    async with reading_app(tmp_path, monkeypatch, cloud={}) as (app, pilot, store):
        page = await wait_for_page(app, pilot)
        reader = reader_for(app)
        assert reader.sync is not None
        entered, cancelled = asyncio.Event(), asyncio.Event()
        old_version = reader.load_version

        async def blocked(*, manual: bool = False) -> None:
            """manual 保留同步接口；模拟已经持有真实书籍锁的后台请求。"""
            assert reader.sync is not None
            async with reader.sync.lock:
                entered.set()
                try:
                    await asyncio.Future[None]()
                finally:
                    assert reader.load_version == old_version
                    cancelled.set()

        monkeypatch.setattr(reader.sync, "sync", blocked)
        old = asyncio.create_task(reader.synchronize())
        await asyncio.wait_for(entered.wait(), 1)
        reader.reading_clock.total += 2
        interval_id = reader.time_interval

        # 新结算仍使用真实书籍锁，但不额外发出网络写入。
        async def settled(*, manual: bool = False) -> None:
            """manual 对齐接口；确认旧任务已收口才进入新同步。"""
            assert cancelled.is_set()

        monkeypatch.setattr(reader.sync, "sync", settled)
        reader.document = None if exit_reason == "quit" else reader.document
        if exit_reason == "leave":
            page.action_back()
            await asyncio.wait_for(cancelled.wait(), 1)
            await app.workers.wait_for_complete()
            assert reader not in app.screen_stack
        elif exit_reason == "quit":
            await app.action_quit()
            assert reader.closing
        else:
            await reader.close_reader(local_only=True)
            await reader.close_reader(local_only=True)
            records = store.time_intervals("reader", "1")
            assert (
                next(item for item in records if item.interval_id == interval_id).status == "local"
            )
        assert cancelled.is_set() and old.done()
        await asyncio.gather(old, return_exceptions=True)


async def test_chapter_switch_does_not_block_or_cancel_inflight_sync_and_preserves_time_interval(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """切章不阻塞等待也不取消在途同步，且不重置书籍级活跃在线时长区间。"""
    async with reading_app(tmp_path, monkeypatch, cloud={}) as (app, pilot, _store):
        await wait_for_page(app, pilot)
        reader = reader_for(app)
        assert reader.sync is not None
        entered, release = asyncio.Event(), asyncio.Event()
        cancelled = False

        async def blocked(*, manual: bool = False) -> None:
            """manual 对齐同步接口；模拟持有真实书籍锁的在途后台同步。"""
            nonlocal cancelled
            assert reader.sync is not None
            async with reader.sync.lock:
                entered.set()
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    cancelled = True
                    raise

        monkeypatch.setattr(reader.sync, "sync", blocked)
        inflight = asyncio.create_task(reader.synchronize())
        await asyncio.wait_for(entered.wait(), 1)
        reader.reading_clock.total += 12.5
        reader.flush_reading_time()
        interval_id = reader.time_interval
        try:
            await pilot.press("right_square_bracket")
            next_page = await wait_for_page(app, pilot)
            assert next_page.document.chapter.uid == "3"
            assert not inflight.done() and not cancelled
            assert reader.time_interval == interval_id
            assert reader.time_ledger.online_seconds >= 12.5
        finally:
            release.set()
            await asyncio.wait_for(inflight, 3)
        assert not cancelled


async def test_lock_wait_uses_three_second_total_budget_and_retains_time(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真实书籍锁不释放时，三秒后结束且原时长转为本地保留。"""
    async with reading_app(tmp_path, monkeypatch, cloud={}) as (app, pilot, store):
        await wait_for_page(app, pilot)
        reader = reader_for(app)
        assert reader.sync is not None
        reader.reading_clock.total += 2
        interval_id = reader.time_interval
        await reader.sync.lock.acquire()
        started = monotonic()
        try:
            await reader.close_reader()
        finally:
            reader.sync.lock.release()
        assert 2.8 <= monotonic() - started < 3.8
        assert reader.sync_task is None and not reader.syncing
        assert (
            next(
                item
                for item in store.time_intervals("reader", "1")
                if item.interval_id == interval_id
            ).status
            == "local"
        )
        await reader.close_reader()
        assert reader.closing


@pytest.mark.parametrize(
    "phase,status",
    [("prepare", "local"), ("post", "unknown"), ("readback", "accepted"), ("reject", "local")],
)
async def test_http_phases_share_deadline_without_replaying_time(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
    status: str,
) -> None:
    """phase 阻塞真实 HTTP 阶段；status 验证取消后账本独立于位置读回。"""
    book = Book("reader", "1", "书")
    document = ChapterDocument(book, Chapter("2", "章"), "甲😀乙", "txt")
    cloud = {"chapterUid": 2, "chapterOffset": 0, "updateTime": time() - 90, "progress": 17}
    writes = 0

    async def respond(request: httpx.Request) -> httpx.Response:
        """request 经正式续期、token、时长 POST 和读回流程。"""
        nonlocal writes
        path = request.url.path
        if path == "/api/agent/gateway":
            if writes and phase == "readback":
                await asyncio.Future[None]()
            return httpx.Response(200, json={"bookId": "1", "book": cloud})
        if path == "/api/skills/apikeyGet":
            return httpx.Response(200, json={"apikey": "key"})
        if path == "/web/login/renewal":
            return httpx.Response(200, json={"succ": 1})
        if path == "/web/getConfig":
            if phase == "prepare":
                await asyncio.Future[None]()
            return httpx.Response(200, json={"token": "page-token"})
        if request.method == "GET":
            return httpx.Response(
                200,
                text="window.__INITIAL_STATE__="
                + json.dumps(
                    {
                        "reader": {
                            "psvts": "state",
                            "bookInfo": {"bookId": "1", "version": 3},
                            "currentChapter": {"chapterUid": 2, "chapterIdx": 1},
                        }
                    }
                ),
            )
        assert path == "/web/book/read"
        assert json.loads(request.content)["rt"] == 60
        writes += 1
        if phase == "reject":
            return httpx.Response(200, json={"succ": 0})
        if phase == "post":
            await asyncio.Future[None]()
        cloud.update(chapterOffset=3, updateTime=time())
        return httpx.Response(200, json={"succ": 1})

    transport = httpx.MockTransport(respond)
    provider = WereadProvider(Credentials(vid="reader", skey="test", api_key="key"), transport)
    store = ProgressStore(tmp_path / "progress.sqlite3")
    reader = ReaderScreen(
        provider,
        AccountService(CredentialStore(), transport),
        book,
        document.chapter,
        progress=store,
    )
    monkeypatch.setattr(ReaderScreen, "on_mount", lambda self: None)
    reader.document = document
    anchor = prepare_document(document.source, "txt").anchor_from_source(2)
    assert reader.sync is not None
    reader.sync.record(document, anchor, updated_at=time() - 30)
    reader.time_anchor = json.dumps(asdict(anchor))
    reader.reading_clock.total = 60
    interval_id = reader.time_interval
    from textual.message import Message

    from weread_tui.ui.sync_notice import SyncNotice

    notices: list[SyncNotice] = []

    def capture(message: Message) -> None:
        """记录正式消息边界，结算失败不能在切换期间静默丢弃。"""
        if isinstance(message, SyncNotice):
            notices.append(message)

    app: App[None] = App()
    async with app.run_test(message_hook=capture) as pilot:
        await app.push_screen(reader)
        started = monotonic()
        await reader.close_reader()
        elapsed = monotonic() - started
        if phase == "reject":
            assert elapsed < 2
            await pilot.pause()
            assert any(notice.level != "information" for notice in notices)
        else:
            assert 2.8 <= elapsed < 3.8
        assert reader.sync_task is None and not reader.syncing
        assert (
            next(
                item
                for item in store.time_intervals("reader", "1")
                if item.interval_id == interval_id
            ).status
            == status
        )
        count = writes
        await reader.close_reader()
        await pilot.pause()
        assert writes == count == (0 if phase == "prepare" else 1)
