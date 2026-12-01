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


async def test_position_sync_accepts_rotated_image_url_and_legacy_pending_anchor(
    tmp_path: Path,
) -> None:
    """动态图片地址轮换时不触发正文版本错；历史旧版原始字节哈希待同步记录与时长结算可兼容完成。"""
    import json
    import time

    import httpx

    from weread_tui.account.credentials import Credentials
    from weread_tui.core.positions import ContentAnchor
    from weread_tui.storage.reading_time import TimeInterval
    from weread_tui.sync.position_sync import PositionSync
    from weread_tui.sync.time_sync import settle_online
    from weread_tui.weread.chapter_protocol import encode_id
    from weread_tui.weread.constants import GATEWAY
    from weread_tui.weread.provider import WereadProvider
    from weread_tui.weread.write_protocol import utf16_length

    cached_source = (
        "<html><body><p>前文</p>"
        '<img src="https://res.weread.qq.com/wrepub/CB_1_old.jpg" width="600"/>'
        "<p>目标正文</p></body></html>"
    )
    rotated_source = (
        "<html><body><p>前文</p>"
        '<img src="https://res.weread.qq.com/wrepub/CB_1_rotated_longer_token.jpg" data-ratio="1.5"/>'
        "<p>目标正文</p></body></html>"
    )
    book = Book("reader", "1", "书")
    chapter = Chapter("2", "章")
    cached_doc = ChapterDocument(
        book, chapter, cached_source, "epub", from_cache=True, verified_online=False
    )
    rotated_doc = ChapterDocument(book, chapter, rotated_source, "epub", verified_online=True)
    cached_prepared = prepare_document(cached_source, "epub")
    rotated_prepared = prepare_document(rotated_source, "epub")
    assert cached_doc.revision == rotated_doc.revision

    stamp = time.time() - 30
    cloud: dict[str, int | float] = {
        "chapterUid": 2,
        "chapterOffset": 0,
        "updateTime": stamp - 60,
        "progress": 12,
    }
    writes: list[dict[str, object]] = []

    def make_transport() -> httpx.MockTransport:
        """构造受控 HTTP 桩，完成云端进度读取、续期、上下文与写入回执。"""

        def respond(request: httpx.Request) -> httpx.Response:
            """按请求路径返回合成响应。"""
            if str(request.url) == GATEWAY:
                data = json.loads(request.content)
                if data["api_name"] == "/book/chapterinfo":
                    return httpx.Response(
                        200, json={"chapters": [{"chapterUid": 2, "title": "章"}]}
                    )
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
                        "token": "time-token",
                    }
                }
                return httpx.Response(
                    200, text=f"<script>window.__INITIAL_STATE__={json.dumps(state)};</script>"
                )
            assert request.url.path == "/web/book/read"
            body = json.loads(request.content)
            assert body["b"] == encode_id("1")
            writes.append(body)
            cloud.update(chapterOffset=int(body["co"]), updateTime=time.time())
            return httpx.Response(200, json={"succ": 1})

        return httpx.MockTransport(respond)

    class OnlineRotatedProvider(WereadProvider):
        """在线重新读取章节时返回图片地址已轮换的新原始正文。"""

        async def get_chapter(
            self,
            target_book: Book,
            target_chapter: Chapter,
            *,
            prefer_cache: bool = False,
        ) -> ChapterDocument:
            """模拟服务端轮换图片地址后返回的新正文。"""
            return rotated_doc

    # 场景 1：缓存正文记录锚点，在线核实返回动态图片地址轮换后的正文，不仅不报 PositionError，
    # 且发往云端的 UTF-16 co 偏移基于当前实际原始正文重算并正确清理待同步项。
    store_rotated = ProgressStore(tmp_path / "rotated.sqlite3")
    provider_rotated = OnlineRotatedProvider(
        Credentials(vid="reader", skey="session", api_key="key"),
        make_transport(),
        tmp_path / "res1",
    )
    sync_rotated = PositionSync(provider_rotated, store_rotated, book)
    anchor = cached_prepared.anchor_from_source(cached_source.index("目标"))
    cached_offset = utf16_length(cached_source[: cached_prepared.source_offset(anchor)])
    rotated_offset = utf16_length(rotated_source[: rotated_prepared.source_offset(anchor)])
    assert cached_offset != rotated_offset
    sync_rotated.record(cached_doc, anchor, updated_at=stamp)
    await sync_rotated.sync()
    assert sync_rotated.status == "同步成功"
    assert len(writes) == 1
    assert writes[0]["co"] == rotated_offset
    assert store_rotated.pending_position("reader", "1") is None

    # 场景 2：升级前数据库中遗留的旧版原始字节哈希待同步位置，在正文未变时可直接同步成功。
    store_legacy = ProgressStore(tmp_path / "legacy.sqlite3")
    legacy_anchor = ContentAnchor(
        anchor.run_id, anchor.text_offset, rotated_prepared.legacy_revision
    )
    store_legacy.save(rotated_doc, legacy_anchor, updated_at=stamp + 5, sync_offset=rotated_offset)
    cloud.update(chapterOffset=0, updateTime=stamp - 60)
    sync_legacy = PositionSync(provider_rotated, store_legacy, book)
    sync_legacy.attach(rotated_doc)
    await sync_legacy.sync()
    assert sync_legacy.status == "同步成功"
    assert len(writes) == 2

    # 场景 3：库中最新记录仍为旧版哈希，但活跃时长区间携带已规范化锚点时，仍可正常完成时长结算。
    cloud.update(chapterOffset=0, updateTime=stamp - 60)
    canonical_anchor_json = json.dumps(
        {
            "revision": rotated_doc.revision,
            "run_id": anchor.run_id,
            "text_offset": anchor.text_offset,
        }
    )
    store_legacy.time_checkpoint(
        "sess-1",
        TimeInterval("iv-1", "reader", "1", "2", 60.0, canonical_anchor_json, "current"),
    )
    await settle_online(sync_legacy, "iv-1", lambda: True)
    assert sync_legacy.status == "同步成功"
    assert len(writes) == 3
    assert writes[-1]["rt"] == 60
    assert writes[-1]["co"] == rotated_offset


async def test_position_sync_reuses_provider_shared_web_client(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """多次写回复用数据提供者的共享网页会话连接池，不再每次同步冷建新连接。"""
    import json
    import time

    import httpx

    from weread_tui.account.credentials import Credentials
    from weread_tui.sync.position_sync import PositionSync
    from weread_tui.weread import client as client_module
    from weread_tui.weread import provider as provider_module
    from weread_tui.weread.constants import GATEWAY
    from weread_tui.weread.provider import WereadProvider

    created: list[httpx.AsyncClient] = []
    original_factory = client_module.create_web_client

    def spy_create_web_client(*args: object, **kwargs: object) -> httpx.AsyncClient:
        """统计每次通过工厂创建的网页客户端实例。"""
        instance = original_factory(*args, **kwargs)  # type: ignore[arg-type]
        created.append(instance)
        return instance

    monkeypatch.setattr(provider_module, "create_web_client", spy_create_web_client)

    stamp = time.time() - 30
    cloud: dict[str, int | float] = {
        "chapterUid": 2,
        "chapterOffset": 0,
        "updateTime": stamp - 60,
        "progress": 15,
    }

    def respond(request: httpx.Request) -> httpx.Response:
        """响应网关进度、续期、阅读页上下文与写回。"""
        if str(request.url) == GATEWAY:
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
        body = json.loads(request.content)
        cloud.update(chapterOffset=int(body["co"]), updateTime=time.time())
        return httpx.Response(200, json={"succ": 1})

    provider = WereadProvider(
        Credentials(vid="reader", skey="session", api_key="key"),
        httpx.MockTransport(respond),
        tmp_path / "resources",
    )
    store = ProgressStore(tmp_path / "progress.sqlite3")
    document = ChapterDocument(Book("reader", "1", "书"), Chapter("2", "章"), "甲乙丙丁", "txt")
    prepared = prepare_document(document.source, "txt")
    sync = PositionSync(provider, store, document.book)

    sync.record(document, prepared.anchor_from_source(1), updated_at=stamp)
    await sync.sync()
    assert sync.status == "同步成功"
    sync.record(document, prepared.anchor_from_source(3), updated_at=stamp + 5)
    await sync.sync()
    assert sync.status == "同步成功"
    assert len(created) == 1
    assert not created[0].is_closed
    await provider.aclose()


async def test_on_demand_renewal_freshness_window_and_auth_retry_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """首次写回与超过 10 分钟窗口触发单次续期（含前后双次账号核对）；窗口内免续期，遇认证失效单次续期重试。"""
    import json
    import time

    import httpx

    from weread_tui.account.credentials import Credentials
    from weread_tui.sync.position_sync import PositionSync
    from weread_tui.weread import provider as provider_module
    from weread_tui.weread.constants import GATEWAY
    from weread_tui.weread.provider import WereadProvider

    clock = 1000.0
    monkeypatch.setattr(provider_module, "monotonic", lambda: clock)

    stamp = time.time() - 30
    cloud: dict[str, int | float] = {
        "chapterUid": 2,
        "chapterOffset": 0,
        "updateTime": stamp - 60,
        "progress": 20,
    }
    paths: list[str] = []
    fail_read_once: dict[str, object] = {"mode": None}
    account_mismatch_after_renewal = False
    renewal_seen_in_round = False

    def respond(request: httpx.Request) -> httpx.Response:
        """记录所有路径，并按阶段控制认证失效与账号核对响应。"""
        nonlocal renewal_seen_in_round
        if str(request.url) == GATEWAY:
            paths.append("/api/agent/gateway")
            return httpx.Response(200, json={"bookId": "1", "book": cloud})
        path = request.url.path
        paths.append(path)
        if path == "/api/skills/apikeyGet":
            if account_mismatch_after_renewal and renewal_seen_in_round:
                return httpx.Response(200, json={"apikey": "other-account-key"})
            return httpx.Response(200, json={"apikey": "key"})
        if path == "/web/login/renewal":
            renewal_seen_in_round = True
            return httpx.Response(200, json={"succ": 1})
        if request.method == "GET":
            state = {
                "reader": {
                    "psvts": f"state-{len(paths)}",
                    "bookInfo": {"bookId": "1", "version": 3},
                    "currentChapter": {"chapterUid": 2, "chapterIdx": 1},
                }
            }
            return httpx.Response(
                200, text=f"<script>window.__INITIAL_STATE__={json.dumps(state)};</script>"
            )
        assert path == "/web/book/read"
        mode = fail_read_once["mode"]
        if mode == "-2012":
            fail_read_once["mode"] = None
            return httpx.Response(200, json={"errCode": -2012})
        if mode == "401":
            fail_read_once["mode"] = None
            return httpx.Response(401)
        if mode == "always-2012":
            return httpx.Response(200, json={"errCode": -2012})
        body = json.loads(request.content)
        cloud.update(chapterOffset=int(body["co"]), updateTime=time.time())
        return httpx.Response(200, json={"succ": 1})

    provider = WereadProvider(
        Credentials(vid="reader", skey="session", api_key="key"),
        httpx.MockTransport(respond),
        tmp_path / "resources",
    )
    store = ProgressStore(tmp_path / "progress.sqlite3")
    document = ChapterDocument(Book("reader", "1", "书"), Chapter("2", "章"), "甲乙丙丁戊", "txt")
    prepared = prepare_document(document.source, "txt")
    sync = PositionSync(provider, store, document.book)

    # 1. 首次写回：必须执行续期且前后双次核对账号
    sync.record(document, prepared.anchor_from_source(1), updated_at=stamp)
    await sync.sync()
    assert sync.status == "同步成功"
    assert paths.count("/web/login/renewal") == 1
    assert paths.count("/api/skills/apikeyGet") == 2

    # 2. 5 分钟后仍在 10 分钟保鲜窗口内：跳过续期与账号核对
    clock += 300.0
    paths.clear()
    sync.record(document, prepared.anchor_from_source(2), updated_at=stamp + 5)
    await sync.sync()
    assert sync.status == "同步成功"
    assert "/web/login/renewal" not in paths
    assert "/api/skills/apikeyGet" not in paths

    # 3. 窗口内写回遇 -2012：触发单次续期（含前后双次账号核对）并重试一次成功
    paths.clear()
    fail_read_once["mode"] = "-2012"
    sync.record(document, prepared.anchor_from_source(3), updated_at=stamp + 10)
    await sync.sync()
    assert sync.status == "同步成功"
    assert paths.count("/web/login/renewal") == 1
    assert paths.count("/api/skills/apikeyGet") == 2
    assert paths.count("/web/book/read") == 2

    # 4. 窗口内写回遇 HTTP 401：同样触发单次续期并重试一次成功
    paths.clear()
    fail_read_once["mode"] = "401"
    sync.record(document, prepared.anchor_from_source(4), updated_at=stamp + 15)
    await sync.sync()
    assert sync.status == "同步成功"
    assert paths.count("/web/login/renewal") == 1
    assert paths.count("/api/skills/apikeyGet") == 2
    assert paths.count("/web/book/read") == 2

    # 5. 超过 10 分钟保鲜窗口：主动触发单次续期与双次账号核对
    clock += 601.0
    paths.clear()
    sync.record(document, prepared.anchor_from_source(1), updated_at=stamp + 20)
    await sync.sync()
    assert sync.status == "同步成功"
    assert paths.count("/web/login/renewal") == 1
    assert paths.count("/api/skills/apikeyGet") == 2

    # 6. 窗口内遇认证失效且重试后仍返回 -2012：至多续期重试一次，最终判定会话失效并清理 attempt
    paths.clear()
    fail_read_once["mode"] = "always-2012"
    sync.record(document, prepared.anchor_from_source(2), updated_at=stamp + 25)
    await sync.sync()
    assert sync.authentication_expired is True
    assert paths.count("/web/login/renewal") == 1
    assert paths.count("/web/book/read") == 2
    assert store.pending_position("reader", "1", attempt=True) is None

    # 7. 窗口内触发被动续期但续期后账号不匹配：拒绝重发并清理 attempt
    paths.clear()
    fail_read_once["mode"] = "-2012"
    account_mismatch_after_renewal = True
    renewal_seen_in_round = False
    sync.record(document, prepared.anchor_from_source(3), updated_at=stamp + 30)
    await sync.sync()
    assert sync.authentication_expired is True
    assert paths.count("/web/login/renewal") == 1
    assert paths.count("/web/book/read") == 1
    assert store.pending_position("reader", "1", attempt=True) is None
    await provider.aclose()


async def test_write_context_cache_concurrent_fetch_and_3_to_4_request_budget(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证常态单次回传压降至 3–4 次请求、并发拉取进度与上下文、动态更新 pc 及异常/续期失效。"""
    import asyncio
    import json
    import time

    import httpx

    from weread_tui.account.credentials import Credentials
    from weread_tui.sync import position_sync as sync_module
    from weread_tui.sync.position_sync import PositionSync
    from weread_tui.weread.chapter_protocol import encode_id
    from weread_tui.weread.constants import GATEWAY
    from weread_tui.weread.provider import WereadProvider

    wall_clock = time.time()
    monkeypatch.setattr(sync_module, "time", lambda: wall_clock)

    book = Book("reader", "1", "书")
    doc2 = ChapterDocument(book, Chapter("2", "章二"), "甲乙丙丁戊", "txt", verified_online=False)
    doc3 = ChapterDocument(book, Chapter("3", "章三"), "子丑寅卯辰", "txt", verified_online=False)
    prep2 = prepare_document(doc2.source, "txt")
    prep3 = prepare_document(doc3.source, "txt")

    cloud: dict[str, int | float] = {
        "chapterUid": 2,
        "chapterOffset": 0,
        "updateTime": wall_clock - 100,
        "progress": 25,
    }
    round_paths: list[str] = []
    writes: list[dict[str, object]] = []
    reader_fetches = 0
    enforce_concurrency = False
    gateway_arrived = asyncio.Event()
    reader_arrived = asyncio.Event()
    fail_next_write = False

    async def respond(request: httpx.Request) -> httpx.Response:
        """记录路径，并在新章上下文未命中时以双事件屏障验证进度与阅读页真正并发在途。"""
        nonlocal reader_fetches, fail_next_write
        if str(request.url) == GATEWAY:
            round_paths.append("/api/agent/gateway")
            if enforce_concurrency and not writes:
                gateway_arrived.set()
                await asyncio.wait_for(reader_arrived.wait(), timeout=2.0)
            return httpx.Response(200, json={"bookId": "1", "book": cloud})
        path = request.url.path
        round_paths.append(path)
        if path == "/api/skills/apikeyGet":
            return httpx.Response(200, json={"apikey": "key"})
        if path == "/web/login/renewal":
            return httpx.Response(200, json={"succ": 1})
        if request.method == "GET" and path.startswith("/web/reader/"):
            reader_fetches += 1
            if enforce_concurrency:
                reader_arrived.set()
                await asyncio.wait_for(gateway_arrived.wait(), timeout=2.0)
            uid = 3 if path.endswith("k" + encode_id("3")) else 2
            state = {
                "reader": {
                    "psvts": f"ps-{uid}-{reader_fetches}",
                    "bookInfo": {"bookId": "1", "version": 3},
                    "currentChapter": {"chapterUid": uid, "chapterIdx": uid - 1},
                }
            }
            return httpx.Response(
                200, text=f"<script>window.__INITIAL_STATE__={json.dumps(state)};</script>"
            )
        assert path == "/web/book/read"
        if fail_next_write:
            fail_next_write = False
            return httpx.Response(200, json={"succ": 0})
        body = json.loads(request.content)
        writes.append(body)
        uid = 3 if body["c"] == encode_id("3") else 2
        cloud.update(chapterUid=uid, chapterOffset=int(body["co"]), updateTime=wall_clock)
        return httpx.Response(200, json={"succ": 1})

    provider = WereadProvider(
        Credentials(vid="reader", skey="session", api_key="key"),
        httpx.MockTransport(respond),
        tmp_path / "resources",
    )
    store = ProgressStore(tmp_path / "progress.sqlite3")
    sync = PositionSync(provider, store, book)

    # 1. 首次写回：取消写前第二次冗余进度读取，gateway 仅写前 1 次 + 写后 1 次
    sync.record(doc2, prep2.anchor_from_source(1), updated_at=wall_clock - 10)
    await sync.sync()
    assert sync.status == "同步成功"
    assert round_paths.count("/api/agent/gateway") == 2
    assert len(writes) == 1
    first_pc = writes[0]["pc"]
    first_ps = writes[0]["ps"]

    # 2. 同章常态写回（上下文命中 + 保鲜窗口内免续期）：总计严格 3 次请求，动态刷新 pc
    wall_clock += 15
    round_paths.clear()
    writes.clear()
    sync.record(doc2, prep2.anchor_from_source(3), updated_at=wall_clock - 1)
    await sync.sync()
    assert sync.status == "同步成功"
    assert round_paths == ["/api/agent/gateway", "/web/book/read", "/api/agent/gateway"]
    assert len(writes) == 1
    assert writes[0]["ps"] == first_ps
    assert writes[0]["pc"] != first_pc

    # 3. 切换新章（上下文未命中 + 保鲜窗口内）：严格 4 次请求，且写前进度与阅读页上下文真正并发
    wall_clock += 15
    round_paths.clear()
    writes.clear()
    enforce_concurrency = True
    gateway_arrived.clear()
    reader_arrived.clear()
    sync.record(doc3, prep3.anchor_from_source(2), updated_at=wall_clock - 1)
    await sync.sync()
    enforce_concurrency = False
    assert sync.status == "同步成功"
    assert len(round_paths) == 4
    assert round_paths.count("/api/agent/gateway") == 2
    assert sum(1 for p in round_paths if p.startswith("/web/reader/")) == 1
    assert round_paths.count("/web/book/read") == 1
    assert len(writes) == 1
    ch3_ps = writes[0]["ps"]

    # 4. 写回拒绝异常后缓存上下文立即失效，下次同章写回重新拉取最新阅读页上下文
    wall_clock += 15
    round_paths.clear()
    writes.clear()
    fail_next_write = True
    sync.record(doc3, prep3.anchor_from_source(3), updated_at=wall_clock - 1)
    await sync.sync()
    assert "服务拒绝" in sync.status
    round_paths.clear()
    writes.clear()
    wall_clock += 5
    await sync.sync(manual=True)
    assert sync.status == "同步成功"
    assert sum(1 for p in round_paths if p.startswith("/web/reader/")) == 1
    assert writes[0]["ps"] != ch3_ps
    await provider.aclose()


async def test_concurrent_first_writes_share_one_renewal_and_stale_retry_is_aborted(
    tmp_path: Path,
) -> None:
    """多书并发首次写回在锁内判重仅续期一次；重试准备期间若产生新阅读则中止重发旧报文。"""
    import asyncio
    import json
    import time

    import httpx

    from weread_tui.account.credentials import Credentials
    from weread_tui.sync.position_sync import PositionSync
    from weread_tui.weread.chapter_protocol import encode_id
    from weread_tui.weread.constants import GATEWAY
    from weread_tui.weread.provider import WereadProvider

    stamp = time.time() - 30
    clouds: dict[str, dict[str, int | float]] = {
        "1": {"chapterUid": 2, "chapterOffset": 0, "updateTime": stamp - 60, "progress": 20},
        "2": {"chapterUid": 2, "chapterOffset": 0, "updateTime": stamp - 60, "progress": 30},
    }
    renewals = 0
    writes_by_book: dict[str, int] = {"1": 0, "2": 0}
    reject_book1_once = False
    trigger_new_read: list[PositionSync] = []

    book1 = Book("reader", "1", "书一")
    book2 = Book("reader", "2", "书二")
    doc1 = ChapterDocument(book1, Chapter("2", "章"), "甲乙丙丁", "txt", verified_online=False)
    doc2 = ChapterDocument(book2, Chapter("2", "章"), "甲乙丙丁", "txt", verified_online=False)
    prep1 = prepare_document(doc1.source, "txt")
    prep2 = prepare_document(doc2.source, "txt")

    async def respond(request: httpx.Request) -> httpx.Response:
        """延迟续期制造多书并发竞态，并在重试续期期间注入新阅读事件。"""
        nonlocal renewals, reject_book1_once
        if str(request.url) == GATEWAY:
            bid = str(json.loads(request.content)["bookId"])
            return httpx.Response(200, json={"bookId": bid, "book": clouds[bid]})
        path = request.url.path
        if path == "/api/skills/apikeyGet":
            return httpx.Response(200, json={"apikey": "key"})
        if path == "/web/login/renewal":
            renewals += 1
            await asyncio.sleep(0.02)
            if trigger_new_read:
                sync_ref = trigger_new_read.pop()
                sync_ref.record(doc1, prep1.anchor_from_source(3), updated_at=stamp + 20)
            return httpx.Response(200, json={"succ": 1})
        if request.method == "GET":
            bid = "2" if f"/{encode_id('2')}k" in path else "1"
            state = {
                "reader": {
                    "psvts": f"ps-{bid}-{renewals}",
                    "bookInfo": {"bookId": bid, "version": 3},
                    "currentChapter": {"chapterUid": 2, "chapterIdx": 1},
                }
            }
            return httpx.Response(
                200, text=f"<script>window.__INITIAL_STATE__={json.dumps(state)};</script>"
            )
        assert path == "/web/book/read"
        body = json.loads(request.content)
        bid = "2" if body["b"] == encode_id("2") else "1"
        writes_by_book[bid] += 1
        if bid == "1" and reject_book1_once:
            reject_book1_once = False
            return httpx.Response(200, json={"errCode": -2012})
        clouds[bid].update(chapterOffset=int(body["co"]), updateTime=time.time())
        return httpx.Response(200, json={"succ": 1})

    provider = WereadProvider(
        Credentials(vid="reader", skey="session", api_key="key"),
        httpx.MockTransport(respond),
        tmp_path / "resources",
    )
    store = ProgressStore(tmp_path / "progress.sqlite3")
    sync1 = PositionSync(provider, store, book1)
    sync2 = PositionSync(provider, store, book2)
    sync1.record(doc1, prep1.anchor_from_source(1), updated_at=stamp)
    sync2.record(doc2, prep2.anchor_from_source(1), updated_at=stamp)

    # 1. 两书并发首次写回：在 session.lock 内重检后仅触发一次续期
    await asyncio.gather(sync1.sync(), sync2.sync())
    assert sync1.status == "同步成功" and sync2.status == "同步成功"
    assert renewals == 1

    # 2. 写回遇 -2012 触发重试续期期间产生新阅读：中止重发旧事件，保留新 pending 且清理旧 attempt
    writes_by_book["1"] = 0
    reject_book1_once = True
    trigger_new_read.append(sync1)
    sync1.record(doc1, prep1.anchor_from_source(2), updated_at=stamp + 10)
    await sync1.sync()
    assert writes_by_book["1"] == 1
    assert store.pending_position("reader", "1", attempt=True) is None
    latest = store.pending_position("reader", "1")
    assert latest is not None and latest.offset == 3
    await provider.aclose()
