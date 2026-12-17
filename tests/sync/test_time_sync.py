"""单次当前在线报告的 HTTP 边界，不访问真实凭据或云端。"""

import asyncio
import json
from dataclasses import asdict
from pathlib import Path
from time import time

import httpx
import pytest

from weread_cli.account.credentials import Credentials
from weread_cli.core.models import Book, Chapter, ChapterDocument
from weread_cli.reading.source_positions import prepare_document
from weread_cli.storage.progress import ProgressStore
from weread_cli.storage.reading_time import TimeInterval
from weread_cli.sync.position_sync import PositionSync
from weread_cli.weread.provider import WereadProvider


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
    sync_outcome = None
    if outcome == "interrupt":
        with pytest.raises(asyncio.CancelledError):
            await sync.settle_time("current", lambda: valid)
    else:
        sync_outcome = await sync.settle_time("current", lambda: valid)
    records = store.time_intervals("reader", "1")
    assert records[0].status == status
    assert sum(item.seconds for item in records) == pytest.approx(60.9)
    if writes:
        assert records[0].seconds == 60
        assert records[1].status == "local"
    if outcome == "readback_failure":
        assert sync_outcome is not None
        assert "已接收" in sync_outcome.status and "上传失败" not in sync_outcome.status
    if outcome == "late":
        pending = store.pending_position("reader", "1")
        assert pending is not None and pending.offset == 0
    if outcome in ("timeout", "interrupt"):
        # 坐标核实只能结束位置意图，不能将未知时长标成已接收。
        await sync.sync()
        assert store.time_intervals("reader", "1")[0].status == "unknown"
    skipped = await sync.settle_time("current", lambda: True)
    assert skipped.time_status == "skipped"
    assert len(writes) == (0 if outcome in ("generation", "token") else 1)


async def test_position_attempt_without_pending_is_still_reconciled(tmp_path: Path) -> None:
    """tmp_path 保存只有意图的书籍，重启书架仍应枚举并只读核实。"""
    from weread_cli.sync.models import PendingPosition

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
    from weread_cli.core import diagnostics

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
    await sync.settle_time("i-net", lambda: True)

    log = tmp_path / ".local/state/weread-cli/weread.log"
    first_entries = [
        (line.split(" ", 3)[2], json.loads(line.split(" ", 3)[3]))
        for line in log.read_text().splitlines()
        if line.strip()
    ]
    assert ("WARNING", "sync.reading_time.deferred") in {
        (level, rec["stage"]) for level, rec in first_entries
    }
    assert all(level != "ERROR" for level, _ in first_entries)

    # 2. HTTP 500 协议错误（/web/login/renewal 返回 500）-> ERROR sync.reading_time.http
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
        if request.url.path.startswith("/web/reader/"):
            return httpx.Response(401)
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
    await sync2.settle_time("i-http", lambda: True)

    content = log.read_text()
    assert "secret-500" not in content
    all_entries = [
        (line.split(" ", 3)[2], json.loads(line.split(" ", 3)[3]))
        for line in content.splitlines()
        if line.strip()
    ]
    assert any(
        level == "ERROR"
        and rec["stage"] == "sync.reading_time.http"
        and rec.get("status_code") == 500
        for level, rec in all_entries
    )


@pytest.mark.parametrize(
    "renewal,succ_state,error_code",
    [
        ({}, "missing", None),
        ({"succ": 1, "errCode": 123, "private": "fixture-secret"}, "confirmed", 123),
        ({"succ": "1", "errcode": "fixture-secret"}, "string_one", None),
    ],
)
async def test_unconfirmed_write_renewal_logs_safe_fields_and_preserves_pending(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    renewal: dict[str, object],
    succ_state: str,
    error_code: int | None,
) -> None:
    """renewal 模拟服务回执，两个同步入口都应保留本地进度并记录脱敏字段。"""
    from weread_cli.core import diagnostics

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    assert diagnostics.configure()
    book = Book("reader", "1", "书")
    document = ChapterDocument(book, Chapter("2", "章"), "甲乙", "txt")
    anchor = prepare_document(document.source, "txt").anchor_from_source(1)
    store = ProgressStore(tmp_path / "progress.sqlite3")

    def respond(request: httpx.Request) -> httpx.Response:
        """request 仅允许写回前预检，任何后续请求都令测试失败。"""
        if request.url.path == "/api/agent/gateway":
            return httpx.Response(
                200,
                json={
                    "bookId": "1",
                    "book": {
                        "chapterUid": 2,
                        "chapterOffset": 0,
                        "updateTime": 100,
                        "progress": 17,
                    },
                },
            )
        if request.url.path == "/api/skills/apikeyGet":
            return httpx.Response(200, json={"apikey": "fixture-secret"})
        if request.url.path.startswith("/web/reader/"):
            return httpx.Response(401)
        assert request.url.path == "/web/login/renewal"
        return httpx.Response(200, json=renewal)

    provider = WereadProvider(
        Credentials(vid="reader", skey="fixture-secret", api_key="fixture-secret"),
        httpx.MockTransport(respond),
    )
    try:
        sync = PositionSync(provider, store, book)
        sync.record(document, anchor, updated_at=200)
        pending = store.pending_position("reader", "1")
        assert pending is not None
        assert (await sync.sync()).notice_level == "error"
        store.time_checkpoint(
            "session", TimeInterval("interval", "reader", "1", "2", 60, json.dumps(asdict(anchor)))
        )
        rolled_back: list[float] = []
        outcome = await sync.settle_time("interval", lambda: True, on_rollback=rolled_back.append)
        assert outcome.time_status == "rolled_back" and rolled_back == [60]
        assert store.pending_position("reader", "1") == pending
        assert store.pending_position("reader", "1", attempt=True) is None
    finally:
        await provider.aclose()

    content = (tmp_path / ".local/state/weread-cli/weread.log").read_text()
    assert "fixture-secret" not in content
    entries = [json.loads(line.split(" ", 3)[3]) for line in content.splitlines()]
    stage = "web_session.write_renewal_unconfirmed"
    assert [entry for entry in entries if entry["stage"] == stage] == [
        {
            "stage": stage,
            "succ_state": succ_state,
            "response_empty": not renewal,
            "has_error_code": bool(renewal.get("errCode", renewal.get("errcode"))),
            "error_code": error_code,
        }
    ] * 2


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
    outcome1 = await sync.settle_time("iv-1", lambda: True)
    assert outcome1.status == "同步成功"
    assert len(writes) == 2
    assert writes[0]["ps"] == "state-1" and writes[1]["ps"] == "state-2"
    assert renewals == 0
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
    await sync.settle_time("iv-2", lambda: True)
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
    await sync.settle_time("iv-3", lambda: True)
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
    assert (await sync.sync()).status == "同步成功"
    assert "/web/getConfig" not in paths

    # 2. 同章时长写回：不能误用无 token 的缓存，需拉取含 token 的上下文
    paths.clear()
    anchor2 = prepared.anchor_from_source(2)
    sync.record(document, anchor2, updated_at=stamp + 5)
    store.time_checkpoint(
        "s1", TimeInterval("iv-1", "reader", "1", "2", 60.0, json.dumps(asdict(anchor2)))
    )
    assert (await sync.settle_time("iv-1", lambda: True)).status == "同步成功"
    assert paths.count("/web/getConfig") == 1
    assert "/web/login/renewal" not in paths

    # 3. 再次同章时长写回：直接复用带 token 的缓存上下文，严格 3 次请求
    paths.clear()
    anchor3 = prepared.anchor_from_source(3)
    sync.record(document, anchor3, updated_at=stamp + 10)
    store.time_checkpoint(
        "s1", TimeInterval("iv-2", "reader", "1", "2", 60.0, json.dumps(asdict(anchor3)))
    )
    assert (await sync.settle_time("iv-2", lambda: True)).status == "同步成功"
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
    await sync.settle_time("iv-init", lambda: True)
    assert renewals == 0

    # 第二轮：写回遇 -2054 -> 刷新上下文遇 401 -> 触发单次续期 -> 重拉上下文 -> 重试写回成功
    writes = 0
    expire_on_2054 = True
    anchor2 = prepared.anchor_from_source(2)
    sync.record(document, anchor2, updated_at=stamp + 10)
    store.time_checkpoint(
        "s1", TimeInterval("iv-2054", "reader", "1", "2", 60.0, json.dumps(asdict(anchor2)))
    )
    outcome_2054 = await sync.settle_time("iv-2054", lambda: True)
    assert outcome_2054.status == "同步成功"
    assert renewals == 1
    assert writes == 2
    assert (
        next(i for i in store.time_intervals("reader", "1") if i.interval_id == "iv-2054").status
        == "accepted"
    )
    await provider.aclose()


async def test_time_sync_rebinds_latest_position_on_page_turn_and_chapter_switch_during_prepare(
    tmp_path: Path,
) -> None:
    """准备上下文期间翻页或切章不放弃有效时长：同章直接改绑新锚点，跨章切换新章上下文并更新区间元数据。"""
    book = Book("reader", "1", "书")
    doc2 = ChapterDocument(book, Chapter("2", "二章"), "甲😀乙丙丁", "txt")
    doc3 = ChapterDocument(book, Chapter("3", "三章"), "戊己庚辛", "txt")
    prepared2 = prepare_document(doc2.source, "txt")
    prepared3 = prepare_document(doc3.source, "txt")
    anchor2_old = prepared2.anchor_from_source(1)
    anchor2_new = prepared2.anchor_from_source(3)
    anchor3 = prepared3.anchor_from_source(2)
    stamp = time() - 60
    cloud: dict[str, int | float] = {
        "chapterUid": 2,
        "chapterOffset": 0,
        "updateTime": stamp - 30,
        "progress": 20,
    }
    writes: list[dict[str, object]] = []
    stage = "page_turn"
    switched = False
    store = ProgressStore(tmp_path / "progress.sqlite3")

    def respond(request: httpx.Request) -> httpx.Response:
        """在拉取阅读页上下文时模拟用户继续翻页或切入下一章。"""
        nonlocal switched
        if request.url.path == "/api/agent/gateway":
            return httpx.Response(200, json={"bookId": "1", "book": cloud})
        if request.url.path == "/api/skills/apikeyGet":
            return httpx.Response(200, json={"apikey": "key"})
        if request.url.path == "/web/login/renewal":
            return httpx.Response(200, json={"succ": 1})
        if request.method == "GET":
            # 模拟准备上下文期间用户翻页（同章）或切章（跨章）
            if stage == "page_turn" and not switched:
                switched = True
                sync.record(doc2, anchor2_new, updated_at=stamp + 10)
            elif stage == "chapter_switch" and not switched:
                switched = True
                sync.record(doc3, anchor3, updated_at=stamp + 30)
            is_ch3 = request.url.path.endswith("k" + encode_id_for_test("3"))
            uid = 3 if is_ch3 else 2
            idx = 2 if is_ch3 else 1
            state = {
                "reader": {
                    "psvts": f"state-{uid}",
                    "bookInfo": {"bookId": "1", "version": 3},
                    "currentChapter": {"chapterUid": uid, "chapterIdx": idx},
                    "token": f"token-{uid}",
                }
            }
            return httpx.Response(
                200, text=f"<script>window.__INITIAL_STATE__={json.dumps(state)};</script>"
            )
        body = json.loads(request.content)
        writes.append(body)
        uid_written = 3 if body["c"] == encode_id_for_test("3") else 2
        cloud.update(chapterUid=uid_written, chapterOffset=int(body["co"]), updateTime=time())
        return httpx.Response(200, json={"succ": 1})

    from weread_cli.weread.chapter_protocol import encode_id as encode_id_for_test

    provider = WereadProvider(
        Credentials(vid="reader", skey="test", api_key="key"), httpx.MockTransport(respond)
    )
    sync = PositionSync(provider, store, book)
    sync.record(doc2, anchor2_old, updated_at=stamp)

    # 1. 准备期同章翻页：使用新偏移（甲😀乙 -> UTF-16 长度 4）与 60s 一并提交，并更新区间锚点
    store.time_checkpoint(
        "s1", TimeInterval("iv-page", "reader", "1", "2", 60.0, json.dumps(asdict(anchor2_old)))
    )
    outcome1 = await sync.settle_time("iv-page", lambda: True)
    assert outcome1.time_status == "accepted"
    assert len(writes) == 1
    first_write = writes[0]
    assert (
        first_write["c"] == encode_id_for_test("2")
        and first_write["co"] == 4
        and first_write["rt"] == 60
    )
    rec1 = next(i for i in store.time_intervals("reader", "1") if i.interval_id == "iv-page")
    assert rec1.status == "accepted"
    assert rec1.chapter_uid == "2"
    assert rec1.anchor == json.dumps(asdict(anchor2_new))

    # 2. 准备期跨章切入第 3 章：自动切换第 3 章写回上下文（ci=2, c=encode_id("3")），更新区间章节与锚点
    writes.clear()
    stage = "chapter_switch"
    switched = False
    # 清除第 2 章缓存以触发拉取上下文期间切章
    provider.invalidate_write_context("1", "2")
    store.time_checkpoint(
        "s1", TimeInterval("iv-ch", "reader", "1", "2", 60.0, json.dumps(asdict(anchor2_new)))
    )
    outcome2 = await sync.settle_time("iv-ch", lambda: True)
    assert outcome2.time_status == "accepted"
    assert len(writes) == 1
    second_write = writes[0]
    assert (
        second_write["c"] == encode_id_for_test("3")
        and second_write["ci"] == 2
        and second_write["co"] == 2
    )
    assert second_write["rt"] == 60 and second_write["ps"] == "state-3"
    rec2 = next(i for i in store.time_intervals("reader", "1") if i.interval_id == "iv-ch")
    assert rec2.status == "accepted"
    assert rec2.chapter_uid == "3"
    assert rec2.anchor == json.dumps(asdict(anchor3))
    await provider.aclose()


async def test_time_sync_rollback_on_pre_send_failure_and_guards_unknown_or_rejected(
    tmp_path: Path,
) -> None:
    """发送前失败/not_sent 在仍阅读本书时无损滚回并删临时记录；离书、明确拒绝与已入意图未知结果绝不滚回。"""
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
    mode = "prepare_offline"
    writes = 0

    def respond(request: httpx.Request) -> httpx.Response:
        """按 mode 控制发送前失败、not_sent、明确拒绝与未知结果。"""
        nonlocal writes
        if request.url.path == "/api/agent/gateway":
            if mode == "prepare_offline":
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
        writes += 1
        if mode == "not_sent":
            raise httpx.ConnectError("connect refused", request=request)
        if mode == "rejected":
            return httpx.Response(200, json={"succ": 0})
        if mode == "unknown":
            raise httpx.ReadTimeout("timeout after send", request=request)
        cloud.update(chapterOffset=3, updateTime=time())
        return httpx.Response(200, json={"succ": 1})

    provider = WereadProvider(
        Credentials(vid="reader", skey="test", api_key="key"), httpx.MockTransport(respond)
    )
    store = ProgressStore(tmp_path / "progress.sqlite3")
    sync = PositionSync(provider, store, book)
    sync.record(document, anchor, updated_at=stamp)
    rolled_back: list[float] = []

    # 1. 发送前网络故障 + 仍在阅读 -> 滚回 60s 并清理临时 current 记录，零 local 残留
    store.time_checkpoint(
        "s1", TimeInterval("iv-prep", "reader", "1", "2", 60.0, json.dumps(asdict(anchor)))
    )
    assert (
        await sync.settle_time("iv-prep", lambda: True, on_rollback=rolled_back.append)
    ).time_status == "rolled_back"
    assert rolled_back == [60.0]
    assert store.time_intervals("reader", "1") == []

    # 2. 发送阶段明确未发送（ConnectError -> not_sent）+ 仍在阅读 -> 撤回意图并滚回 60s
    rolled_back.clear()
    mode = "not_sent"
    store.time_checkpoint(
        "s1", TimeInterval("iv-ns", "reader", "1", "2", 60.0, json.dumps(asdict(anchor)))
    )
    assert (
        await sync.settle_time("iv-ns", lambda: True, on_rollback=rolled_back.append)
    ).time_status == "rolled_back"
    assert rolled_back == [60.0]
    assert store.time_intervals("reader", "1") == []
    assert store.pending_position("reader", "1", attempt=True) is None

    # 3. 发送前失败但已停止阅读（current=False）-> 不滚回，落为 local 保底
    rolled_back.clear()
    mode = "prepare_offline"
    store.time_checkpoint(
        "s1", TimeInterval("iv-left", "reader", "1", "2", 60.0, json.dumps(asdict(anchor)))
    )
    assert (
        await sync.settle_time("iv-left", lambda: False, on_rollback=rolled_back.append)
    ).time_status == "local"
    assert rolled_back == []
    assert (
        next(i for i in store.time_intervals("reader", "1") if i.interval_id == "iv-left").status
        == "local"
    )

    # 4. 服务明确拒绝（succ=0）-> 归为 local 且绝不滚回
    rolled_back.clear()
    mode = "rejected"
    store.time_checkpoint(
        "s1", TimeInterval("iv-rej", "reader", "1", "2", 60.0, json.dumps(asdict(anchor)))
    )
    assert (
        await sync.settle_time("iv-rej", lambda: True, on_rollback=rolled_back.append)
    ).time_status == "local"
    assert rolled_back == []
    assert (
        next(i for i in store.time_intervals("reader", "1") if i.interval_id == "iv-rej").status
        == "local"
    )

    # 5. 已进入写入意图但结果不明（ReadTimeout）-> 严格标为 unknown，绝不滚回也绝不重放
    rolled_back.clear()
    writes = 0
    mode = "unknown"
    sync.record(document, prepared.anchor_from_source(3), updated_at=stamp + 5)
    store.time_checkpoint(
        "s1",
        TimeInterval(
            "iv-unk",
            "reader",
            "1",
            "2",
            60.0,
            json.dumps(asdict(prepared.anchor_from_source(3))),
        ),
    )
    assert (
        await sync.settle_time("iv-unk", lambda: True, on_rollback=rolled_back.append)
    ).time_status == "unknown"
    assert rolled_back == []
    assert writes == 1
    assert (
        next(i for i in store.time_intervals("reader", "1") if i.interval_id == "iv-unk").status
        == "unknown"
    )
    assert (
        await sync.settle_time("iv-unk", lambda: True, manual=True, on_rollback=rolled_back.append)
    ).time_status == "skipped"
    assert writes == 1
    await provider.aclose()


async def test_time_sync_manual_mode_bypasses_blocked_rejection_and_uploads_time(
    tmp_path: Path,
) -> None:
    """被拒绝阻塞后自动时长同步直接转为本地保留不滚回，显式 manual=True 越过阻塞并清理阻塞标记。"""
    book = Book("reader", "1", "书")
    document = ChapterDocument(book, Chapter("2", "章"), "甲😀乙", "txt")
    anchor = prepare_document(document.source, "txt").anchor_from_source(2)
    stamp = time() - 30
    cloud: dict[str, int | float] = {
        "chapterUid": 2,
        "chapterOffset": 0,
        "updateTime": stamp - 60,
        "progress": 17,
    }
    reject_next = True
    writes: list[dict[str, object]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """首次写回拒绝以触发 block_sync，后续放行并验证 manual 带时长重试。"""
        nonlocal reject_next
        if request.url.path == "/api/agent/gateway":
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
        if reject_next:
            reject_next = False
            return httpx.Response(200, json={"succ": 0})
        cloud.update(chapterOffset=int(body["co"]), updateTime=time())
        return httpx.Response(200, json={"succ": 1})

    provider = WereadProvider(
        Credentials(vid="reader", skey="test", api_key="key"), httpx.MockTransport(respond)
    )
    store = ProgressStore(tmp_path / "progress.sqlite3")
    sync = PositionSync(provider, store, book)
    sync.record(document, anchor, updated_at=stamp)

    # 1. 先由位置同步触发明确拒绝，写入 block_sync 标记
    await sync.sync()
    assert len(writes) == 1
    pending = store.pending_position("reader", "1")
    assert pending is not None and store.sync_blocked(pending)

    # 2. 自动模式（manual=False）命中拒绝阻塞：不发网络写回、直接转为本地保留且不触发在线桶滚回
    rolled_back: list[float] = []
    store.time_checkpoint(
        "s1", TimeInterval("iv-auto", "reader", "1", "2", 25.0, json.dumps(asdict(anchor)))
    )
    auto_outcome = await sync.settle_time(
        "iv-auto", lambda: True, manual=False, on_rollback=rolled_back.append
    )
    assert auto_outcome.time_status == "local"
    assert auto_outcome.notice_level == "warning"
    assert "本地保留" in auto_outcome.status
    assert len(writes) == 1
    assert rolled_back == []
    assert (
        next(i for i in store.time_intervals("reader", "1") if i.interval_id == "iv-auto").status
        == "local"
    )

    # 3. 手动模式（manual=True）越过阻塞标记，成功携带 25s 提交核实位置并清理陈旧阻塞标记
    store.time_checkpoint(
        "s1", TimeInterval("iv-manual", "reader", "1", "2", 25.0, json.dumps(asdict(anchor)))
    )
    manual_outcome = await sync.settle_time(
        "iv-manual", lambda: True, manual=True, on_rollback=rolled_back.append
    )
    assert manual_outcome.time_status == "accepted"
    assert len(writes) == 2
    assert writes[1]["rt"] == 25 and writes[1]["co"] == 3
    assert manual_outcome.status == "同步成功"
    assert store.pending_position("reader", "1") is None
    assert store.sync_blocked(pending) is False
    assert (
        next(i for i in store.time_intervals("reader", "1") if i.interval_id == "iv-manual").status
        == "accepted"
    )
    await provider.aclose()


async def test_time_sync_2054_retry_rebinds_to_new_chapter_on_switch(tmp_path: Path) -> None:
    """首次时长写回遇 -2054 后刷新上下文期间用户切章，重试自动改绑新章上下文与位置并更新区间元数据。"""
    from weread_cli.weread.chapter_protocol import encode_id

    book = Book("reader", "1", "书")
    doc2 = ChapterDocument(book, Chapter("2", "二章"), "甲😀乙", "txt")
    doc3 = ChapterDocument(book, Chapter("3", "三章"), "丙丁戊", "txt")
    anchor2 = prepare_document(doc2.source, "txt").anchor_from_source(2)
    anchor3 = prepare_document(doc3.source, "txt").anchor_from_source(1)
    stamp = time() - 30
    cloud: dict[str, int | float] = {
        "chapterUid": 2,
        "chapterOffset": 0,
        "updateTime": stamp - 60,
        "progress": 20,
    }
    writes: list[dict[str, object]] = []
    switched_on_refresh = False
    get_count = 0

    def respond(request: httpx.Request) -> httpx.Response:
        """首次写回返回 -2054，第二次 GET（刷新上下文）期间切到第 3 章，随后校验新章重试成功。"""
        nonlocal switched_on_refresh, get_count
        if request.url.path == "/api/agent/gateway":
            return httpx.Response(200, json={"bookId": "1", "book": cloud})
        if request.url.path == "/api/skills/apikeyGet":
            return httpx.Response(200, json={"apikey": "key"})
        if request.url.path == "/web/login/renewal":
            return httpx.Response(200, json={"succ": 1})
        if request.method == "GET":
            get_count += 1
            if get_count == 2 and not switched_on_refresh:
                switched_on_refresh = True
                sync.record(doc3, anchor3, updated_at=stamp + 15)
            is_ch3 = request.url.path.endswith("k" + encode_id("3"))
            uid = 3 if is_ch3 else 2
            idx = 2 if is_ch3 else 1
            state = {
                "reader": {
                    "psvts": f"state-{uid}-{get_count}",
                    "bookInfo": {"bookId": "1", "version": 3},
                    "currentChapter": {"chapterUid": uid, "chapterIdx": idx},
                    "token": f"token-{uid}-{get_count}",
                }
            }
            return httpx.Response(
                200, text=f"<script>window.__INITIAL_STATE__={json.dumps(state)};</script>"
            )
        body = json.loads(request.content)
        writes.append(body)
        if len(writes) == 1:
            return httpx.Response(200, json={"errCode": -2054})
        uid_written = 3 if body["c"] == encode_id("3") else 2
        cloud.update(chapterUid=uid_written, chapterOffset=int(body["co"]), updateTime=time())
        return httpx.Response(200, json={"succ": 1})

    provider = WereadProvider(
        Credentials(vid="reader", skey="test", api_key="key"), httpx.MockTransport(respond)
    )
    store = ProgressStore(tmp_path / "progress.sqlite3")
    sync = PositionSync(provider, store, book)
    sync.record(doc2, anchor2, updated_at=stamp)
    store.time_checkpoint(
        "s1", TimeInterval("iv-rebind", "reader", "1", "2", 60.0, json.dumps(asdict(anchor2)))
    )
    assert (await sync.settle_time("iv-rebind", lambda: True)).time_status == "accepted"
    assert len(writes) == 2
    assert writes[0]["c"] == encode_id("2")
    assert writes[1]["c"] == encode_id("3") and writes[1]["ci"] == 2 and writes[1]["co"] == 1
    assert writes[1]["rt"] == 60
    rec = next(i for i in store.time_intervals("reader", "1") if i.interval_id == "iv-rebind")
    assert rec.status == "accepted"
    assert rec.chapter_uid == "3"
    assert rec.anchor == json.dumps(asdict(anchor3))
    await provider.aclose()


async def test_time_sync_isolates_on_adopt_remote_and_distinguishes_cancel_before_vs_after_intent(
    tmp_path: Path,
) -> None:
    """采用较新云端位置时隔离旧区间为 local；进入写入意图前取消可滚回，进入意图后取消严格记 unknown。"""
    book = Book("reader", "1", "书")
    document = ChapterDocument(book, Chapter("2", "章"), "甲😀乙丙", "txt", verified_online=True)
    prepared = prepare_document(document.source, "txt")
    anchor_local = prepared.anchor_from_source(1)
    stamp = time() - 60
    cloud: dict[str, int | float] = {
        "chapterUid": 2,
        "chapterOffset": 3,
        "updateTime": stamp + 30,
        "progress": 20,
    }
    mode = "adopt_remote"

    def respond(request: httpx.Request) -> httpx.Response:
        """按 mode 模拟云端较新、准备期取消或发包后取消。"""
        if request.url.path == "/api/agent/gateway":
            return httpx.Response(200, json={"bookId": "1", "book": cloud})
        if request.url.path == "/api/skills/apikeyGet":
            return httpx.Response(200, json={"apikey": "key"})
        if request.url.path == "/web/login/renewal":
            return httpx.Response(200, json={"succ": 1})
        if request.method == "GET":
            if mode == "cancel_before_intent":
                raise asyncio.CancelledError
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
        if mode == "cancel_after_intent":
            raise asyncio.CancelledError
        return httpx.Response(200, json={"succ": 1})

    provider = WereadProvider(
        Credentials(vid="reader", skey="test", api_key="key"), httpx.MockTransport(respond)
    )
    store = ProgressStore(tmp_path / "progress.sqlite3")
    sync = PositionSync(provider, store, book)
    sync.record(document, anchor_local, updated_at=stamp)
    rolled_back: list[float] = []

    # 1. 云端更晚触发 adopt_remote -> 旧区间隔离为 local，不滚回新云端阅读会话
    store.time_checkpoint(
        "s1", TimeInterval("iv-remote", "reader", "1", "2", 60.0, json.dumps(asdict(anchor_local)))
    )
    remote_outcome = await sync.settle_time(
        "iv-remote", lambda: True, on_rollback=rolled_back.append
    )
    assert remote_outcome.time_status == "local"
    assert remote_outcome.remote is not None
    assert rolled_back == []
    assert (
        next(i for i in store.time_intervals("reader", "1") if i.interval_id == "iv-remote").status
        == "local"
    )

    # 2. 进入写入意图前取消且仍在阅读 -> 清理临时 current 记录并滚回 60s
    mode = "cancel_before_intent"
    cloud.update(updateTime=stamp - 30)
    sync.record(document, anchor_local, updated_at=stamp + 40)
    store.time_checkpoint(
        "s1",
        TimeInterval("iv-cancel-pre", "reader", "1", "2", 60.0, json.dumps(asdict(anchor_local))),
    )
    with pytest.raises(asyncio.CancelledError):
        await sync.settle_time("iv-cancel-pre", lambda: True, on_rollback=rolled_back.append)
    assert rolled_back == [60.0]
    assert all(i.interval_id != "iv-cancel-pre" for i in store.time_intervals("reader", "1"))

    # 3. 进入写入意图后取消 -> 绝不滚回，严格记为 unknown
    rolled_back.clear()
    mode = "cancel_after_intent"
    store.time_checkpoint(
        "s1",
        TimeInterval("iv-cancel-post", "reader", "1", "2", 60.0, json.dumps(asdict(anchor_local))),
    )
    with pytest.raises(asyncio.CancelledError):
        await sync.settle_time("iv-cancel-post", lambda: True, on_rollback=rolled_back.append)
    assert rolled_back == []
    assert (
        next(
            i for i in store.time_intervals("reader", "1") if i.interval_id == "iv-cancel-post"
        ).status
        == "unknown"
    )
    await provider.aclose()


async def test_unified_sync_has_no_mutable_fields_no_time_sync_module_and_reads_interval_under_lock(
    tmp_path: Path,
) -> None:
    """外部 time_sync 已删除，PositionSync 不暴露共享可变结果字段，并发 settle_time 持锁后读区间避免陈旧快照。"""
    import importlib.util
    from dataclasses import FrozenInstanceError

    assert importlib.util.find_spec("weread_cli.sync.time_sync") is None

    book = Book("reader", "1", "书")
    document = ChapterDocument(book, Chapter("2", "章"), "甲😀乙丙", "txt", verified_online=True)
    anchor = prepare_document(document.source, "txt").anchor_from_source(2)
    stamp = time() - 30
    cloud: dict[str, int | float] = {
        "chapterUid": 2,
        "chapterOffset": 0,
        "updateTime": stamp - 60,
        "progress": 17,
    }
    first_entered = asyncio.Event()
    release_first = asyncio.Event()
    writes = 0

    async def respond(request: httpx.Request) -> httpx.Response:
        """首次网关请求挂起，验证第二个并发 settle_time 持锁后再读账本直接 skipped。"""
        nonlocal writes
        if request.url.path == "/api/agent/gateway":
            if not first_entered.is_set():
                first_entered.set()
                await release_first.wait()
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
        writes += 1
        body = json.loads(request.content)
        cloud.update(chapterOffset=int(body["co"]), updateTime=time())
        return httpx.Response(200, json={"succ": 1})

    provider = WereadProvider(
        Credentials(vid="reader", skey="test", api_key="key"), httpx.MockTransport(respond)
    )
    store = ProgressStore(tmp_path / "progress.sqlite3")
    sync = PositionSync(provider, store, book)
    for forbidden in ("status", "notice_level", "remote", "authentication_expired", "key_expired"):
        assert not hasattr(sync, forbidden)

    sync.record(document, anchor, updated_at=stamp)
    store.time_checkpoint(
        "s1", TimeInterval("iv-lock", "reader", "1", "2", 60.0, json.dumps(asdict(anchor)))
    )
    first_task = asyncio.create_task(sync.settle_time("iv-lock", lambda: True))
    await asyncio.wait_for(first_entered.wait(), 3)
    second_task = asyncio.create_task(sync.settle_time("iv-lock", lambda: True))
    await asyncio.sleep(0)
    release_first.set()
    first_outcome, second_outcome = await asyncio.gather(first_task, second_task)

    assert first_outcome.time_status == "accepted"
    assert first_outcome.status == "同步成功"
    assert second_outcome.time_status == "skipped"
    assert writes == 1
    with pytest.raises(FrozenInstanceError):
        first_outcome.status = "tampered"  # type: ignore[misc]
    await provider.aclose()


async def test_time_sync_concurrent_record_does_not_overwrite_rollback_unverified_or_adopt_outcome(
    tmp_path: Path,
) -> None:
    """在途时长结算等待网络期间并发翻页 record，不会覆写本轮滚回提示、位置未核实告警或云端采用结果。"""
    book = Book("reader", "1", "书")
    document = ChapterDocument(book, Chapter("2", "章"), "甲😀乙丙丁", "txt", verified_online=True)
    prepared = prepare_document(document.source, "txt")
    anchor1 = prepared.anchor_from_source(1)
    anchor2 = prepared.anchor_from_source(2)
    anchor3 = prepared.anchor_from_source(3)
    stamp = time() - 120
    cloud: dict[str, int | float] = {
        "chapterUid": 2,
        "chapterOffset": 0,
        "updateTime": stamp - 30,
        "progress": 17,
    }
    mode = "rollback"
    writes = 0

    def respond(request: httpx.Request) -> httpx.Response:
        """按 mode 在网络边界并发触发 sync.record，模拟阅读中翻页与在途同步交错。"""
        nonlocal writes
        if request.url.path == "/api/agent/gateway":
            if mode == "rollback":
                sync.record(document, anchor2, updated_at=stamp + 10)
                raise httpx.ConnectError("offline", request=request)
            if mode == "unverified_readback" and writes > 0:
                sync.record(document, anchor3, updated_at=stamp + 20)
                raise httpx.ConnectError("readback-lost", request=request)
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
        writes += 1
        return httpx.Response(200, json={"succ": 1})

    provider = WereadProvider(
        Credentials(vid="reader", skey="test", api_key="key"), httpx.MockTransport(respond)
    )
    store = ProgressStore(tmp_path / "progress.sqlite3")
    sync = PositionSync(provider, store, book)
    sync.record(document, anchor1, updated_at=stamp)

    # 1. 发送前网络失败期间并发翻页 -> 仍保留滚回终态与滚回提示文案
    rolled_back: list[float] = []
    store.time_checkpoint(
        "s1", TimeInterval("iv-rb", "reader", "1", "2", 60.0, json.dumps(asdict(anchor1)))
    )
    rb_outcome = await sync.settle_time("iv-rb", lambda: True, on_rollback=rolled_back.append)
    assert rolled_back == [60.0]
    assert rb_outcome.time_status == "rolled_back"
    assert rb_outcome.notice_level == "warning"
    assert "滚回" in rb_outcome.status

    # 2. 时长已接收但写后读回期间并发翻页且读回失败 -> 仍保留位置未核实告警与已接收提示
    mode = "unverified_readback"
    store.time_checkpoint(
        "s1", TimeInterval("iv-unv", "reader", "1", "2", 60.0, json.dumps(asdict(anchor2)))
    )
    unv_outcome = await sync.settle_time("iv-unv", lambda: True)
    assert unv_outcome.time_status == "accepted"
    assert unv_outcome.notice_level == "warning"
    assert "时长报告已接收" in unv_outcome.status
    assert "未核实" in unv_outcome.status

    # 3. 较新云端位置（"丙"，UTF-16 偏移 4，与本地 anchor2 的 "乙" 偏移 3 不同）胜出后随后翻页 -> 返回值仍不可变地携带采用的云端进度与提示
    mode = "adopt"
    cloud.update(chapterOffset=4, updateTime=stamp + 60)
    # 清理上一轮未核实的写后意图以进入正常比较分支
    attempt = store.pending_position("reader", "1", attempt=True)
    if attempt is not None:
        store.finish_attempt(attempt)
    sync.record(document, anchor2, updated_at=stamp + 30)
    store.time_checkpoint(
        "s1", TimeInterval("iv-adopt", "reader", "1", "2", 60.0, json.dumps(asdict(anchor2)))
    )
    adopt_outcome = await sync.settle_time("iv-adopt", lambda: True)
    sync.record(document, anchor3, updated_at=stamp + 70)
    assert adopt_outcome.remote is not None
    assert adopt_outcome.remote.chapter_offset == 4
    assert adopt_outcome.status == "已采用较新云端位置"
    assert adopt_outcome.notice_level == "information"
    assert adopt_outcome.time_status == "local"
    await provider.aclose()


@pytest.mark.parametrize("status_code", [401, 403])
async def test_time_sync_marks_web_session_expired_on_http_401_and_403(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    status_code: int,
) -> None:
    """时长结算阶段遇 HTTP 401/403（无论来自写回拒绝还是 HTTPStatusError）均正确标记网页会话失效且不滚回。"""
    book = Book("reader", "1", "书")
    document = ChapterDocument(book, Chapter("2", "章"), "甲😀乙", "txt", verified_online=True)
    anchor = prepare_document(document.source, "txt").anchor_from_source(2)
    stamp = time() - 30
    cloud: dict[str, int | float] = {
        "chapterUid": 2,
        "chapterOffset": 0,
        "updateTime": stamp - 60,
        "progress": 17,
    }

    fail_renewal = True

    def respond(request: httpx.Request) -> httpx.Response:
        """按 fail_renewal 分别覆盖续期 401/403 与写回持续 401/403 两条真实 HTTP 接缝。"""
        if request.url.path == "/api/agent/gateway":
            return httpx.Response(200, json={"bookId": "1", "book": cloud})
        if request.url.path == "/api/skills/apikeyGet":
            return httpx.Response(200, json={"apikey": "key"})
        if request.url.path == "/web/login/renewal":
            return httpx.Response(status_code if fail_renewal else 200, json={"succ": 1})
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
        return httpx.Response(status_code)

    provider = WereadProvider(
        Credentials(vid="reader", skey="test", api_key="key"), httpx.MockTransport(respond)
    )
    store = ProgressStore(tmp_path / "progress.sqlite3")
    sync = PositionSync(provider, store, book)
    sync.record(document, anchor, updated_at=stamp)

    # 1. 续期接口返回 HTTP 401/403 -> authentication_expired=True，不滚回
    rolled_back: list[float] = []
    store.time_checkpoint(
        "s1", TimeInterval("iv-renew-auth", "reader", "1", "2", 60.0, json.dumps(asdict(anchor)))
    )
    renew_outcome = await sync.settle_time(
        "iv-renew-auth", lambda: True, on_rollback=rolled_back.append
    )
    assert renew_outcome.authentication_expired is True
    assert renew_outcome.key_expired is False
    assert renew_outcome.notice_level == "error"
    assert renew_outcome.time_status == "local"
    assert "登录已失效" in renew_outcome.status
    assert rolled_back == []

    # 2. 写回持续返回 HTTP 401/403（重试续期后仍 401/403）-> authentication_expired=True，不滚回
    fail_renewal = False
    store.time_checkpoint(
        "s1", TimeInterval("iv-write-auth", "reader", "1", "2", 60.0, json.dumps(asdict(anchor)))
    )
    write_outcome = await sync.settle_time(
        "iv-write-auth", lambda: True, on_rollback=rolled_back.append
    )
    assert write_outcome.authentication_expired is True
    assert write_outcome.key_expired is False
    assert write_outcome.notice_level == "error"
    assert write_outcome.time_status == "local"
    assert "登录已失效" in write_outcome.status
    assert rolled_back == []

    # 3. 兜底验证：未预先转换的 httpx.HTTPStatusError(401/403) 抵达共用异常分类时同样标记网页会话失效
    async def raise_http_auth_error(*_args: object, **_kwargs: object) -> None:
        req = httpx.Request("GET", "https://weread.qq.com/web/getConfig")
        resp = httpx.Response(status_code, request=req)
        raise httpx.HTTPStatusError("auth failed", request=req, response=resp)

    monkeypatch.setattr(provider, "get_cloud_progress", raise_http_auth_error)
    store.time_checkpoint(
        "s1", TimeInterval("iv-http-auth", "reader", "1", "2", 60.0, json.dumps(asdict(anchor)))
    )
    http_outcome = await sync.settle_time(
        "iv-http-auth", lambda: True, manual=True, on_rollback=rolled_back.append
    )
    assert http_outcome.authentication_expired is True
    assert http_outcome.key_expired is False
    assert http_outcome.notice_level == "error"
    assert http_outcome.time_status == "local"
    assert "登录已失效" in http_outcome.status
    assert rolled_back == []
    await provider.aclose()


async def test_response_account_mismatch_expires_web_session_on_write_and_keeps_readonly_compat(
    tmp_path: Path,
) -> None:
    """写回响应下发跨账号 wr_vid 时穿透写回边界并标记网页会话失效，只读链路保持原 ChapterUnavailable 兼容。"""
    from weread_cli.weread.web_reader import ChapterUnavailable

    book = Book("reader", "1", "书")
    chapter = Chapter("2", "章")
    document = ChapterDocument(book, chapter, "甲😀乙", "txt", verified_online=True)
    anchor = prepare_document(document.source, "txt").anchor_from_source(2)
    stamp = time() - 30
    cloud: dict[str, int | float] = {
        "chapterUid": 2,
        "chapterOffset": 0,
        "updateTime": stamp - 60,
        "progress": 17,
    }
    mismatch_target = "write"

    def respond(request: httpx.Request) -> httpx.Response:
        """按 mismatch_target 在写回响应或只读章节响应中注入跨账号 wr_vid Cookie。"""
        if request.url.path == "/api/agent/gateway":
            return httpx.Response(200, json={"bookId": "1", "book": cloud})
        if request.url.path == "/api/skills/apikeyGet":
            return httpx.Response(200, json={"apikey": "key"})
        if request.url.path == "/web/login/renewal":
            return httpx.Response(200, json={"succ": 1})
        if request.method == "GET":
            headers = (
                {"Set-Cookie": "wr_vid=other-account; Domain=.weread.qq.com; Path=/"}
                if mismatch_target == "readonly"
                else {}
            )
            state = {
                "reader": {
                    "psvts": "state-1",
                    "bookInfo": {"bookId": "1", "version": 3},
                    "currentChapter": {"chapterUid": 2, "chapterIdx": 1},
                    "token": "token-1",
                }
            }
            return httpx.Response(
                200,
                text=f"<script>window.__INITIAL_STATE__={json.dumps(state)};</script>",
                headers=headers,
            )
        return httpx.Response(
            200,
            json={"succ": 1},
            headers={"Set-Cookie": "wr_vid=other-account; Domain=.weread.qq.com; Path=/"},
        )

    provider = WereadProvider(
        Credentials(vid="reader", skey="test", api_key="key"), httpx.MockTransport(respond)
    )
    store = ProgressStore(tmp_path / "progress.sqlite3")
    sync = PositionSync(provider, store, book)
    sync.record(document, anchor, updated_at=stamp)

    # 1. 时长写回响应返回跨账号 wr_vid -> 标记网页会话失效，不降级成普通待确认，也不滚回
    rolled_back: list[float] = []
    store.time_checkpoint(
        "s1", TimeInterval("iv-mismatch", "reader", "1", "2", 60.0, json.dumps(asdict(anchor)))
    )
    time_outcome = await sync.settle_time(
        "iv-mismatch", lambda: True, on_rollback=rolled_back.append
    )
    assert time_outcome.authentication_expired is True
    assert time_outcome.notice_level == "error"
    assert "登录已失效" in time_outcome.status
    assert time_outcome.time_status == "unknown"
    assert rolled_back == []

    # 2. 纯位置同步写回响应返回跨账号 wr_vid -> 同样标记网页会话失效
    store2 = ProgressStore(tmp_path / "progress2.sqlite3")
    sync2 = PositionSync(provider, store2, book)
    sync2.record(document, anchor, updated_at=stamp)
    pos_outcome = await sync2.sync()
    assert pos_outcome.authentication_expired is True
    assert pos_outcome.notice_level == "error"
    assert "登录已失效" in pos_outcome.status

    # 3. 只读链路遇跨账号 wr_vid -> 保持原 ChapterUnavailable 异常处理兼容
    mismatch_target = "readonly"
    with pytest.raises(ChapterUnavailable):
        await provider.get_chapter(book, chapter)
    await provider.aclose()


async def test_time_sync_http_429_rolls_back_without_blocking(tmp_path: Path) -> None:
    """写回遇 HTTP 429 归类为未发送：撤销意图、触发无损滚回、不写拒绝阻塞，后续自动重试可成功。"""
    book = Book("reader", "1", "书")
    document = ChapterDocument(book, Chapter("2", "章"), "甲😀乙", "txt", verified_online=True)
    anchor = prepare_document(document.source, "txt").anchor_from_source(2)
    stamp = time() - 30
    cloud: dict[str, int | float] = {
        "chapterUid": 2,
        "chapterOffset": 0,
        "updateTime": stamp - 60,
        "progress": 17,
    }
    rate_limit = True
    writes = 0

    def respond(request: httpx.Request) -> httpx.Response:
        """按 rate_limit 决定写回接口返回 HTTP 429 还是成功回执。"""
        nonlocal writes
        if request.url.path == "/api/agent/gateway":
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
        writes += 1
        if rate_limit:
            return httpx.Response(429, json={"errMsg": "too many requests"})
        body = json.loads(request.content)
        cloud.update(chapterOffset=int(body["co"]), updateTime=time())
        return httpx.Response(200, json={"succ": 1})

    provider = WereadProvider(
        Credentials(vid="reader", skey="test", api_key="key"), httpx.MockTransport(respond)
    )
    store = ProgressStore(tmp_path / "progress.sqlite3")
    sync = PositionSync(provider, store, book)
    sync.record(document, anchor, updated_at=stamp)
    pending = store.pending_position("reader", "1")
    assert pending is not None

    # 1. 时长写回遇 HTTP 429 -> 撤回意图并无损滚回 60s，绝不写入拒绝阻塞标记
    rolled_back: list[float] = []
    store.time_checkpoint(
        "s1", TimeInterval("iv-429", "reader", "1", "2", 60.0, json.dumps(asdict(anchor)))
    )
    outcome = await sync.settle_time("iv-429", lambda: True, on_rollback=rolled_back.append)
    assert outcome.time_status == "rolled_back"
    assert rolled_back == [60.0]
    assert store.time_intervals("reader", "1") == []
    assert store.pending_position("reader", "1", attempt=True) is None
    assert store.sync_blocked(pending) is False

    # 2. 纯位置同步遇 HTTP 429 同样不写拒绝阻塞标记，且限流解除后自动同步即可成功
    pos_429 = await sync.sync()
    assert "未发送" in pos_429.status
    assert store.pending_position("reader", "1", attempt=True) is None
    assert store.sync_blocked(pending) is False

    rate_limit = False
    store.time_checkpoint(
        "s1", TimeInterval("iv-ok", "reader", "1", "2", 60.0, json.dumps(asdict(anchor)))
    )
    recovered = await sync.settle_time("iv-ok", lambda: True, on_rollback=rolled_back.append)
    assert recovered.time_status == "accepted"
    assert recovered.status == "同步成功"
    assert writes == 3
    await provider.aclose()


async def test_write_http_3xx_retries_once_after_renewal_and_expires_on_second_3xx(
    tmp_path: Path,
) -> None:
    """写回遇 HTTP 3xx 触发单次续期重试；再次 3xx 或续期本身 3xx 则标记网页会话失效且不滚回。"""
    book = Book("reader", "1", "书")
    document = ChapterDocument(book, Chapter("2", "章"), "甲😀乙丙丁", "txt", verified_online=True)
    prepared = prepare_document(document.source, "txt")
    stamp = time() - 30
    cloud: dict[str, int | float] = {
        "chapterUid": 2,
        "chapterOffset": 0,
        "updateTime": stamp - 60,
        "progress": 17,
    }
    mode = "ok"
    paths: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """按 mode 控制正常写回、单次 302、持续 302 与续期 302 场景。"""
        nonlocal mode
        if request.url.path == "/api/agent/gateway":
            return httpx.Response(200, json={"bookId": "1", "book": cloud})
        paths.append(request.url.path)
        if request.url.path == "/api/skills/apikeyGet":
            return httpx.Response(200, json={"apikey": "key"})
        if request.url.path == "/web/login/renewal":
            if mode == "renewal-302":
                return httpx.Response(302, headers={"Location": "https://weread.qq.com/login"})
            return httpx.Response(200, json={"succ": 1})
        if request.method == "GET":
            state = {
                "reader": {
                    "psvts": f"state-{len(paths)}",
                    "bookInfo": {"bookId": "1", "version": 3},
                    "currentChapter": {"chapterUid": 2, "chapterIdx": 1},
                    "token": "token-1",
                }
            }
            return httpx.Response(
                200, text=f"<script>window.__INITIAL_STATE__={json.dumps(state)};</script>"
            )
        if mode == "302-once":
            mode = "ok"
            return httpx.Response(302, headers={"Location": "https://weread.qq.com/login"})
        if mode in ("always-302", "renewal-302"):
            return httpx.Response(302, headers={"Location": "https://weread.qq.com/login"})
        body = json.loads(request.content)
        cloud.update(chapterOffset=int(body["co"]), updateTime=time())
        return httpx.Response(200, json={"succ": 1})

    provider = WereadProvider(
        Credentials(vid="reader", skey="test", api_key="key"), httpx.MockTransport(respond)
    )
    store = ProgressStore(tmp_path / "progress.sqlite3")
    sync = PositionSync(provider, store, book)

    # 先完成一次写回进入 10 分钟保鲜窗口
    sync.record(document, prepared.anchor_from_source(1), updated_at=stamp)
    assert (await sync.sync()).status == "同步成功"

    # 1. 窗口内写回遇单次 302 -> 触发一次受控续期并重试成功
    paths.clear()
    mode = "302-once"
    sync.record(document, prepared.anchor_from_source(2), updated_at=stamp + 5)
    recovered = await sync.sync()
    assert recovered.status == "同步成功"
    assert recovered.authentication_expired is False
    assert paths.count("/web/login/renewal") == 1
    assert paths.count("/web/book/read") == 2

    # 2. 窗口内写回持续 302 -> 续期重试一次仍 302 后标记网页会话失效、清理 attempt 且不滚回
    paths.clear()
    mode = "always-302"
    rolled_back: list[float] = []
    anchor3 = prepared.anchor_from_source(3)
    sync.record(document, anchor3, updated_at=stamp + 10)
    store.time_checkpoint(
        "s1", TimeInterval("iv-302", "reader", "1", "2", 60.0, json.dumps(asdict(anchor3)))
    )
    expired = await sync.settle_time("iv-302", lambda: True, on_rollback=rolled_back.append)
    assert expired.authentication_expired is True
    assert expired.notice_level == "error"
    assert expired.time_status == "local"
    assert rolled_back == []
    assert paths.count("/web/login/renewal") == 1
    assert paths.count("/web/book/read") == 2
    assert store.pending_position("reader", "1", attempt=True) is None

    # 3. 续期接口本身返回 302 -> 直接标记网页会话失效且不滚回
    provider2 = WereadProvider(
        Credentials(vid="reader", skey="test", api_key="key"), httpx.MockTransport(respond)
    )
    sync2 = PositionSync(provider2, store, book)
    mode = "renewal-302"
    sync2.record(document, prepared.anchor_from_source(4), updated_at=stamp + 15)
    store.time_checkpoint(
        "s1", TimeInterval("iv-ren-302", "reader", "1", "2", 60.0, json.dumps(asdict(anchor3)))
    )
    ren_expired = await sync2.settle_time(
        "iv-ren-302", lambda: True, manual=True, on_rollback=rolled_back.append
    )
    assert ren_expired.authentication_expired is True
    assert ren_expired.notice_level == "error"
    assert ren_expired.time_status == "local"
    assert rolled_back == []
    await provider.aclose()
    await provider2.aclose()


async def test_no_pending_consecutive_pure_time_sync_blocked_falls_back_to_local_without_server_hit(
    tmp_path: Path,
) -> None:
    """无待同步位置时连续两次纯时长同步命中同一被拒位置，第二次受阻塞不重打服务端且直接转本地保留。"""
    import sqlite3

    from weread_cli.sync.models import PendingPosition

    book = Book("reader", "1", "书")
    document = ChapterDocument(book, Chapter("2", "章"), "甲😀乙丙", "txt")
    anchor = prepare_document(document.source, "txt").anchor_from_source(2)
    stamp = time() - 30
    cloud: dict[str, int | float] = {
        "chapterUid": 2,
        "chapterOffset": 3,
        "updateTime": stamp - 60,
        "progress": 17,
    }
    requests: list[str] = []
    writes: list[dict[str, object]] = []
    reject_writes = True

    def respond(request: httpx.Request) -> httpx.Response:
        """记录所有出站请求，前段拒绝纯时长写回以触发按位置指纹阻塞。"""
        requests.append(f"{request.method} {request.url.path}")
        if request.url.path == "/api/agent/gateway":
            body = json.loads(request.content)
            if body.get("action") == "get_book_chapters":
                return httpx.Response(
                    200,
                    json={"data": [{"updated": [{"chapterUid": 2, "title": "章"}]}]},
                )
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
        if reject_writes:
            return httpx.Response(200, json={"succ": 0})
        cloud.update(chapterOffset=int(body["co"]), updateTime=time())
        return httpx.Response(200, json={"succ": 1})

    provider = WereadProvider(
        Credentials(vid="reader", skey="test", api_key="key"), httpx.MockTransport(respond)
    )
    db_path = tmp_path / "progress.sqlite3"
    store = ProgressStore(db_path)
    # 仅保留本地阅读记录（无 pending），模拟位置已同步后的纯时长同步场景。
    saved = store.save(document, anchor, updated_at=stamp)
    assert store.pending_position("reader", "1") is None
    sync = PositionSync(provider, store, book)
    sync.attach(document)

    # 1. 首次纯时长同步命中服务端拒绝 -> 区间转本地保留并写入位置指纹阻塞。
    rolled_back: list[float] = []
    store.time_checkpoint(
        "s1", TimeInterval("iv-1", "reader", "1", "2", 60.0, json.dumps(asdict(anchor)))
    )
    first = await sync.settle_time("iv-1", lambda: True, on_rollback=rolled_back.append)
    assert first.time_status == "local"
    assert len(writes) == 1
    assert rolled_back == []

    # 2. 第二次纯时长同步更换了随机 interval_id（仍无 pending）-> 直接命中阻塞，零网络请求且不滚回。
    requests.clear()
    store.time_checkpoint(
        "s1", TimeInterval("iv-2", "reader", "1", "2", 60.0, json.dumps(asdict(anchor)))
    )
    second = await sync.settle_time("iv-2", lambda: True, on_rollback=rolled_back.append)
    assert second.time_status == "local"
    assert second.notice_level == "warning"
    assert "本地保留" in second.status
    assert requests == []
    assert len(writes) == 1
    assert rolled_back == []
    assert (
        next(i for i in store.time_intervals("reader", "1") if i.interval_id == "iv-2").status
        == "local"
    )

    # 3. 模拟本地旧库中遗留的旧格式 PendingPosition.encode() 阻塞记录 -> 自动纯时长同步同样受阻塞不重打服务端。
    legacy_payload = PendingPosition("legacy-interval-id", saved, 3).encode()
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE position_sync SET payload=? WHERE account_id=? AND book_id=? AND kind='blocked'",
            (legacy_payload, "reader", "1"),
        )
        conn.commit()
    requests.clear()
    store.time_checkpoint(
        "s1", TimeInterval("iv-legacy", "reader", "1", "2", 60.0, json.dumps(asdict(anchor)))
    )
    legacy_outcome = await sync.settle_time(
        "iv-legacy", lambda: True, on_rollback=rolled_back.append
    )
    assert legacy_outcome.time_status == "local"
    assert legacy_outcome.notice_level == "warning"
    assert requests == []
    assert len(writes) == 1
    assert rolled_back == []
    assert (
        next(i for i in store.time_intervals("reader", "1") if i.interval_id == "iv-legacy").status
        == "local"
    )

    # 3b. 新建未附着正文的 PositionSync（无内存正文缓存）重算源偏移后同样受阻塞，绝不重发 /web/book/read。
    class ChapterStubProvider(WereadProvider):
        """在无本地正文缓存时提供受控在线目录与章节核实。"""

        async def get_chapters(self, target_book: Book) -> list[Chapter]:
            """返回包含当前章节的目录。"""
            return [document.chapter]

        async def get_chapter(
            self, target_book: Book, target_chapter: Chapter, *, prefer_cache: bool = False
        ) -> ChapterDocument:
            """返回带在线核实标记的测试正文。"""
            return document

    fresh_provider = ChapterStubProvider(
        Credentials(vid="reader", skey="test", api_key="key"), httpx.MockTransport(respond)
    )
    fresh_sync = PositionSync(fresh_provider, store, book)
    store.time_checkpoint(
        "s1", TimeInterval("iv-fresh", "reader", "1", "2", 60.0, json.dumps(asdict(anchor)))
    )
    fresh_outcome = await fresh_sync.settle_time(
        "iv-fresh", lambda: True, on_rollback=rolled_back.append
    )
    assert fresh_outcome.time_status == "local"
    assert fresh_outcome.notice_level == "warning"
    assert len(writes) == 1
    assert rolled_back == []
    await fresh_provider.aclose()

    # 4. 手动按 s（manual=True）越过同页阻塞并核实成功后，清理阻塞，后续自动纯时长同步恢复在线上报。
    reject_writes = False
    store.time_checkpoint(
        "s1", TimeInterval("iv-manual", "reader", "1", "2", 30.0, json.dumps(asdict(anchor)))
    )
    manual_outcome = await sync.settle_time(
        "iv-manual", lambda: True, manual=True, on_rollback=rolled_back.append
    )
    assert manual_outcome.time_status == "accepted"
    assert len(writes) == 2

    store.time_checkpoint(
        "s1", TimeInterval("iv-resumed", "reader", "1", "2", 60.0, json.dumps(asdict(anchor)))
    )
    resumed = await sync.settle_time("iv-resumed", lambda: True, on_rollback=rolled_back.append)
    assert resumed.time_status == "accepted"
    assert len(writes) == 3
    await provider.aclose()


@pytest.mark.parametrize(
    "rejection_kind",
    ["http-302", "http-401", "http-403", "err-2012", "token-2054-session-expired"],
)
async def test_auth_rejection_does_not_write_block_and_relogin_auto_sync_succeeds(
    tmp_path: Path,
    rejection_kind: str,
) -> None:
    """HTTP 3xx/401/403 与认证/token 失效拒绝触发会话失效时不写阻塞指纹，重登后同位置自动同步与纯时长同步均成功。"""
    from weread_cli.sync.models import PendingPosition

    book = Book("reader", "1", "书")
    document = ChapterDocument(book, Chapter("2", "章"), "甲😀乙丙", "txt", verified_online=True)
    anchor = prepare_document(document.source, "txt").anchor_from_source(2)
    stamp = time() - 60
    cloud: dict[str, int | float] = {
        "chapterUid": 2,
        "chapterOffset": 0,
        "updateTime": stamp - 120,
        "progress": 17,
    }
    session_expired = True
    token_refresh_hits = 0

    def respond(request: httpx.Request) -> httpx.Response:
        """session_expired 为真时按 rejection_kind 注入认证失效拒绝，重登切换后正常放行写回。"""
        nonlocal token_refresh_hits
        if request.url.path == "/api/agent/gateway":
            return httpx.Response(200, json={"bookId": "1", "book": dict(cloud)})
        if request.url.path == "/api/skills/apikeyGet":
            return httpx.Response(200, json={"apikey": "key"})
        if request.url.path == "/web/login/renewal":
            return httpx.Response(200, json={"succ": 1})
        if request.method == "GET":
            if session_expired and rejection_kind == "token-2054-session-expired":
                token_refresh_hits += 1
                if token_refresh_hits >= 2:
                    return httpx.Response(401)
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
        if session_expired:
            if rejection_kind == "http-302":
                return httpx.Response(302, headers={"Location": "https://weread.qq.com/login"})
            if rejection_kind == "http-401":
                return httpx.Response(401)
            if rejection_kind == "http-403":
                return httpx.Response(403)
            if rejection_kind == "err-2012":
                return httpx.Response(200, json={"errCode": -2012})
            return httpx.Response(200, json={"errCode": -2054})
        body = json.loads(request.content)
        cloud.update(chapterOffset=int(body["co"]), updateTime=time())
        return httpx.Response(200, json={"succ": 1})

    store = ProgressStore(tmp_path / "progress.sqlite3")
    expired_provider = WereadProvider(
        Credentials(vid="reader", skey="old-session", api_key="key"),
        httpx.MockTransport(respond),
    )
    expired_sync = PositionSync(expired_provider, store, book)
    saved = expired_sync.record(document, anchor, updated_at=stamp)
    pending = store.pending_position("reader", "1")
    assert pending is not None

    # 1. 有待同步位置时遇认证失效拒绝 -> 标记会话失效，但绝不写入位置指纹阻塞。
    if rejection_kind == "token-2054-session-expired":
        store.time_checkpoint(
            "s1",
            TimeInterval("iv-exp-1", "reader", "1", "2", 60.0, json.dumps(asdict(anchor))),
        )
        first_expired = await expired_sync.settle_time("iv-exp-1", lambda: True)
        assert first_expired.time_status == "local"
    else:
        first_expired = await expired_sync.sync()
    assert first_expired.authentication_expired is True
    assert first_expired.notice_level == "error"
    assert store.pending_position("reader", "1", attempt=True) is None
    assert store.sync_blocked(pending) is False
    await expired_provider.aclose()

    # 2. 用户重登后（全新会话，不手动按 s）：同位置自动位置同步与后续自动纯时长同步均直接成功。
    session_expired = False
    relogin_provider = WereadProvider(
        Credentials(vid="reader", skey="fresh-session", api_key="key"),
        httpx.MockTransport(respond),
    )
    relogin_sync = PositionSync(relogin_provider, store, book)
    relogin_sync.attach(document)
    auto_pos = await relogin_sync.sync()
    assert auto_pos.status == "同步成功"
    assert auto_pos.authentication_expired is False
    assert store.pending_position("reader", "1") is None

    store.time_checkpoint(
        "s1",
        TimeInterval("iv-relogin-1", "reader", "1", "2", 60.0, json.dumps(asdict(anchor))),
    )
    auto_time = await relogin_sync.settle_time("iv-relogin-1", lambda: True)
    assert auto_time.time_status == "accepted"
    assert auto_time.status == "同步成功"
    await relogin_provider.aclose()

    # 3. 无待同步位置的纯时长同步再遇认证失效拒绝 -> 同样不写阻塞，重登后同位置自动纯时长同步成功。
    session_expired = True
    token_refresh_hits = 0
    expired_provider2 = WereadProvider(
        Credentials(vid="reader", skey="expired-again", api_key="key"),
        httpx.MockTransport(respond),
    )
    expired_sync2 = PositionSync(expired_provider2, store, book)
    expired_sync2.attach(document)
    store.time_checkpoint(
        "s1",
        TimeInterval("iv-exp-pure", "reader", "1", "2", 60.0, json.dumps(asdict(anchor))),
    )
    pure_expired = await expired_sync2.settle_time("iv-exp-pure", lambda: True)
    assert pure_expired.authentication_expired is True
    assert pure_expired.time_status == "local"
    assert store.sync_blocked(PendingPosition("probe", saved, 3)) is False
    await expired_provider2.aclose()

    session_expired = False
    relogin_provider2 = WereadProvider(
        Credentials(vid="reader", skey="fresh-session-2", api_key="key"),
        httpx.MockTransport(respond),
    )
    relogin_sync2 = PositionSync(relogin_provider2, store, book)
    relogin_sync2.attach(document)
    store.time_checkpoint(
        "s1",
        TimeInterval("iv-relogin-pure", "reader", "1", "2", 60.0, json.dumps(asdict(anchor))),
    )
    pure_recovered = await relogin_sync2.settle_time("iv-relogin-pure", lambda: True)
    assert pure_recovered.time_status == "accepted"
    assert pure_recovered.status == "同步成功"
    await relogin_provider2.aclose()


async def test_unread_book_first_time_settlement_writes_with_zero_percentage(
    tmp_path: Path,
) -> None:
    """未读新书（chapterUid=0, progress=0）首次在线时长结算以 pr=0 上报并核实为 accepted。"""
    book = Book("reader", "1", "新书")
    document = ChapterDocument(book, Chapter("2", "第一章"), "甲😀乙", "txt")
    stamp = time() - 30
    cloud: dict[str, int | float] = {
        "chapterUid": 0,
        "chapterOffset": 0,
        "progress": 0,
        "isStartReading": 0,
        "updateTime": 0,
    }
    writes: list[dict[str, object]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/agent/gateway":
            return httpx.Response(200, json={"bookId": "1", "book": dict(cloud)})
        if request.url.path == "/api/skills/apikeyGet":
            return httpx.Response(200, json={"apikey": "key"})
        if request.url.path == "/web/login/renewal":
            return httpx.Response(200, json={"succ": 1})
        if request.url.path == "/web/getConfig":
            return httpx.Response(200, json={"token": "real-page-config-token"})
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
        writes.append(body)
        cloud.update(
            chapterUid=2,
            chapterOffset=int(body["co"]),
            progress=int(body["pr"]),
            updateTime=int(body["ct"]),
        )
        return httpx.Response(200, json={"succ": 1, "synckey": int(body["ct"])})

    provider = WereadProvider(
        Credentials(vid="reader", skey="test", api_key="key"), httpx.MockTransport(respond)
    )
    store = ProgressStore(tmp_path / "progress.sqlite3")
    sync = PositionSync(provider, store, book)
    anchor = prepare_document(document.source, "txt").anchor_from_source(2)
    sync.record(document, anchor, updated_at=stamp)
    store.time_checkpoint(
        "session", TimeInterval("unread-60", "reader", "1", "2", 60.0, json.dumps(asdict(anchor)))
    )

    outcome = await sync.settle_time("unread-60", lambda: True)
    assert outcome.time_status == "accepted"
    assert outcome.status == "同步成功"
    assert len(writes) == 1
    assert writes[0]["pr"] == 0
    assert writes[0]["rt"] == 60
    assert store.time_intervals("reader", "1")[0].status == "accepted"
    await provider.aclose()
