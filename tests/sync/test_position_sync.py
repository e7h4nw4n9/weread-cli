"""真实持久存储和 HTTP 边界的阅读位置同步验证。"""

from pathlib import Path

import pytest

from weread_tui.core.models import Book, Chapter, ChapterDocument
from weread_tui.reading.source_positions import prepare_document
from weread_tui.storage.progress import ProgressStore


def test_pending_position_is_atomic_coalesced_and_account_scoped(tmp_path: Path) -> None:
    """位置与队列同步落盘，同书合并最新事件，重启及其他账号互不影响。"""
    path = tmp_path / "progress.sqlite3"
    store = ProgressStore(path)
    document = ChapterDocument(Book("reader", "1", "书"), Chapter("2", "章"), "甲乙丙", "txt")
    prepared = prepare_document(document.source, "txt")
    first = prepared.anchor_from_source(0)
    last = prepared.anchor_from_source(2)
    store.save(document, first, updated_at=100, sync_offset=0)
    store.save(document, last, updated_at=200, sync_offset=2)
    restarted = ProgressStore(path)
    pending = restarted.pending_position("reader", "1")
    assert pending is not None and pending.position == restarted.load("reader", "1")
    assert pending.offset == 2 and pending.position.updated_at == 200
    assert restarted.pending_position("other", "1") is None
    # 恢复原有记录不形成新的待同步阅读事件。
    store.save(document, last, updated_at=200)
    assert store.pending_position("reader", "1") == pending


async def test_position_write_uses_real_context_and_persists_verified_receipt(
    tmp_path: Path,
) -> None:
    """单次无时长写入后读回核对；续期 Cookie 保持且不携带官方网关 Key。"""
    import json
    import time

    import httpx

    from weread_tui.account.credentials import Credentials
    from weread_tui.sync.position_sync import PositionSync
    from weread_tui.weread.chapter_protocol import encode_id
    from weread_tui.weread.provider import WereadProvider

    stamp = time.time() - 30
    cloud: dict[str, int | float] = {
        "chapterUid": 2,
        "chapterOffset": 0,
        "updateTime": stamp - 30,
        "progress": 17,
    }
    writes: list[dict[str, object]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """仅模拟 HTTP，记录外发字段并独立读回服务端位置。"""
        if request.url.path.endswith("gateway"):
            return httpx.Response(200, json={"bookId": "1", "book": cloud})
        assert "Authorization" not in request.headers
        if request.url.path == "/api/skills/apikeyGet":
            return httpx.Response(200, json={"apikey": "key"})
        if request.url.path == "/web/login/renewal":
            return httpx.Response(
                200, json={"succ": 1}, headers={"set-cookie": "renewed=yes; Path=/"}
            )
        if request.method == "GET":
            state = {
                "reader": {
                    "psvts": "actual-state",
                    "bookInfo": {"bookId": "1", "version": 3},
                    "currentChapter": {"chapterUid": 2, "chapterIdx": 1},
                }
            }
            return httpx.Response(
                200, text=f"<script>window.__INITIAL_STATE__={json.dumps(state)};</script>"
            )
        assert request.url.path == "/web/book/read"
        assert "renewed=yes" in request.headers["cookie"]
        body = json.loads(request.content)
        assert body["co"] == 3 and body["pr"] == 17 and body["ps"] == "actual-state"
        assert body["pc"] != 0 and body["b"] == encode_id("1")
        assert not {"rt", "ts", "rn", "sg"} & body.keys()
        writes.append(body)
        cloud.update(chapterOffset=3, updateTime=time.time())
        return httpx.Response(200, json={"succ": 1})

    # 网关的真实路径以生产常量为准；HTTP 边界仍验证全部外发请求。
    from weread_tui.weread.constants import GATEWAY

    transport = httpx.MockTransport(
        lambda request: (
            httpx.Response(200, json={"bookId": "1", "book": cloud})
            if str(request.url) == GATEWAY
            else respond(request)
        )
    )
    provider = WereadProvider(
        Credentials(vid="reader", skey="session", api_key="key"), transport, tmp_path / "resources"
    )
    store = ProgressStore(tmp_path / "progress.sqlite3")
    document = ChapterDocument(Book("reader", "1", "书"), Chapter("2", "章"), "甲😀乙", "txt")
    sync = PositionSync(provider, store, document.book)
    sync.record(
        document, prepare_document(document.source, "txt").anchor_from_source(2), updated_at=stamp
    )
    await sync.sync()
    assert sync.status == "同步成功"
    assert len(writes) == 1 and store.pending_position("reader", "1") is None
    assert store.load("reader", "1").updated_at == stamp  # type: ignore[union-attr]
    assert ProgressStore(store.path).sync_receipt("reader", "1") is not None
    from weread_tui.reading.reading_resume import select_resume

    plan = await select_resume(provider, ProgressStore(store.path), document.book)
    assert plan is not None and plan.position.updated_at == stamp
    assert plan.notice == "采用本地阅读位置。"


async def test_unknown_write_is_reconciled_after_restart_without_replay(tmp_path: Path) -> None:
    """服务已写入但响应丢失，重启只读回核实，不重复 POST。"""
    import json
    import time

    import httpx

    from weread_tui.account.credentials import Credentials
    from weread_tui.sync.position_sync import PositionSync
    from weread_tui.weread.constants import GATEWAY
    from weread_tui.weread.provider import WereadProvider

    document = ChapterDocument(Book("reader", "1", "书"), Chapter("2", "章"), "甲乙丙", "txt")
    stamp = time.time() - 30
    cloud = {"chapterUid": 2, "chapterOffset": 0, "updateTime": stamp - 30, "progress": 17}
    writes = 0
    readable = True

    def respond(request: httpx.Request) -> httpx.Response:
        """在真实 HTTP 边界模拟写入成功后丢失响应及短暂无法读回。"""
        nonlocal writes, readable
        if str(request.url) == GATEWAY:
            if not readable:
                raise httpx.ConnectError("offline", request=request)
            return httpx.Response(200, json={"bookId": "1", "book": cloud})
        if request.url.path == "/api/skills/apikeyGet":
            return httpx.Response(200, json={"apikey": "key"})
        if request.url.path == "/web/login/renewal":
            return httpx.Response(200, json={"succ": 1})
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
        writes += 1
        cloud.update(chapterOffset=2, updateTime=time.time())
        readable = False
        raise httpx.ReadTimeout("lost reply", request=request)

    provider = WereadProvider(
        Credentials(vid="reader", skey="session", api_key="key"), httpx.MockTransport(respond)
    )
    store = ProgressStore(tmp_path / "progress.sqlite3")
    sync = PositionSync(provider, store, document.book)
    sync.record(
        document, prepare_document(document.source, "txt").anchor_from_source(2), updated_at=stamp
    )
    await sync.sync()
    assert "待确认" in sync.status and writes == 1
    readable = True
    restarted = PositionSync(provider, ProgressStore(store.path), document.book)
    await restarted.sync()
    assert restarted.status == "同步成功" and writes == 1
    assert store.pending_position("reader", "1") is None
    assert store.load("reader", "1").updated_at == stamp  # type: ignore[union-attr]


async def test_unmatched_unknown_is_not_replayed_and_newer_cloud_wins(tmp_path: Path) -> None:
    """未知报文未匹配时只读；随后确有较新云端时恢复并保留其真实阅读时间。"""
    import time

    import httpx

    from weread_tui.account.credentials import Credentials
    from weread_tui.sync.position_sync import PositionSync
    from weread_tui.weread.provider import WereadProvider

    document = ChapterDocument(Book("reader", "1", "书"), Chapter("2", "章"), "甲乙丙", "txt")
    stamp = time.time() - 30
    cloud = {"chapterUid": 2, "chapterOffset": 0, "updateTime": stamp - 10, "progress": 17}

    def respond(request: httpx.Request) -> httpx.Response:
        """本场景只允许读进度，不能发出任何网页写入。"""
        assert "api/agent/gateway" in request.url.path
        return httpx.Response(200, json={"bookId": "1", "book": cloud})

    provider = WereadProvider(
        Credentials(vid="reader", api_key="key"), httpx.MockTransport(respond)
    )
    store = ProgressStore(tmp_path / "progress.sqlite3")
    sync = PositionSync(provider, store, document.book)
    sync.record(
        document, prepare_document(document.source, "txt").anchor_from_source(2), updated_at=stamp
    )
    event = store.pending_position("reader", "1")
    assert event is not None
    store.start_attempt(event)
    await sync.sync()
    assert "待确认" in sync.status and store.pending_position("reader", "1") == event
    cloud["updateTime"] = stamp + 10
    await sync.sync()
    assert sync.remote is not None and store.pending_position("reader", "1") is None
    saved = store.load("reader", "1")
    assert saved is not None and saved.anchor.text_offset == 0 and saved.updated_at == stamp + 10


def test_old_receipt_never_clears_a_new_local_event(tmp_path: Path) -> None:
    """写入 A 等回执时又阅读 B，A 的回执保留 B 的待同步位置及实际时间。"""
    store = ProgressStore(tmp_path / "progress.sqlite3")
    document = ChapterDocument(Book("reader", "1", "书"), Chapter("2", "章"), "甲乙丙", "txt")
    prepared = prepare_document(document.source, "txt")
    store.save(document, prepared.anchor_from_source(0), updated_at=100, sync_offset=0)
    first = store.pending_position("reader", "1")
    assert first is not None
    store.start_attempt(first)
    store.save(document, prepared.anchor_from_source(2), updated_at=200, sync_offset=2)
    second = store.pending_position("reader", "1")
    store.finish_attempt(first, "receipt-A")
    assert store.pending_position("reader", "1") == second
    assert store.load("reader", "1").updated_at == 200  # type: ignore[union-attr]


async def test_newer_cross_chapter_cloud_position_is_adopted_without_writing(
    tmp_path: Path,
) -> None:
    """重连前的较新跨章云端胜出，不拿旧本地报文覆盖其他设备的位置。"""
    import time

    import httpx

    from weread_tui.account.credentials import Credentials
    from weread_tui.sync.position_sync import PositionSync
    from weread_tui.weread.provider import WereadProvider

    stamp = time.time() - 50
    book = Book("reader", "1", "书")
    local = ChapterDocument(book, Chapter("2", "本地章"), "甲乙丙", "txt")
    remote = ChapterDocument(book, Chapter("3", "云端章"), "天地玄黄", "txt")

    def respond(request: httpx.Request) -> httpx.Response:
        """只允许读回较新云端，不应进行网页写入准备。"""
        assert request.url.path == "/api/agent/gateway"
        return httpx.Response(
            200,
            json={
                "bookId": "1",
                "book": {
                    "chapterUid": 3,
                    "chapterOffset": 2,
                    "updateTime": stamp + 10,
                    "progress": 30,
                },
            },
        )

    provider = WereadProvider(
        Credentials(vid="reader", api_key="key"), httpx.MockTransport(respond)
    )
    store = ProgressStore(tmp_path / "progress.sqlite3")
    sync = PositionSync(provider, store, book)
    sync.record(
        local, prepare_document(local.source, "txt").anchor_from_source(1), updated_at=stamp
    )
    sync.attach(remote)
    await sync.sync()
    saved = store.load("reader", "1")
    assert saved is not None and saved.chapter_uid == "3" and saved.anchor.text_offset == 2
    assert saved.updated_at == stamp + 10
    assert sync.remote is not None and store.pending_position("reader", "1") is None


async def test_unknown_new_position_does_not_restore_own_old_upload(tmp_path: Path) -> None:
    """旧本机回执时间晚于新阅读时，未知写入仍保留新事件，不把旧回执当跨端阅读。"""
    import time

    import httpx

    from weread_tui.account.credentials import Credentials
    from weread_tui.sync.models import CloudProgress
    from weread_tui.sync.policy import cloud_fingerprint
    from weread_tui.sync.position_sync import PositionSync
    from weread_tui.weread.provider import WereadProvider

    document = ChapterDocument(Book("reader", "1", "书"), Chapter("2", "章"), "甲乙丙", "txt")
    stamp = time.time()
    cloud = CloudProgress("reader", "1", "2", 0, stamp - 10, 17)

    def respond(request: httpx.Request) -> httpx.Response:
        """只读回旧本机位置，不允许重新发送未知写入。"""
        assert request.url.path == "/api/agent/gateway"
        return httpx.Response(
            200,
            json={
                "bookId": "1",
                "book": {
                    "chapterUid": 2,
                    "chapterOffset": 0,
                    "updateTime": stamp - 10,
                    "progress": 17,
                },
            },
        )

    store = ProgressStore(tmp_path / "progress.sqlite3")
    sync = PositionSync(
        WereadProvider(Credentials(vid="reader", api_key="key"), httpx.MockTransport(respond)),
        store,
        document.book,
    )
    prepared = prepare_document(document.source, "txt")
    sync.record(document, prepared.anchor_from_source(0), updated_at=stamp - 100)
    old = store.pending_position("reader", "1")
    assert old is not None
    store.start_attempt(old)
    store.finish_attempt(old, cloud_fingerprint(cloud))
    sync.record(document, prepared.anchor_from_source(2), updated_at=stamp - 20)
    latest = store.pending_position("reader", "1")
    assert latest is not None
    store.start_attempt(latest)
    await sync.sync()
    assert store.pending_position("reader", "1") == latest
    assert store.load("reader", "1") == latest.position
    assert sync.remote is None and "待确认" in sync.status


async def test_position_sync_logs_outcomes_and_failures_by_level(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证位置同步的入队、失败、延期、待确认与完成均按级别记录且脱敏。"""
    import json
    import time

    import httpx

    from weread_tui.account.credentials import Credentials
    from weread_tui.core import diagnostics
    from weread_tui.sync.position_sync import PositionSync
    from weread_tui.weread.provider import WereadProvider

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    assert diagnostics.configure(level="debug")
    book = Book("reader", "b1", "隐私书名")
    document = ChapterDocument(book, Chapter("c1", "隐私章节"), "甲乙丙", "txt")
    prepared = prepare_document(document.source, "txt")
    store = ProgressStore(tmp_path / "progress.sqlite3")

    # 1. 断网延期 -> WARNING sync.position.deferred
    offline = WereadProvider(
        Credentials(vid="reader", skey="secret-skey", api_key="secret-key"),
        httpx.MockTransport(
            lambda request: (_ for _ in ()).throw(httpx.ConnectError("secret-net", request=request))
        ),
    )
    sync = PositionSync(offline, store, book)
    sync.record(document, prepared.anchor_from_source(1), updated_at=time.time() - 50)
    await sync.sync()

    # 2. 官方 Key 失效 -> ERROR sync.position.authentication
    auth_fail = WereadProvider(
        Credentials(vid="reader", skey="secret-skey", api_key="secret-key"),
        httpx.MockTransport(lambda request: httpx.Response(401)),
    )
    await PositionSync(auth_fail, store, book).sync()

    # 3. 未知写入读回未匹配 -> WARNING sync.position.unconfirmed；随后读回匹配 -> INFO sync.position.completed
    pending_event = store.pending_position("reader", "b1")
    assert pending_event is not None
    store.start_attempt(pending_event)
    unmatched_provider = WereadProvider(
        Credentials(vid="reader", api_key="secret-key"),
        httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                json={
                    "bookId": "b1",
                    "book": {
                        "chapterUid": "c1",
                        "chapterOffset": 0,
                        "updateTime": time.time() - 100,
                        "progress": 10,
                    },
                },
            )
        ),
    )
    await PositionSync(unmatched_provider, store, book).sync()

    matched_provider = WereadProvider(
        Credentials(vid="reader", api_key="secret-key"),
        httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                json={
                    "bookId": "b1",
                    "book": {
                        "chapterUid": "c1",
                        "chapterOffset": 1,
                        "updateTime": time.time() - 40,
                        "progress": 20,
                    },
                },
            )
        ),
    )
    await PositionSync(matched_provider, store, book).sync()

    # 4. 较新云端位置胜出 -> INFO sync.position.adopted
    stamp = time.time() - 20
    adopt_provider = WereadProvider(
        Credentials(vid="reader", api_key="secret-key"),
        httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                json={
                    "bookId": "b1",
                    "book": {
                        "chapterUid": "c1",
                        "chapterOffset": 2,
                        "updateTime": stamp,
                        "progress": 50,
                    },
                },
            )
        ),
    )
    adopt_sync = PositionSync(adopt_provider, store, book)
    adopt_sync.record(document, prepared.anchor_from_source(1), updated_at=stamp - 30)
    await adopt_sync.sync()

    content = (tmp_path / ".local/state/weread-tui/weread.log").read_text()
    for sensitive in ("隐私书名", "隐私章节", "secret-skey", "secret-key", "secret-net"):
        assert sensitive not in content
    level_stages = {
        (line.split(" ", 3)[2], json.loads(line.split(" ", 3)[3])["stage"])
        for line in content.splitlines()
        if line.strip()
    }
    assert {
        ("DEBUG", "sync.position.recorded"),
        ("WARNING", "sync.position.deferred"),
        ("ERROR", "sync.position.authentication"),
        ("WARNING", "sync.position.unconfirmed"),
        ("INFO", "sync.position.completed"),
        ("INFO", "sync.position.adopted"),
    } <= level_stages
