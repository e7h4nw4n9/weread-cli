"""ReadingSessionCoordinator 深模块纯单元测试，无 Textual 或渲染依赖。"""

import asyncio
import json
import logging
import sqlite3
from dataclasses import replace
from pathlib import Path
from time import time

import httpx
import pytest

from weread_cli.account.account import AccountService
from weread_cli.account.credentials import Credentials, CredentialStore
from weread_cli.core import diagnostics
from weread_cli.core.models import Book, Chapter, ChapterDocument
from weread_cli.core.positions import ContentAnchor
from weread_cli.reading.session_coordinator import (
    ReadingSessionCoordinator,
    SessionCallbacks,
    SyncNoticeEvent,
    SyncTaskEvent,
)
from weread_cli.reading.source_positions import prepare_document
from weread_cli.storage.progress import ProgressStore
from weread_cli.sync.exit_queue import BookExitSyncQueue
from weread_cli.sync.models import SyncOutcome
from weread_cli.sync.position_sync import PositionSync
from weread_cli.weread.provider import WereadProvider


class _StubSyncServer:
    """轻量受控 HTTP 传输桩，覆盖进度读回、阅读页上下文与位置/时长写回。"""

    def __init__(self, *, chapter_uid: int = 2, offset: int = 0) -> None:
        """初始化云端基准进度与故障注入开关。"""
        self.cloud: dict[str, int | float] = {
            "chapterUid": chapter_uid,
            "chapterOffset": offset,
            "updateTime": time() - 120,
            "progress": 17,
        }
        self.writes: list[dict[str, object]] = []
        self.fail_presend = False
        self.refuse_write = False
        self.auth_expired: str | None = None
        self.read_gate: tuple[asyncio.Event, asyncio.Event] | None = None
        self.progress_gate: tuple[asyncio.Event, asyncio.Event] | None = None
        self.lag_readback = False
        self.empty_write_receipt = False

    async def respond(self, request: httpx.Request) -> httpx.Response:
        """响应 PositionSync 所需的全部微信读书 HTTP 端点。"""
        path = request.url.path
        if path == "/api/agent/gateway":
            if self.fail_presend:
                raise httpx.ConnectError("offline", request=request)
            if self.auth_expired == "key":
                return httpx.Response(401, json={"errCode": -2012})
            if self.progress_gate is not None:
                self.progress_gate[0].set()
                await self.progress_gate[1].wait()
            return httpx.Response(200, json={"bookId": "1", "book": dict(self.cloud)})
        if path == "/api/skills/apikeyGet":
            return httpx.Response(200, json={"apikey": "key"})
        if path == "/web/login/renewal":
            if self.auth_expired == "web":
                return httpx.Response(200, json={"errCode": -2012})
            return httpx.Response(200, json={"succ": 1})
        if path == "/web/getConfig":
            return httpx.Response(200, json={"token": "timing-token"})
        if request.method == "GET" and path.startswith("/web/reader/"):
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
        if path == "/web/book/read":
            body = json.loads(request.content)
            self.writes.append(body)
            if self.read_gate is not None:
                self.read_gate[0].set()
                await self.read_gate[1].wait()
            if self.auth_expired == "web":
                return httpx.Response(200, json={"errCode": -2012})
            if self.refuse_write:
                self.refuse_write = False
                return httpx.Response(200, json={"errCode": -1000})
            if self.empty_write_receipt:
                return httpx.Response(200, json={})
            if not self.lag_readback:
                self.cloud.update(
                    chapterUid=int(body.get("ci", 1)) + 1,
                    chapterOffset=int(body["co"]),
                    updateTime=time(),
                )
            return httpx.Response(200, json={"succ": 1})
        return httpx.Response(200, json={})


def _make_coordinator(
    tmp_path: Path,
    server: _StubSyncServer,
    *,
    now: list[float],
    book_id: str = "1",
    owns_provider: bool = False,
    callbacks: SessionCallbacks | None = None,
    sync_timeout: float = 2.0,
) -> tuple[ReadingSessionCoordinator, ProgressStore, list[asyncio.Task[object]]]:
    """构造接入真实 ProgressStore 与 PositionSync（零延迟读回）的协调器测试夹具。"""
    store = ProgressStore(tmp_path / "progress.sqlite3")
    transport = httpx.MockTransport(server.respond)
    credentials = Credentials(vid="reader", skey="session", api_key="key")
    provider = WereadProvider(credentials, transport, cache_root=tmp_path)
    account = AccountService(CredentialStore(), transport)
    book = Book("reader", book_id, "测试书")
    sync = PositionSync(
        provider,
        store,
        book,
        readback_recheck_delays=(0.0, 0.0),
        sync_timeout=sync_timeout,
    )
    spawned: list[asyncio.Task[object]] = []

    def schedule(coro: object, _group: str) -> asyncio.Task[object]:
        """收集协调器调度出的后台协程任务便于测试精确等待。"""
        task: asyncio.Task[object] = asyncio.create_task(coro)  # type: ignore[arg-type]
        spawned.append(task)
        return task

    effective_callbacks = (
        SessionCallbacks(
            on_sync_task=callbacks.on_sync_task,
            on_sync_notice=callbacks.on_sync_notice,
            on_storage_error=callbacks.on_storage_error,
            on_cloud_takeover=callbacks.on_cloud_takeover,
            on_status_changed=callbacks.on_status_changed,
            get_current_anchor=callbacks.get_current_anchor,
            is_attached=callbacks.is_attached,
            schedule_task=callbacks.schedule_task or schedule,
        )
        if callbacks is not None
        else SessionCallbacks(schedule_task=schedule)
    )
    coordinator = ReadingSessionCoordinator(
        provider,
        account,
        book,
        store,
        sync=sync,
        clock=lambda: now[0],
        owns_provider=owns_provider,
        callbacks=effective_callbacks,
    )
    return coordinator, store, spawned


def test_cross_chapter_time_accounting_periodic_flush_and_offline_isolation(
    tmp_path: Path,
) -> None:
    """跨章连续累计有效阅读时长，每 5 秒自动落盘，在线整数秒冻结滚存余量且离线桶独立记本地。"""
    now = [0.0]
    anchor_holder: list[ContentAnchor | None] = []
    status_refreshes = 0

    def on_status() -> None:
        """记录调试栏刷新回调次数。"""
        nonlocal status_refreshes
        status_refreshes += 1

    store = ProgressStore(tmp_path / "progress.sqlite3")
    book = Book("reader", "1", "测试书")
    ch1 = Chapter("1", "第一章")
    ch2 = Chapter("2", "第二章")
    ch3 = Chapter("3", "离线章")
    doc1 = ChapterDocument(book, ch1, "<p>第一章正文</p>", "html", from_cache=False)
    doc2 = ChapterDocument(book, ch2, "<p>第二章正文</p>", "html", from_cache=False)
    doc3 = ChapterDocument(book, ch3, "<p>离线正文</p>", "html", from_cache=True)
    provider = WereadProvider(Credentials(vid="reader", skey="s", api_key="k"), cache_root=tmp_path)
    account = AccountService(CredentialStore())

    coordinator = ReadingSessionCoordinator(
        provider,
        account,
        book,
        store,
        clock=lambda: now[0],
        callbacks=SessionCallbacks(
            on_status_changed=on_status,
            get_current_anchor=lambda: anchor_holder[-1] if anchor_holder else None,
        ),
    )

    coordinator.set_document(doc1)
    anchor_holder.append(ContentAnchor("r1", 0, doc1.revision))
    coordinator.reading_clock.frame(300, False)

    # 不足 5 秒时 tick 推进累计但不写盘。
    now[0] = 3.25
    coordinator.tick()
    assert store.time_intervals("reader", "1") == []
    assert status_refreshes >= 1

    # 满 5 秒时 tick 自动持久化检查点（保持在线 current 状态）。
    now[0] = 5.25
    coordinator.tick()
    saved_first = store.time_intervals("reader", "1")
    assert len(saved_first) == 1
    assert saved_first[0].status == "current"
    assert saved_first[0].seconds == 5.25
    assert '"run_id": "r1"' in saved_first[0].anchor

    # 切章不清空也不切分在线桶，跨章继续累计并在在线冻结时仅取整数秒、滚存 0.75s 余量。
    online_id = coordinator.time_interval
    coordinator.begin_chapter_change()
    coordinator.set_document(doc2)
    anchor_holder.append(ContentAnchor("r2", 1, doc2.revision))
    now[0] = 20.0
    coordinator.reading_clock.frame(300, False, activity=True)
    now[0] = 23.5
    frozen_id = coordinator.close_time_interval(local_only=False)
    assert frozen_id == online_id
    assert coordinator.time_interval != online_id
    assert coordinator.time_ledger.online_seconds == 0.75
    records = {item.interval_id: item for item in store.time_intervals("reader", "1")}
    assert records[online_id].seconds == 8.0
    assert records[online_id].status == "current"
    assert records[online_id].chapter_uid == "2"

    # 切入离线降级章（from_cache=True）仅记入离线 local 桶，不污染在线余量。
    coordinator.set_document(doc3)
    now[0] = 28.0
    assert coordinator.flush_reading_time()
    assert coordinator.time_ledger.online_seconds == 0.75
    assert coordinator.time_ledger.offline_seconds == 4.5
    assert "有效 13秒" in coordinator.reading_time_status()
    assert "本地保留 4秒" in coordinator.reading_time_status()


async def test_sixty_second_auto_sync_rolls_back_with_backoff_and_isolates_offline(
    tmp_path: Path,
) -> None:
    """满 60 秒自动上报：发送前失败无损滚回并退避 60 秒；恢复后合并整数秒且离线桶永不混入在线上报。"""
    now = [0.0]
    server = _StubSyncServer()
    server.fail_presend = True
    notices: list[SyncNoticeEvent] = []
    coordinator, store, spawned = _make_coordinator(
        tmp_path,
        server,
        now=now,
        callbacks=SessionCallbacks(on_sync_notice=notices.append),
    )
    online_doc = ChapterDocument(
        coordinator.book, Chapter("2", "在线章"), "甲😀乙丙丁", "txt", from_cache=False
    )
    offline_doc = ChapterDocument(
        coordinator.book, Chapter("3", "离线章"), "离线正文", "txt", from_cache=True
    )
    anchor = prepare_document(online_doc.source, "txt").anchor_from_source(2)
    assert coordinator.sync is not None
    coordinator.set_document(online_doc)
    coordinator.sync.record(online_doc, anchor, updated_at=time() - 30)
    coordinator.reading_clock.frame(300, False)

    # 满 60.75 秒触发首次自动上报；发送前断网应无损滚回 60 秒并保留 0.75s 余量，且设置 60s 退避。
    now[0] = 60.75
    coordinator.tick()
    assert len(spawned) == 1
    await spawned[-1]
    assert server.writes == []
    assert coordinator.time_ledger.online_seconds == 60.75
    assert coordinator.auto_time_sync_retry_at == 120.75
    assert any("滚回" in item.text for item in notices)

    # 退避期内（120.0 < 120.75）再累计 59.25s（共 120.0s）不会触发自动重试。
    server.fail_presend = False
    now[0] = 120.0
    coordinator.tick()
    assert len(spawned) == 1

    # 越过退避期（121.25s -> 累计 121.25s），自动上报整数 121s，余量 0.25s 留在在线桶，并清空退避。
    now[0] = 121.25
    coordinator.tick()
    assert len(spawned) == 2
    await spawned[-1]
    assert len(server.writes) == 1
    assert server.writes[0]["rt"] == 121
    assert coordinator.time_ledger.online_seconds == 0.25
    assert coordinator.auto_time_sync_retry_at == 0.0

    # 切入离线章累计 65.5s 不得触发自动上报，全部留在离线桶。
    coordinator.set_document(offline_doc)
    now[0] = 186.75
    coordinator.tick()
    assert len(spawned) == 2
    assert coordinator.time_ledger.online_seconds == 0.25
    assert coordinator.time_ledger.offline_seconds == 65.5
    assert any(
        item.status == "local" and item.seconds == 65.5
        for item in store.time_intervals("reader", "1")
    )
    await coordinator.provider.aclose()


async def test_manual_retry_sync_uploads_merged_state_prompts_when_idle_and_bypasses_backoff(
    tmp_path: Path,
) -> None:
    """手动 s 合并上传进度与整数秒，空闲/离线分别给出明确提示，并在退避期内允许立即手动重试。"""
    now = [0.0]
    server = _StubSyncServer()
    task_events: list[SyncTaskEvent] = []
    notices: list[SyncNoticeEvent] = []
    coordinator, _store, spawned = _make_coordinator(
        tmp_path,
        server,
        now=now,
        callbacks=SessionCallbacks(
            on_sync_task=task_events.append,
            on_sync_notice=notices.append,
        ),
    )
    online_doc = ChapterDocument(
        coordinator.book, Chapter("2", "在线章"), "甲😀乙丙丁戊己", "txt", from_cache=False
    )
    offline_doc = ChapterDocument(
        coordinator.book, Chapter("3", "离线章"), "离线正文", "txt", from_cache=True
    )
    anchor = prepare_document(online_doc.source, "txt").anchor_from_source(2)
    assert coordinator.sync is not None
    coordinator.set_document(online_doc)
    coordinator.sync.record(online_doc, anchor, updated_at=time() - 30)
    coordinator.reading_clock.frame(300, False)

    # 累计 12.6 秒，按 s 合并上传位置 + rt=12，余量 0.6s 留存。
    now[0] = 12.6
    coordinator.retry_sync()
    assert len(spawned) == 1
    await spawned[-1]
    assert len(server.writes) == 1
    assert server.writes[0]["rt"] == 12
    assert coordinator.time_ledger.online_seconds == pytest.approx(0.6)
    assert any(event.finished and "同步成功" in event.text for event in task_events)
    assert any(notice.level == "information" for notice in notices)

    # 空闲状态下（无待同步位置且不足 1s）按 s 不发请求并提示不足 1 秒。
    task_events.clear()
    coordinator.retry_sync()
    assert len(spawned) == 1
    assert len(task_events) == 1
    assert task_events[0].finished and "不足 1 秒" in task_events[0].text

    # 无翻页但累计 3.0s（含 0.6s 余量共 3.6s），按 s 仍上传 rt=3。
    now[0] = 15.6
    coordinator.retry_sync()
    assert len(spawned) == 2
    await spawned[-1]
    assert len(server.writes) == 2
    assert server.writes[1]["rt"] == 3

    # 发送前失败触发退避期，按 s 可绕过退避立即重试。
    server.fail_presend = True
    now[0] = 75.6
    coordinator.tick()
    assert len(spawned) == 3
    await spawned[-1]
    assert coordinator.auto_time_sync_retry_at > now[0]
    server.fail_presend = False
    coordinator.retry_sync()
    assert len(spawned) == 4
    await spawned[-1]
    assert len(server.writes) == 3
    assert server.writes[2]["rt"] == 60
    assert coordinator.auto_time_sync_retry_at == 0.0

    # 离线阅读累计 >=1s 且无待同步位置时，按 s 提示离线时长仅本地保留且零请求。
    task_events.clear()
    coordinator.set_document(offline_doc)
    now[0] = 80.6
    coordinator.retry_sync()
    assert len(spawned) == 4
    assert len(task_events) == 1
    assert task_events[0].finished and "离线阅读时长仅本地保留" in task_events[0].text
    await coordinator.provider.aclose()


@pytest.mark.parametrize("scenario", ["new_progress", "new_time", "nothing_new"])
async def test_manual_retry_sync_during_inflight_follows_up_once_when_needed(
    tmp_path: Path,
    scenario: str,
) -> None:
    """在途自动同步期间按 s 立即提示正在同步，并在结束时仅当存在新进度或 >=1s 在线时长时跟进一次。"""
    now = [0.0]
    server = _StubSyncServer()
    entered, release = asyncio.Event(), asyncio.Event()
    server.read_gate = (entered, release)
    task_events: list[SyncTaskEvent] = []
    coordinator, _store, spawned = _make_coordinator(
        tmp_path,
        server,
        now=now,
        callbacks=SessionCallbacks(on_sync_task=task_events.append),
    )
    doc = ChapterDocument(
        coordinator.book, Chapter("2", "在线章"), "甲乙丙丁戊己庚辛", "txt", from_cache=False
    )
    prepared = prepare_document(doc.source, "txt")
    assert coordinator.sync is not None
    coordinator.set_document(doc)
    coordinator.sync.record(doc, prepared.anchor_from_source(1), updated_at=time() - 30)
    coordinator.reading_clock.frame(300, False)

    # 启动 60 秒自动同步并卡在 /web/book/read。
    now[0] = 60.2
    coordinator.tick()
    assert len(spawned) == 1
    await asyncio.wait_for(entered.wait(), 1.0)

    # 在途期间按 s（连续按两次合并为一次跟进）。
    if scenario == "new_progress":
        coordinator.sync.record(doc, prepared.anchor_from_source(4), updated_at=time() - 10)
    elif scenario == "new_time":
        now[0] = 63.5
    coordinator.retry_sync()
    coordinator.retry_sync()
    assert any(not event.finished and "正在同步" in event.text for event in task_events)

    # 放行在途写入，检查跟进次数与报文内容。
    server.read_gate = None
    release.set()
    await spawned[-1]
    if scenario == "nothing_new":
        assert len(server.writes) == 1
    elif scenario == "new_progress":
        assert len(server.writes) == 2
        assert "rt" not in server.writes[1]
    else:
        assert len(server.writes) == 2
        assert server.writes[1]["rt"] == 3
    assert any(event.finished for event in task_events)
    await coordinator.provider.aclose()


async def test_unknown_receipt_rotates_interval_and_lagged_readback_avoids_cloud_takeover(
    tmp_path: Path,
) -> None:
    """无回执写入将旧区间标为 unknown 并轮换新区间；同页滞后读回不触发云端接管也不降级在线时长。"""
    now = [0.0]
    server = _StubSyncServer()
    server.empty_write_receipt = True
    takeovers = 0
    notices: list[SyncNoticeEvent] = []

    def on_takeover() -> None:
        """记录云端接管回调次数。"""
        nonlocal takeovers
        takeovers += 1

    coordinator, store, spawned = _make_coordinator(
        tmp_path,
        server,
        now=now,
        callbacks=SessionCallbacks(
            on_sync_notice=notices.append,
            on_cloud_takeover=on_takeover,
        ),
    )
    doc = ChapterDocument(
        coordinator.book, Chapter("2", "在线章"), "甲乙丙丁戊己", "txt", from_cache=False
    )
    anchor = prepare_document(doc.source, "txt").anchor_from_source(2)
    assert coordinator.sync is not None
    coordinator.set_document(doc)
    coordinator.sync.record(doc, anchor, updated_at=time() - 30)
    coordinator.reading_clock.frame(300, False)

    # 空回执 -> 旧区间 unknown 且轮换新区间，后续秒数计入新区间。
    first_id = coordinator.time_interval
    now[0] = 60.0
    coordinator.tick()
    await spawned[-1]
    assert coordinator.time_interval != first_id
    records = {item.interval_id: item for item in store.time_intervals("reader", "1")}
    assert records[first_id].status == "unknown"
    assert "待确认 60秒" in coordinator.reading_time_status()
    assert any("待确认" in notice.text for notice in notices)

    # 同页滞后读回（/book/getprogress 未更新到最新 co）连续两轮 60s 均不触发云端接管且不降级为 local。
    server.empty_write_receipt = False
    server.lag_readback = True
    now[0] = 120.0
    coordinator.tick()
    await spawned[-1]
    now[0] = 180.0
    coordinator.tick()
    await spawned[-1]
    assert takeovers == 0
    assert not any(item.status == "local" for item in store.time_intervals("reader", "1"))
    await coordinator.provider.aclose()


async def test_local_close_cancels_inflight_sync_before_freezing_and_is_idempotent(
    tmp_path: Path,
) -> None:
    """登出或会话失效的 local_only 收口先取消在途同步并释放书籍锁，再冻结本地时长，重复调用幂等。"""
    now = [0.0]
    server = _StubSyncServer()
    coordinator, store, _spawned = _make_coordinator(tmp_path, server, now=now, owns_provider=True)
    doc = ChapterDocument(coordinator.book, Chapter("2", "章"), "甲乙丙", "txt", from_cache=False)
    coordinator.set_document(doc)
    coordinator.reading_clock.frame(300, False)
    assert coordinator.sync is not None

    entered, cancelled = asyncio.Event(), asyncio.Event()
    original_sync = coordinator.sync.sync

    async def blocked(*, manual: bool = False) -> SyncOutcome:
        """模拟持有真实书籍锁的在途同步。"""
        assert coordinator.sync is not None
        async with coordinator.sync.lock:
            entered.set()
            try:
                await asyncio.Future[None]()
            finally:
                assert not coordinator.closing
                cancelled.set()
        return await original_sync(manual=manual)

    coordinator.sync.sync = blocked  # type: ignore[method-assign]
    old = asyncio.create_task(coordinator.synchronize())
    await asyncio.wait_for(entered.wait(), 1.0)
    now[0] = 2.5
    interval_id = coordinator.time_interval

    await coordinator.close(local_only=True)
    await coordinator.close(local_only=True)
    assert cancelled.is_set() and old.done()
    assert coordinator.closing and coordinator.sync_aborted
    # local_only 不移交离书队列，自有连接池仍由宿主回收。
    owned = coordinator.take_owned_provider()
    assert owned is coordinator.provider
    assert coordinator.take_owned_provider() is None
    records = {item.interval_id: item for item in store.time_intervals("reader", "1")}
    assert records[interval_id].status == "local"
    assert records[interval_id].seconds == 2.5
    await asyncio.gather(old, return_exceptions=True)
    await owned.aclose()


async def test_exit_queue_handoff_preserves_inflight_serializes_exit_and_transfers_provider(
    tmp_path: Path,
) -> None:
    """正常离书零阻塞移交同书串行队列：不取消在途 60s 同步，排队后补传剩余整数秒，并由清理回调释放自有连接池。"""
    now = [0.0]
    server = _StubSyncServer()
    entered, release = asyncio.Event(), asyncio.Event()
    server.read_gate = (entered, release)
    notices: list[SyncNoticeEvent] = []
    coordinator, store, spawned = _make_coordinator(
        tmp_path,
        server,
        now=now,
        owns_provider=True,
        callbacks=SessionCallbacks(on_sync_notice=notices.append),
    )
    doc = ChapterDocument(
        coordinator.book, Chapter("2", "在线章"), "甲乙丙丁戊己", "txt", from_cache=False
    )
    anchor = prepare_document(doc.source, "txt").anchor_from_source(2)
    assert coordinator.sync is not None
    coordinator.set_document(doc)
    coordinator.sync.record(doc, anchor, updated_at=time() - 30)
    coordinator.reading_clock.frame(300, False)

    # 启动在途 60s 自动同步并阻塞在写入阶段。
    now[0] = 60.0
    coordinator.tick()
    await asyncio.wait_for(entered.wait(), 1.0)

    # 离书前又读了 5.7 秒，然后零阻塞移交应用级同书串行队列。
    closed_provider = False
    original_aclose = coordinator.provider.aclose

    async def tracked_aclose() -> None:
        """记录自有连接池是否经离书清理回调释放。"""
        nonlocal closed_provider
        closed_provider = True
        await original_aclose()

    coordinator.provider.aclose = tracked_aclose  # type: ignore[method-assign]
    now[0] = 65.7
    queue = BookExitSyncQueue(quit_timeout=2.0)
    await coordinator.close(local_only=False, exit_queue=queue)
    assert coordinator.closing
    # 自有连接池已移交队列清理回调，宿主不可提前关闭。
    assert not coordinator.owns_provider
    assert coordinator.take_owned_provider() is None
    assert not closed_provider
    assert queue.is_active("reader", "1")
    assert not spawned[-1].done()
    assert len(server.writes) == 1

    # 放行在途同步后，离书任务按序补传 5s，0.7s 小数余量留作 local，自有连接池最终关闭。
    server.read_gate = None
    release.set()
    assert await queue.drain(timeout=2.0)
    await spawned[-1]
    assert [write["rt"] for write in server.writes] == [60, 5]
    records = store.time_intervals("reader", "1")
    assert any(item.status == "local" and item.seconds == pytest.approx(0.7) for item in records)
    assert closed_provider


async def test_exit_queue_drain_budget_and_auth_expiry_notice(
    tmp_path: Path,
) -> None:
    """退出总预算耗尽时取消停滞离书任务并将未发送区间退回 local；离书遇到鉴权失效时更新账号并投递失效通知。"""
    now_a = [0.0]
    server_a = _StubSyncServer()
    entered, release = asyncio.Event(), asyncio.Event()
    server_a.progress_gate = (entered, release)
    coord_a, store_a, _ = _make_coordinator(tmp_path, server_a, now=now_a, book_id="1")
    doc_a = ChapterDocument(coord_a.book, Chapter("2", "章"), "甲乙丙", "txt", from_cache=False)
    anchor_a = prepare_document(doc_a.source, "txt").anchor_from_source(1)
    assert coord_a.sync is not None
    coord_a.set_document(doc_a)
    coord_a.sync.record(doc_a, anchor_a, updated_at=time() - 30)
    coord_a.reading_clock.frame(300, False)
    now_a[0] = 10.0
    interval_a = coord_a.time_interval

    queue = BookExitSyncQueue(quit_timeout=0.05)
    await coord_a.close(local_only=False, exit_queue=queue)
    await asyncio.wait_for(entered.wait(), 1.0)
    assert not await queue.drain(timeout=0.05)
    records_a = {item.interval_id: item for item in store_a.time_intervals("reader", "1")}
    assert records_a[interval_a].status == "local"

    # 离书同步遇到 API Key 失效 -> 更新 account.key_status 并发出 auth_expired=True 通知。
    now_b = [0.0]
    server_b = _StubSyncServer()
    server_b.auth_expired = "key"
    notices_b: list[SyncNoticeEvent] = []
    coord_b, _store_b, _ = _make_coordinator(
        tmp_path,
        server_b,
        now=now_b,
        book_id="2",
        callbacks=SessionCallbacks(on_sync_notice=notices_b.append),
    )
    doc_b = ChapterDocument(coord_b.book, Chapter("2", "章"), "甲乙丙", "txt", from_cache=False)
    anchor_b = prepare_document(doc_b.source, "txt").anchor_from_source(1)
    assert coord_b.sync is not None
    coord_b.set_document(doc_b)
    coord_b.sync.record(doc_b, anchor_b, updated_at=time() - 30)
    coord_b.reading_clock.frame(300, False)
    now_b[0] = 4.0

    await coord_b.close(local_only=False, exit_queue=queue)
    assert await queue.drain(timeout=2.0)
    assert coord_b.account.key_status == "已失效"
    assert any(notice.auth_expired for notice in notices_b)

    await coord_a.provider.aclose()
    await coord_b.provider.aclose()


@pytest.mark.parametrize("local_only", [False, True])
async def test_external_sqlite_write_lock_degrades_losslessly_and_recovers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    local_only: bool,
) -> None:
    """外部 SQLite 写锁与日志异常均不阻塞或崩溃：保留原区间身份与锚点，状态栏报暂不可读，解锁后恢复落盘。"""
    assert diagnostics.configure()
    handler = diagnostics.logger.handlers[0]
    assert isinstance(handler, logging.handlers.RotatingFileHandler)

    def broken_log(*_args: object, **_kwargs: object) -> None:
        """模拟诊断日志句柄故障，验证不把存储失败升级为未捕获异常。"""
        raise OSError("private-log-marker")

    monkeypatch.setattr(handler, "emit", broken_log)

    now = [0.0]
    server = _StubSyncServer()
    storage_errors: list[str] = []
    anchor_holder: list[ContentAnchor | None] = []
    coordinator, store, _ = _make_coordinator(
        tmp_path,
        server,
        now=now,
        callbacks=SessionCallbacks(
            on_storage_error=storage_errors.append,
            get_current_anchor=lambda: anchor_holder[-1] if anchor_holder else None,
            is_attached=lambda: True,
        ),
    )
    doc = ChapterDocument(coordinator.book, Chapter("2", "旧章"), "甲乙", "txt", from_cache=False)
    anchor_old = ContentAnchor("r-old", 0, doc.revision)
    anchor_holder.append(anchor_old)
    coordinator.set_document(doc)
    coordinator.reading_clock.frame(300, False)
    now[0] = 2.5
    interval_id = coordinator.time_interval
    queue = BookExitSyncQueue(quit_timeout=0.05)

    writer = sqlite3.connect(store.path)
    writer.execute("BEGIN IMMEDIATE")
    try:
        if local_only:
            await asyncio.wait_for(coordinator.settle_local_only(), 1.0)
        else:
            await asyncio.wait_for(coordinator.close(local_only=False, exit_queue=queue), 1.0)
        assert coordinator.sync_task is None and not coordinator.syncing
        assert not store.time_intervals("reader", "1")
        assert storage_errors
        # 切章后继续累计并落盘新检查点，不能改绑旧区间的身份、位置或秒数。
        doc_new = replace(doc, chapter=Chapter("3", "新章"))
        anchor_new = ContentAnchor("r-new", 1, doc_new.revision)
        anchor_holder.append(anchor_new)
        coordinator.set_document(doc_new)
        coordinator.reading_clock.frame(300, False, activity=True)
        now[0] = 3.5
    finally:
        writer.rollback()
        writer.close()

    assert coordinator.flush_reading_time()
    old, new = store.time_intervals("reader", "1")
    assert (old.interval_id, old.chapter_uid, old.seconds, old.status) == (
        interval_id,
        "2",
        2.5 if local_only else 2.0,
        "local",
    )
    assert '"run_id": "r-old"' in old.anchor
    assert (new.chapter_uid, new.seconds) == (
        "3",
        1.0 if local_only else 1.5,
    )
    assert '"run_id": "r-new"' in new.anchor

    # 重新打开会话验证独占锁下的刷新与同步降级及解锁恢复。
    reopened, _store2, _ = _make_coordinator(
        tmp_path,
        server,
        now=now,
        callbacks=SessionCallbacks(
            on_storage_error=storage_errors.append, is_attached=lambda: True
        ),
    )
    writer = sqlite3.connect(store.path)
    writer.execute("BEGIN EXCLUSIVE")
    try:
        assert not reopened.refresh_reading_time_summary()
        assert "本地记录暂不可读" in reopened.reading_time_status()
        await reopened.synchronize()
        assert reopened.sync_task is None and not reopened.syncing
    finally:
        writer.rollback()
        writer.close()

    assert reopened.flush_reading_time()
    assert "本地记录暂不可读" not in reopened.reading_time_status()
    await coordinator.provider.aclose()
    await reopened.provider.aclose()


async def test_external_sqlite_lock_during_exit_cleanup_keeps_current_without_crashing(
    tmp_path: Path,
) -> None:
    """离书清理回调遭遇外部写锁时不崩溃、不虚报为 local/accepted，区间保持 current。"""
    now = [0.0]
    server = _StubSyncServer()
    coordinator, store, _ = _make_coordinator(tmp_path, server, now=now)
    doc = ChapterDocument(coordinator.book, Chapter("2", "章"), "甲乙", "txt", from_cache=False)
    coordinator.set_document(doc)
    coordinator.reading_clock.frame(300, False)
    now[0] = 2.0
    interval_id = coordinator.time_interval
    assert coordinator.sync is not None

    writer = sqlite3.connect(store.path)

    async def lock_then_cancel(*_args: object, **_kwargs: object) -> SyncOutcome:
        """在离书任务执行中抢占写锁后抛出取消，测试 cleanup_exit_sync 的锁降级。"""
        writer.execute("BEGIN IMMEDIATE")
        raise asyncio.CancelledError

    coordinator.sync.settle_time = lock_then_cancel  # type: ignore[method-assign]
    queue = BookExitSyncQueue(quit_timeout=0.05)
    try:
        await coordinator.close(local_only=False, exit_queue=queue)
        await queue.drain(timeout=0.2)
    finally:
        writer.rollback()
        writer.close()

    records = {item.interval_id: item for item in store.time_intervals("reader", "1")}
    assert records[interval_id].status == "current"
    await coordinator.provider.aclose()


async def test_cloud_takeover_generation_guard_and_survival_across_syncs(
    tmp_path: Path,
) -> None:
    """云端接管回调受阅读代次保护：目录遮挡未消费时跨同步保留，切章或手动翻页后自动失效。"""
    now = [0.0]
    server = _StubSyncServer(chapter_uid=3, offset=0)
    server.cloud["updateTime"] = time() - 5
    takeovers = 0

    def on_takeover() -> None:
        """记录云端接管通知次数。"""
        nonlocal takeovers
        takeovers += 1

    coordinator, _store, _ = _make_coordinator(
        tmp_path,
        server,
        now=now,
        callbacks=SessionCallbacks(on_cloud_takeover=on_takeover),
    )
    doc = ChapterDocument(coordinator.book, Chapter("2", "旧章"), "甲乙丙", "txt", from_cache=False)
    doc3 = ChapterDocument(
        coordinator.book, Chapter("3", "云端新章"), "云端新正文", "txt", from_cache=False
    )
    anchor = prepare_document(doc.source, "txt").anchor_from_source(1)
    assert coordinator.sync is not None
    coordinator.sync.attach(doc3)
    coordinator.set_document(doc)
    coordinator.sync.record(doc, anchor, updated_at=time() - 60)

    # 同步发现较新云端位置 -> 缓存 pending_cloud_resume 并触发一次回调。
    await coordinator.synchronize()
    assert takeovers == 1
    assert coordinator.pending_cloud_resume is not None

    # 模拟目录遮挡未消费：下一次返回 remote=None 的同步不得抹掉已暂存的云端恢复目标。
    server.cloud["updateTime"] = time() - 200
    await coordinator.synchronize()
    assert coordinator.pending_cloud_resume is not None
    consumed = coordinator.consume_cloud_resume()
    assert consumed is not None and coordinator.pending_cloud_resume is None

    # 若同步在途期间发生切章（推进代次），迟到的云端接管不得生效。
    entered, release = asyncio.Event(), asyncio.Event()
    server.cloud["updateTime"] = time() - 2
    server.progress_gate = (entered, release)
    coordinator.sync.record(doc, anchor, updated_at=time() - 60)
    late_sync = asyncio.create_task(coordinator.synchronize())
    await asyncio.wait_for(entered.wait(), 1.0)
    coordinator.begin_chapter_change()
    server.progress_gate = None
    release.set()
    await late_sync
    assert takeovers == 1
    assert coordinator.pending_cloud_resume is None

    # 真实翻页（reading_changed）也应清除尚未消费的云端恢复目标。
    server.cloud["updateTime"] = time() - 1
    coordinator.set_document(doc)
    coordinator.sync.record(doc, anchor, updated_at=time() - 60)
    await coordinator.synchronize()
    assert coordinator.pending_cloud_resume is not None
    coordinator.reading_changed()
    assert coordinator.pending_cloud_resume is None
    await coordinator.provider.aclose()


@pytest.mark.parametrize(
    ("phase", "expected_status", "expect_notice"),
    [
        ("prepare", "local", False),
        ("post", "unknown", False),
        ("readback", "accepted", False),
        ("reject", "local", True),
    ],
)
async def test_exit_sync_http_phases_share_budget_without_replaying_time(
    tmp_path: Path,
    phase: str,
    expected_status: str,
    expect_notice: bool,
) -> None:
    """离书同步在各 HTTP 阶段共享总预算且按阶段准确落盘区间状态，重复 close 不重放时长。"""
    now = [0.0]
    stamp = time() - 30
    entered = asyncio.Event()
    writes = 0
    cloud: dict[str, int | float] = {
        "chapterUid": 2,
        "chapterOffset": 0,
        "updateTime": stamp - 60,
        "progress": 17,
    }

    async def respond(request: httpx.Request) -> httpx.Response:
        """按 phase 精确停滞或拒绝对应 HTTP 阶段。"""
        nonlocal writes
        path = request.url.path
        if path == "/api/agent/gateway":
            if phase == "readback" and writes:
                entered.set()
                await asyncio.Future[None]()
            return httpx.Response(200, json={"bookId": "1", "book": dict(cloud)})
        if path == "/api/skills/apikeyGet":
            return httpx.Response(200, json={"apikey": "key"})
        if path == "/web/login/renewal":
            return httpx.Response(200, json={"succ": 1})
        if path == "/web/getConfig":
            return httpx.Response(200, json={"token": "timing-token"})
        if request.method == "GET":
            if phase == "prepare":
                entered.set()
                await asyncio.Future[None]()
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
        writes += 1
        body = json.loads(request.content)
        if phase == "post":
            entered.set()
            await asyncio.Future[None]()
        if phase == "reject":
            return httpx.Response(200, json={"errCode": -1000})
        cloud.update(chapterOffset=int(body["co"]), updateTime=time())
        return httpx.Response(200, json={"succ": 1})

    store = ProgressStore(tmp_path / "progress.sqlite3")
    transport = httpx.MockTransport(respond)
    provider = WereadProvider(
        Credentials(vid="reader", skey="session", api_key="key"), transport, cache_root=tmp_path
    )
    account = AccountService(CredentialStore(), transport)
    book = Book("reader", "1", "测试书")
    notices: list[SyncNoticeEvent] = []
    sync = PositionSync(
        provider,
        store,
        book,
        readback_recheck_delays=(0.0, 0.0),
        sync_timeout=1.0,
    )
    coordinator = ReadingSessionCoordinator(
        provider,
        account,
        book,
        store,
        sync=sync,
        clock=lambda: now[0],
        callbacks=SessionCallbacks(on_sync_notice=notices.append),
    )
    doc = ChapterDocument(book, Chapter("2", "章"), "甲😀乙丙", "txt", from_cache=False)
    anchor = prepare_document(doc.source, "txt").anchor_from_source(2)
    coordinator.set_document(doc)
    sync.record(doc, anchor, updated_at=stamp)
    coordinator.reading_clock.frame(300, False)
    now[0] = 5.0
    interval_id = coordinator.time_interval

    queue = BookExitSyncQueue(quit_timeout=0.05)
    await coordinator.close(local_only=False, exit_queue=queue)
    if phase != "reject":
        await asyncio.wait_for(entered.wait(), 1.0)
    await queue.drain(timeout=0.05 if phase != "reject" else 1.0)
    await coordinator.close(local_only=False, exit_queue=queue)

    records = {item.interval_id: item for item in store.time_intervals("reader", "1")}
    assert records[interval_id].status == expected_status
    assert writes == (0 if phase == "prepare" else 1)
    assert bool(notices) is expect_notice
    await provider.aclose()


async def test_exit_sync_under_one_second_uploads_pending_position_without_rt(
    tmp_path: Path,
) -> None:
    """离书时在线余量不足 1 秒但存在待同步位置：仅上传无 rt 位置报文，余量记入 local。"""
    now = [0.0]
    server = _StubSyncServer()
    coordinator, store, _ = _make_coordinator(tmp_path, server, now=now)
    doc = ChapterDocument(coordinator.book, Chapter("2", "章"), "甲乙丙丁", "txt", from_cache=False)
    anchor = prepare_document(doc.source, "txt").anchor_from_source(2)
    assert coordinator.sync is not None
    coordinator.set_document(doc)
    coordinator.sync.record(doc, anchor, updated_at=time() - 20)
    coordinator.reading_clock.frame(300, False)
    now[0] = 0.6

    queue = BookExitSyncQueue(quit_timeout=2.0)
    await coordinator.close(local_only=False, exit_queue=queue)
    assert await queue.drain(timeout=2.0)
    assert len(server.writes) == 1
    assert "rt" not in server.writes[0]
    assert any(
        item.status == "local" and item.seconds == pytest.approx(0.6)
        for item in store.time_intervals("reader", "1")
    )
    await coordinator.provider.aclose()


async def test_init_recovers_stale_intervals_and_handles_storage_lock(tmp_path: Path) -> None:
    """初始化 recover_time=True 回收旧会话未收口时长；遇写锁冲突时优雅降级并上报存储异常。"""
    from weread_cli.storage.reading_time import TimeInterval

    store = ProgressStore(tmp_path / "progress.sqlite3")
    store.time_checkpoints(
        "previous-session",
        [
            TimeInterval("old-cur", "reader", "1", "2", 9.0, "", "current"),
            TimeInterval("old-int", "reader", "1", "2", 4.0, "", "intent"),
        ],
    )
    provider = WereadProvider(Credentials(vid="reader", skey="s", api_key="k"), cache_root=tmp_path)
    account = AccountService(CredentialStore())
    book = Book("reader", "1", "测试书")

    # 外部独占锁期间初始化不崩溃，报告存储错误并标记本地记录暂不可读。
    storage_errors: list[str] = []
    writer = sqlite3.connect(store.path)
    writer.execute("BEGIN EXCLUSIVE")
    try:
        locked = ReadingSessionCoordinator(
            provider,
            account,
            book,
            store,
            recover_time=True,
            callbacks=SessionCallbacks(on_storage_error=storage_errors.append),
        )
        assert storage_errors
        assert "本地记录暂不可读" in locked.reading_time_status()
    finally:
        writer.rollback()
        writer.close()

    # 解锁后正常初始化回收旧会话区间：current -> local(9s)，intent -> unknown(4s)。
    recovered = ReadingSessionCoordinator(provider, account, book, store, recover_time=True)
    assert "本地保留 9秒 · 待确认 4秒" in recovered.reading_time_status()
    await provider.aclose()


async def test_foreground_web_expiry_blocked_followup_unmount_and_cleared_document_guard(
    tmp_path: Path,
) -> None:
    """覆盖前台网页失效通知、拒绝阻塞后的手动跟进、卸载收口与清空正文后的迟到云端接管拦截。"""
    # 1. 前台同步遇网页会话失效 -> 置 web_status='已失效'、发出 auth_expired 通知并抑制跟进。
    now = [0.0]
    server = _StubSyncServer()
    server.auth_expired = "web"
    notices: list[SyncNoticeEvent] = []
    task_events: list[SyncTaskEvent] = []
    coord, _store, _ = _make_coordinator(
        tmp_path,
        server,
        now=now,
        callbacks=SessionCallbacks(
            on_sync_notice=notices.append,
            on_sync_task=task_events.append,
        ),
    )
    doc = ChapterDocument(coord.book, Chapter("2", "章"), "甲乙丙丁", "txt", from_cache=False)
    anchor = prepare_document(doc.source, "txt").anchor_from_source(1)
    assert coord.sync is not None
    coord.set_document(doc)
    coord.sync.record(doc, anchor, updated_at=time() - 30)
    await coord.synchronize()
    assert coord.account.web_status == "已失效"
    assert any(item.auth_expired for item in notices)

    # 2. finalize_unmount 暂停计时、落盘本地时长、置 closing 并发送取消任务通知。
    coord.reading_clock.frame(300, False)
    now[0] = 3.5
    coord.finalize_unmount()
    assert coord.closing
    assert coord.pending_cloud_resume is None
    assert any(event.cancelled for event in task_events)
    await coord.provider.aclose()

    # 3. 自动同步被服务拒绝形成 sync_blocked 后，在途期间按 s 可排队触发手动重试跟进。
    now2 = [0.0]
    server2 = _StubSyncServer()
    server2.refuse_write = True
    entered, release = asyncio.Event(), asyncio.Event()
    server2.read_gate = (entered, release)
    coord2, _store2, _ = _make_coordinator(tmp_path / "b2", server2, now=now2)
    doc2 = ChapterDocument(coord2.book, Chapter("2", "章"), "甲乙丙丁", "txt", from_cache=False)
    anchor2 = prepare_document(doc2.source, "txt").anchor_from_source(1)
    assert coord2.sync is not None
    coord2.set_document(doc2)
    coord2.sync.record(doc2, anchor2, updated_at=time() - 30)
    auto_task = asyncio.create_task(coord2.synchronize(manual=False))
    await asyncio.wait_for(entered.wait(), 1.0)
    coord2.retry_sync()
    server2.read_gate = None
    release.set()
    await auto_task
    # 首次自动写入被拒绝（writes[0]），排队中的手动 s 自动跟进重试并成功（writes[1]）。
    assert len(server2.writes) == 2
    await coord2.provider.aclose()

    # 4. 定位失败清空当前正文（set_document(None)）后，迟到的云端接管不得写入 pending_cloud_resume。
    now3 = [0.0]
    server3 = _StubSyncServer(chapter_uid=3, offset=0)
    server3.cloud["updateTime"] = time() - 2
    gate_in, gate_out = asyncio.Event(), asyncio.Event()
    server3.progress_gate = (gate_in, gate_out)
    takeovers = 0

    def on_takeover() -> None:
        """统计云端接管触发次数。"""
        nonlocal takeovers
        takeovers += 1

    coord3, _store3, _ = _make_coordinator(
        tmp_path / "b3",
        server3,
        now=now3,
        callbacks=SessionCallbacks(on_cloud_takeover=on_takeover),
    )
    doc3_a = ChapterDocument(coord3.book, Chapter("2", "旧章"), "甲乙丙", "txt", from_cache=False)
    doc3_b = ChapterDocument(coord3.book, Chapter("3", "云章"), "云端正文", "txt", from_cache=False)
    assert coord3.sync is not None
    coord3.sync.attach(doc3_b)
    coord3.set_document(doc3_a)
    coord3.sync.record(
        doc3_a, prepare_document(doc3_a.source, "txt").anchor_from_source(1), updated_at=time() - 60
    )
    late = asyncio.create_task(coord3.synchronize())
    await asyncio.wait_for(gate_in.wait(), 1.0)
    coord3.set_document(None)
    server3.progress_gate = None
    gate_out.set()
    await late
    assert takeovers == 0
    assert coord3.pending_cloud_resume is None
    await coord3.provider.aclose()
