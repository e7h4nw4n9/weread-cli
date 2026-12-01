"""单次当前在线报告的 HTTP 边界，不访问真实凭据或云端。"""

import asyncio
import json
from dataclasses import asdict
from pathlib import Path
from time import time

import httpx
import pytest

from weread_tui.account.credentials import Credentials
from weread_tui.core.models import Book, Chapter, ChapterDocument
from weread_tui.reading.source_positions import prepare_document
from weread_tui.storage.progress import ProgressStore
from weread_tui.storage.reading_time import TimeInterval
from weread_tui.sync.position_sync import PositionSync
from weread_tui.sync.time_sync import settle_online
from weread_tui.weread.provider import WereadProvider


@pytest.mark.parametrize(
    "outcome,status",
    [
        ("success", "accepted"),
        ("reject", "local"),
        ("connect", "local"),
        ("timeout", "unknown"),
        ("interrupt", "unknown"),
        ("late", "accepted"),
        ("readback_failure", "accepted"),
        ("generation", "local"),
        ("token", "local"),
        ("no_pending", "accepted"),
    ],
)
async def test_current_interval_single_http_attempt(
    tmp_path: Path, outcome: str, status: str
) -> None:
    """tmp_path 隔离账本，outcome 模拟发送和读回边界，status 为时长独立结论。"""
    book = Book("reader", "1", "书")
    document = ChapterDocument(book, Chapter("2", "章"), "甲😀乙", "txt")
    stamp = time() - 30
    cloud = {"chapterUid": 2, "chapterOffset": 0, "updateTime": stamp - 30, "progress": 17}
    writes: list[dict[str, object]] = []
    valid = True
    store = ProgressStore(tmp_path / "progress.sqlite3")

    def respond(request: httpx.Request) -> httpx.Response:
        """使用真实 HTTP 报文验证 token、整数秒、持久化意图和迟到回执。"""
        nonlocal valid
        if request.url.path == "/api/agent/gateway":
            if writes and outcome == "readback_failure":
                raise httpx.ConnectError("offline", request=request)
            return httpx.Response(200, json={"bookId": "1", "book": cloud})
        if request.url.path == "/api/skills/apikeyGet":
            return httpx.Response(200, json={"apikey": "key"})
        if request.url.path == "/web/login/renewal":
            return httpx.Response(200, json={"succ": 1})
        if request.url.path == "/web/getConfig":
            valid = outcome != "generation"
            return httpx.Response(
                200, json={"token": "" if outcome == "token" else "real-page-config-token"}
            )
        if request.method == "GET":
            state = {
                "reader": {
                    "psvts": "state",
                    "bookInfo": {"bookId": "1", "version": 3},
                    "currentChapter": {"chapterUid": 2, "chapterIdx": 1},
                }
            }
            return httpx.Response(
                200, text=f"<script>window.__INITIAL_STATE__={json.dumps(state)};</script>"
            )
        body = json.loads(request.content)
        assert body["rt"] == 60 and body["co"] == 3 and body["pr"] == 17
        assert body["sg"] and body["pc"] != 0
        assert store.pending_position("reader", "1", attempt=True) is not None
        assert store.time_intervals("reader", "1")[0].status == "intent"
        writes.append(body)
        if outcome == "connect":
            raise httpx.ConnectError("offline", request=request)
        if outcome == "reject":
            return httpx.Response(200, json={"succ": 0})
        cloud.update(chapterOffset=3, updateTime=time())
        if outcome == "timeout":
            raise httpx.ReadTimeout("lost", request=request)
        if outcome == "interrupt":
            raise asyncio.CancelledError
        if outcome == "late":
            sync.record(document, prepare_document(document.source, "txt").anchor_from_source(0))
        return httpx.Response(200, json={"succ": 1})

    provider = WereadProvider(
        Credentials(vid="reader", skey="test", api_key="key"), httpx.MockTransport(respond)
    )
    sync = PositionSync(provider, store, book)
    anchor = prepare_document(document.source, "txt").anchor_from_source(2)
    sync.record(document, anchor, updated_at=stamp)
    if outcome == "no_pending":
        event = store.pending_position("reader", "1")
        assert event is not None
        store.finish_attempt(event, "previous-receipt")
    store.time_checkpoint(
        "session", TimeInterval("current", "reader", "1", "2", 60.9, json.dumps(asdict(anchor)))
    )
    if outcome == "interrupt":
        with pytest.raises(asyncio.CancelledError):
            await settle_online(sync, "current", lambda: valid)
    else:
        await settle_online(sync, "current", lambda: valid)
    records = store.time_intervals("reader", "1")
    assert records[0].status == status
    assert sum(item.seconds for item in records) == pytest.approx(60.9)
    if writes:
        assert records[0].seconds == 60
        assert records[1].status == "local"
    if outcome == "readback_failure":
        assert "已接收" in sync.status and "上传失败" not in sync.status
    if outcome == "late":
        pending = store.pending_position("reader", "1")
        assert pending is not None and pending.offset == 0
    if outcome in ("timeout", "interrupt"):
        # 坐标核实只能结束位置意图，不能将未知时长标成已接收。
        await sync.sync()
        assert store.time_intervals("reader", "1")[0].status == "unknown"
    await settle_online(sync, "current", lambda: True)
    assert len(writes) == (0 if outcome in ("generation", "token") else 1)


async def test_position_attempt_without_pending_is_still_reconciled(tmp_path: Path) -> None:
    """tmp_path 保存只有意图的书籍，重启书架仍应枚举并只读核实。"""
    from weread_tui.sync.models import PendingPosition

    document = ChapterDocument(Book("reader", "1", "书"), Chapter("2", "章"), "正文", "txt")
    store = ProgressStore(tmp_path / "progress.sqlite3")
    anchor = prepare_document(document.source, "txt").anchor_from_source(1)
    position = store.save(document, anchor, updated_at=time() - 30)
    event = PendingPosition("time-write", position, 1)
    store.start_attempt(event)

    def respond(request: httpx.Request) -> httpx.Response:
        """request 只允许官方进度读取，不允许重复业务写入。"""
        assert request.url.path == "/api/agent/gateway"
        return httpx.Response(
            200,
            json={
                "bookId": "1",
                "book": {"chapterUid": 2, "chapterOffset": 1, "updateTime": time(), "progress": 17},
            },
        )

    provider = WereadProvider(
        Credentials(vid="reader", api_key="key"), httpx.MockTransport(respond)
    )
    assert store.pending_books("reader") == ["1"]
    await PositionSync(provider, store, document.book).sync()
    assert store.pending_position("reader", "1", attempt=True) is None
    assert store.sync_receipt("reader", "1") is not None
    assert store.pending_books("reader") == []


async def test_time_sync_logs_transient_network_as_warning_and_http_error_as_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """暂态网络超时/不可达记 WARNING sync.reading_time.deferred，协议/HTTP 错误记 ERROR sync.reading_time。"""
    from weread_tui.core import diagnostics

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    assert diagnostics.configure(level="warning")
    book = Book("reader", "b1", "书")
    document = ChapterDocument(book, Chapter("2", "章"), "甲乙丙", "txt")
    anchor = prepare_document(document.source, "txt").anchor_from_source(1)
    store = ProgressStore(tmp_path / "progress.sqlite3")

    # 1. 断网 ConnectError -> WARNING sync.reading_time.deferred（不记 ERROR）
    offline = WereadProvider(
        Credentials(vid="reader", skey="secret", api_key="key"),
        httpx.MockTransport(
            lambda request: (_ for _ in ()).throw(httpx.ConnectError("offline", request=request))
        ),
    )
    sync = PositionSync(offline, store, book)
    sync.record(document, anchor, updated_at=time() - 30)
    store.time_checkpoint(
        "s1", TimeInterval("i-net", "reader", "b1", "2", 60.0, json.dumps(asdict(anchor)))
    )
    await settle_online(sync, "i-net", lambda: True)

    log = tmp_path / ".local/state/weread-tui/weread.log"
    first_entries = [
        (line.split(" ", 3)[2], json.loads(line.split(" ", 3)[3]))
        for line in log.read_text().splitlines()
        if line.strip()
    ]
    assert ("WARNING", "sync.reading_time.deferred") in {
        (level, rec["stage"]) for level, rec in first_entries
    }
    assert all(level != "ERROR" for level, _ in first_entries)

    # 2. HTTP 500 协议错误（/web/login/renewal 返回 500）-> ERROR sync.reading_time
    def fail_renewal(request: httpx.Request) -> httpx.Response:
        """按 request 放行网关与校验，对续期返回 HTTP 500 触发 HTTPStatusError。"""
        if request.url.path == "/api/agent/gateway":
            return httpx.Response(
                200,
                json={
                    "bookId": "b1",
                    "book": {
                        "chapterUid": 2,
                        "chapterOffset": 0,
                        "updateTime": time() - 60,
                        "progress": 10,
                    },
                },
            )
        if request.url.path == "/api/skills/apikeyGet":
            return httpx.Response(200, json={"apikey": "key"})
        return httpx.Response(500, text="secret-500")

    http_err_provider = WereadProvider(
        Credentials(vid="reader", skey="secret", api_key="key"),
        httpx.MockTransport(fail_renewal),
    )
    sync2 = PositionSync(http_err_provider, store, book)
    sync2.attach(document)
    store.time_checkpoint(
        "s2", TimeInterval("i-http", "reader", "b1", "2", 60.0, json.dumps(asdict(anchor)))
    )
    await settle_online(sync2, "i-http", lambda: True)

    content = log.read_text()
    assert "secret-500" not in content
    all_entries = [
        (line.split(" ", 3)[2], json.loads(line.split(" ", 3)[3]))
        for line in content.splitlines()
        if line.strip()
    ]
    assert any(
        level == "ERROR" and rec["stage"] == "sync.reading_time" and rec.get("status_code") == 500
        for level, rec in all_entries
    )
