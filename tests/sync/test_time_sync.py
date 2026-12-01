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


async def test_time_sync_refreshes_expired_token_once_on_2054_without_replaying_unknown(
    tmp_path: Path,
) -> None:
    """时长写回遇 -2054 时自动刷新一次计时上下文并重试一次；再次拒绝或未知结果绝不重放。"""
    book = Book("reader", "1", "书")
    document = ChapterDocument(book, Chapter("2", "章"), "甲😀乙丙", "txt")
    prepared = prepare_document(document.source, "txt")
    anchor = prepared.anchor_from_source(2)
    stamp = time() - 30
    cloud: dict[str, int | float] = {
        "chapterUid": 2,
        "chapterOffset": 0,
        "updateTime": stamp - 60,
        "progress": 17,
    }
    token_version = 0
    writes: list[dict[str, object]] = []
    renewals = 0
    mode = "retry_once"

    def respond(request: httpx.Request) -> httpx.Response:
        """首次 -2054 后递增 token 版本；校验刷新后的 token 签发重试报文。"""
        nonlocal token_version, renewals, mode
        if request.url.path == "/api/agent/gateway":
            return httpx.Response(200, json={"bookId": "1", "book": cloud})
        if request.url.path == "/api/skills/apikeyGet":
            return httpx.Response(200, json={"apikey": "key"})
        if request.url.path == "/web/login/renewal":
            renewals += 1
            return httpx.Response(200, json={"succ": 1})
        if request.method == "GET":
            token_version += 1
            state = {
                "reader": {
                    "psvts": f"state-{token_version}",
                    "bookInfo": {"bookId": "1", "version": 3},
                    "currentChapter": {"chapterUid": 2, "chapterIdx": 1},
                    "token": f"token-{token_version}",
                }
            }
            return httpx.Response(
                200, text=f"<script>window.__INITIAL_STATE__={json.dumps(state)};</script>"
            )
        assert request.url.path == "/web/book/read"
        body = json.loads(request.content)
        writes.append(body)
        if mode == "retry_once" and len(writes) == 1:
            return httpx.Response(200, json={"errCode": -2054})
        if mode == "always_2054":
            return httpx.Response(200, json={"errCode": -2054})
        if mode == "unknown_reply":
            return httpx.Response(500)
        cloud.update(chapterOffset=int(body["co"]), updateTime=time())
        return httpx.Response(200, json={"succ": 1})

    provider = WereadProvider(
        Credentials(vid="reader", skey="test", api_key="key"), httpx.MockTransport(respond)
    )
    store = ProgressStore(tmp_path / "progress.sqlite3")
    sync = PositionSync(provider, store, book)
    sync.record(document, anchor, updated_at=stamp)

    # 1. 首次遇 -2054 -> 刷新计时上下文并重试一次成功，不重复续期
    store.time_checkpoint(
        "s1", TimeInterval("iv-1", "reader", "1", "2", 60.0, json.dumps(asdict(anchor)))
    )
    await settle_online(sync, "iv-1", lambda: True)
    assert sync.status == "同步成功"
    assert len(writes) == 2
    assert writes[0]["ps"] == "state-1" and writes[1]["ps"] == "state-2"
    assert renewals == 1
    assert (
        next(i for i in store.time_intervals("reader", "1") if i.interval_id == "iv-1").status
        == "accepted"
    )

    # 2. 重试后仍返回 -2054 -> 最多重试一次，不再重发，时长降级为 local 且清理 attempt
    writes.clear()
    mode = "always_2054"
    sync.record(document, prepared.anchor_from_source(3), updated_at=stamp + 10)
    store.time_checkpoint(
        "s1",
        TimeInterval(
            "iv-2",
            "reader",
            "1",
            "2",
            60.0,
            json.dumps(asdict(prepared.anchor_from_source(3))),
        ),
    )
    await settle_online(sync, "iv-2", lambda: True)
    assert len(writes) == 2
    assert (
        next(i for i in store.time_intervals("reader", "1") if i.interval_id == "iv-2").status
        == "local"
    )
    assert store.pending_position("reader", "1", attempt=True) is None

    # 3. 写回返回未知结果（HTTP 500）-> 绝不自动重放，状态记为 unknown
    writes.clear()
    mode = "unknown_reply"
    sync.record(document, prepared.anchor_from_source(1), updated_at=stamp + 20)
    store.time_checkpoint(
        "s1",
        TimeInterval(
            "iv-3",
            "reader",
            "1",
            "2",
            60.0,
            json.dumps(asdict(prepared.anchor_from_source(1))),
        ),
    )
    await settle_online(sync, "iv-3", lambda: True)
    assert len(writes) == 1
    assert (
        next(i for i in store.time_intervals("reader", "1") if i.interval_id == "iv-3").status
        == "unknown"
    )
    await provider.aclose()


async def test_time_sync_upgrades_cached_context_without_token_and_reuses_timing_context(
    tmp_path: Path,
) -> None:
    """无时长写回缓存的无 token 上下文在时长写回时自动补拉 token，后续同章时长写回命中 3 次请求。"""
    book = Book("reader", "1", "书")
    document = ChapterDocument(book, Chapter("2", "章"), "甲😀乙丙", "txt", verified_online=False)
    prepared = prepare_document(document.source, "txt")
    stamp = time() - 30
    cloud: dict[str, int | float] = {
        "chapterUid": 2,
        "chapterOffset": 0,
        "updateTime": stamp - 60,
        "progress": 17,
    }
    paths: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """阅读页不含 token，仅 /web/getConfig 返回计时 token。"""
        paths.append(request.url.path)
        if request.url.path == "/api/agent/gateway":
            return httpx.Response(200, json={"bookId": "1", "book": cloud})
        if request.url.path == "/api/skills/apikeyGet":
            return httpx.Response(200, json={"apikey": "key"})
        if request.url.path == "/web/login/renewal":
            return httpx.Response(200, json={"succ": 1})
        if request.url.path == "/web/getConfig":
            return httpx.Response(200, json={"token": "config-timing-token"})
        if request.method == "GET":
            state = {
                "reader": {
                    "psvts": "state-no-token",
                    "bookInfo": {"bookId": "1", "version": 3},
                    "currentChapter": {"chapterUid": 2, "chapterIdx": 1},
                }
            }
            return httpx.Response(
                200, text=f"<script>window.__INITIAL_STATE__={json.dumps(state)};</script>"
            )
        body = json.loads(request.content)
        cloud.update(chapterOffset=int(body["co"]), updateTime=time())
        return httpx.Response(200, json={"succ": 1})

    provider = WereadProvider(
        Credentials(vid="reader", skey="test", api_key="key"), httpx.MockTransport(respond)
    )
    store = ProgressStore(tmp_path / "progress.sqlite3")
    sync = PositionSync(provider, store, book)

    # 1. 先做一次无时长写回（缓存的上下文不含 token）
    anchor1 = prepared.anchor_from_source(1)
    sync.record(document, anchor1, updated_at=stamp)
    await sync.sync()
    assert sync.status == "同步成功"
    assert "/web/getConfig" not in paths

    # 2. 同章时长写回：不能误用无 token 的缓存，需拉取含 token 的上下文
    paths.clear()
    anchor2 = prepared.anchor_from_source(2)
    sync.record(document, anchor2, updated_at=stamp + 5)
    store.time_checkpoint(
        "s1", TimeInterval("iv-1", "reader", "1", "2", 60.0, json.dumps(asdict(anchor2)))
    )
    await settle_online(sync, "iv-1", lambda: True)
    assert sync.status == "同步成功"
    assert paths.count("/web/getConfig") == 1
    assert "/web/login/renewal" not in paths

    # 3. 再次同章时长写回：直接复用带 token 的缓存上下文，严格 3 次请求
    paths.clear()
    anchor3 = prepared.anchor_from_source(3)
    sync.record(document, anchor3, updated_at=stamp + 10)
    store.time_checkpoint(
        "s1", TimeInterval("iv-2", "reader", "1", "2", 60.0, json.dumps(asdict(anchor3)))
    )
    await settle_online(sync, "iv-2", lambda: True)
    assert sync.status == "同步成功"
    assert paths == ["/api/agent/gateway", "/web/book/read", "/api/agent/gateway"]
    await provider.aclose()


async def test_time_sync_2054_refresh_recovers_from_401_via_single_renewal(
    tmp_path: Path,
) -> None:
    """保鲜窗口内时长写回遇 -2054 后刷新上下文恰遇 401，自动按需续期一次并完成重试。"""
    book = Book("reader", "1", "书")
    document = ChapterDocument(book, Chapter("2", "章"), "甲😀乙丙", "txt", verified_online=False)
    prepared = prepare_document(document.source, "txt")
    stamp = time() - 30
    cloud: dict[str, int | float] = {
        "chapterUid": 2,
        "chapterOffset": 0,
        "updateTime": stamp - 60,
        "progress": 17,
    }
    renewals = 0
    writes = 0
    expire_on_2054 = False
    reader_401_once = False

    def respond(request: httpx.Request) -> httpx.Response:
        """第二轮首次写回返回 -2054，紧随其后的阅读页拉取返回一次 401，续期后放行。"""
        nonlocal renewals, writes, expire_on_2054, reader_401_once
        if request.url.path == "/api/agent/gateway":
            return httpx.Response(200, json={"bookId": "1", "book": cloud})
        if request.url.path == "/api/skills/apikeyGet":
            return httpx.Response(200, json={"apikey": "key"})
        if request.url.path == "/web/login/renewal":
            renewals += 1
            return httpx.Response(200, json={"succ": 1})
        if request.method == "GET":
            if reader_401_once:
                reader_401_once = False
                return httpx.Response(401)
            state = {
                "reader": {
                    "psvts": f"state-{renewals}",
                    "bookInfo": {"bookId": "1", "version": 3},
                    "currentChapter": {"chapterUid": 2, "chapterIdx": 1},
                    "token": f"token-{renewals}",
                }
            }
            return httpx.Response(
                200, text=f"<script>window.__INITIAL_STATE__={json.dumps(state)};</script>"
            )
        writes += 1
        if expire_on_2054:
            expire_on_2054 = False
            reader_401_once = True
            return httpx.Response(200, json={"errCode": -2054})
        body = json.loads(request.content)
        cloud.update(chapterOffset=int(body["co"]), updateTime=time())
        return httpx.Response(200, json={"succ": 1})

    provider = WereadProvider(
        Credentials(vid="reader", skey="test", api_key="key"), httpx.MockTransport(respond)
    )
    store = ProgressStore(tmp_path / "progress.sqlite3")
    sync = PositionSync(provider, store, book)

    # 先完成一次首次写回，进入保鲜窗口并缓存带 token 的上下文
    anchor1 = prepared.anchor_from_source(1)
    sync.record(document, anchor1, updated_at=stamp)
    store.time_checkpoint(
        "s1", TimeInterval("iv-init", "reader", "1", "2", 60.0, json.dumps(asdict(anchor1)))
    )
    await settle_online(sync, "iv-init", lambda: True)
    assert renewals == 1

    # 第二轮：写回遇 -2054 -> 刷新上下文遇 401 -> 触发单次续期 -> 重拉上下文 -> 重试写回成功
    writes = 0
    expire_on_2054 = True
    anchor2 = prepared.anchor_from_source(2)
    sync.record(document, anchor2, updated_at=stamp + 10)
    store.time_checkpoint(
        "s1", TimeInterval("iv-2054", "reader", "1", "2", 60.0, json.dumps(asdict(anchor2)))
    )
    await settle_online(sync, "iv-2054", lambda: True)
    assert sync.status == "同步成功"
    assert renewals == 2
    assert writes == 2
    assert (
        next(i for i in store.time_intervals("reader", "1") if i.interval_id == "iv-2054").status
        == "accepted"
    )
    await provider.aclose()
