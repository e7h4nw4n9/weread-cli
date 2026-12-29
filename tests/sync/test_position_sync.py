"""真实持久存储和 HTTP 边界的阅读位置同步验证。"""

from pathlib import Path

import pytest

from weread_cli.core.models import Book, Chapter, ChapterDocument
from weread_cli.reading.source_positions import prepare_document
from weread_cli.storage.progress import ProgressStore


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

    from weread_cli.account.credentials import Credentials
    from weread_cli.sync.position_sync import PositionSync
    from weread_cli.weread.chapter_protocol import encode_id
    from weread_cli.weread.provider import WereadProvider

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
        if "renewed=yes" not in request.headers["cookie"]:
            return httpx.Response(200, json={"errCode": -2012})
        body = json.loads(request.content)
        assert body["co"] == 3 and body["pr"] == 17 and body["ps"] == "actual-state"
        assert body["pc"] != 0 and body["b"] == encode_id("1")
        assert not {"rt", "ts", "rn", "sg"} & body.keys()
        writes.append(body)
        cloud.update(chapterOffset=3, updateTime=time.time())
        return httpx.Response(200, json={"succ": 1})

    # 网关的真实路径以生产常量为准；HTTP 边界仍验证全部外发请求。
    from weread_cli.weread.constants import GATEWAY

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
    outcome = await sync.sync()
    assert outcome.status == "同步成功"
    assert len(writes) == 1 and store.pending_position("reader", "1") is None
    assert store.load("reader", "1").updated_at == stamp  # type: ignore[union-attr]
    assert ProgressStore(store.path).sync_receipt("reader", "1") is not None
    from weread_cli.reading.reading_resume import select_resume

    plan = await select_resume(provider, ProgressStore(store.path), document.book)
    assert plan is not None and plan.position.updated_at == stamp
    assert plan.notice == "采用本地阅读位置。"


async def test_unknown_write_is_reconciled_after_restart_without_replay(tmp_path: Path) -> None:
    """服务已写入但响应丢失，重启只读回核实，不重复 POST。"""
    import json
    import time

    import httpx

    from weread_cli.account.credentials import Credentials
    from weread_cli.sync.position_sync import PositionSync
    from weread_cli.weread.constants import GATEWAY
    from weread_cli.weread.provider import WereadProvider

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
    outcome = await sync.sync()
    assert "待确认" in outcome.status and writes == 1
    readable = True
    restarted = PositionSync(provider, ProgressStore(store.path), document.book)
    restarted_outcome = await restarted.sync()
    assert restarted_outcome.status == "同步成功" and writes == 1
    assert store.pending_position("reader", "1") is None
    assert store.load("reader", "1").updated_at == stamp  # type: ignore[union-attr]


async def test_unmatched_unknown_is_not_replayed_and_newer_cloud_wins(tmp_path: Path) -> None:
    """未知报文未匹配时只读；随后确有较新云端时恢复并保留其真实阅读时间。"""
    import time

    import httpx

    from weread_cli.account.credentials import Credentials
    from weread_cli.sync.position_sync import PositionSync
    from weread_cli.weread.provider import WereadProvider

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
    first_outcome = await sync.sync()
    assert "待确认" in first_outcome.status and store.pending_position("reader", "1") == event
    cloud["updateTime"] = stamp + 10
    second_outcome = await sync.sync()
    assert second_outcome.remote is not None and store.pending_position("reader", "1") is None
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

    from weread_cli.account.credentials import Credentials
    from weread_cli.sync.position_sync import PositionSync
    from weread_cli.weread.provider import WereadProvider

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
    outcome = await sync.sync()
    saved = store.load("reader", "1")
    assert saved is not None and saved.chapter_uid == "3" and saved.anchor.text_offset == 2
    assert saved.updated_at == stamp + 10
    assert outcome.remote is not None and store.pending_position("reader", "1") is None


async def test_unknown_new_position_does_not_restore_own_old_upload(tmp_path: Path) -> None:
    """旧本机回执时间晚于新阅读时，未知写入仍保留新事件，不把旧回执当跨端阅读。"""
    import time

    import httpx

    from weread_cli.account.credentials import Credentials
    from weread_cli.sync.models import CloudProgress
    from weread_cli.sync.policy import cloud_fingerprint
    from weread_cli.sync.position_sync import PositionSync
    from weread_cli.weread.provider import WereadProvider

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
    outcome = await sync.sync()
    assert store.pending_position("reader", "1") == latest
    assert store.load("reader", "1") == latest.position
    assert outcome.remote is None and "待确认" in outcome.status


async def test_position_sync_logs_outcomes_and_failures_by_level(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证位置同步的入队、失败、延期、待确认与完成均按级别记录且脱敏。"""
    import json
    import time

    import httpx

    from weread_cli.account.credentials import Credentials
    from weread_cli.core import diagnostics
    from weread_cli.sync.position_sync import PositionSync
    from weread_cli.weread.provider import WereadProvider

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

    content = (tmp_path / ".local/state/weread-cli/weread.log").read_text()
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

    from weread_cli.account.credentials import Credentials
    from weread_cli.core.positions import ContentAnchor
    from weread_cli.storage.reading_time import TimeInterval
    from weread_cli.sync.position_sync import PositionSync
    from weread_cli.weread.chapter_protocol import encode_id
    from weread_cli.weread.constants import GATEWAY
    from weread_cli.weread.provider import WereadProvider
    from weread_cli.weread.write_protocol import utf16_length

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
    assert (await sync_rotated.sync()).status == "同步成功"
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
    assert (await sync_legacy.sync()).status == "同步成功"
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
    assert (await sync_legacy.settle_time("iv-1", lambda: True)).status == "同步成功"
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

    from weread_cli.account.credentials import Credentials
    from weread_cli.sync.position_sync import PositionSync
    from weread_cli.weread import client as client_module
    from weread_cli.weread import provider as provider_module
    from weread_cli.weread.constants import GATEWAY
    from weread_cli.weread.provider import WereadProvider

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
    assert (await sync.sync()).status == "同步成功"
    sync.record(document, prepared.anchor_from_source(3), updated_at=stamp + 5)
    assert (await sync.sync()).status == "同步成功"
    assert len(created) == 1
    assert not created[0].is_closed
    await provider.aclose()


async def test_write_account_freshness_window_and_passive_auth_retry_once(
    tmp_path: Path,
) -> None:
    """首次和超出窗口时核对账号，明确认证失败后才续期并核对前后账号。"""
    import json
    import time

    import httpx

    from weread_cli.account.credentials import Credentials
    from weread_cli.sync.position_sync import PositionSync
    from weread_cli.weread.constants import GATEWAY
    from weread_cli.weread.provider import WereadProvider

    clock = 1000.0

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
            return httpx.Response(
                200,
                json={"errCode": -12013}
                if fail_read_once["mode"] == "renewal-12013"
                else {"succ": 1},
            )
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
            fail_read_once["mode"] = "renewal-12013"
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
        clock=lambda: clock,
    )
    store = ProgressStore(tmp_path / "progress.sqlite3")
    document = ChapterDocument(Book("reader", "1", "书"), Chapter("2", "章"), "甲乙丙丁戊", "txt")
    prepared = prepare_document(document.source, "txt")
    sync = PositionSync(provider, store, document.book)

    # 1. 首次写回只核对账号
    sync.record(document, prepared.anchor_from_source(1), updated_at=stamp)
    assert (await sync.sync()).status == "同步成功"
    assert "/web/login/renewal" not in paths
    assert paths.count("/api/skills/apikeyGet") == 1

    # 2. 5 分钟后仍在 10 分钟保鲜窗口内：跳过续期与账号核对
    clock += 300.0
    paths.clear()
    sync.record(document, prepared.anchor_from_source(2), updated_at=stamp + 5)
    assert (await sync.sync()).status == "同步成功"
    assert "/web/login/renewal" not in paths
    assert "/api/skills/apikeyGet" not in paths

    # 3. 窗口内写回遇 -2012：触发单次续期（含前后双次账号核对）并重试一次成功
    paths.clear()
    fail_read_once["mode"] = "-2012"
    sync.record(document, prepared.anchor_from_source(3), updated_at=stamp + 10)
    assert (await sync.sync()).status == "同步成功"
    assert paths.count("/web/login/renewal") == 1
    assert paths.count("/api/skills/apikeyGet") == 2
    assert paths.count("/web/book/read") == 2
    assert [path for path in paths if path in {"/web/book/read", "/web/login/renewal"}] == [
        "/web/book/read",
        "/web/login/renewal",
        "/web/book/read",
    ]

    # 4. 窗口内写回遇 HTTP 401：同样触发单次续期并重试一次成功
    paths.clear()
    fail_read_once["mode"] = "401"
    sync.record(document, prepared.anchor_from_source(4), updated_at=stamp + 15)
    assert (await sync.sync()).status == "同步成功"
    assert paths.count("/web/login/renewal") == 1
    assert paths.count("/api/skills/apikeyGet") == 2
    assert paths.count("/web/book/read") == 2

    # 5. 超过 10 分钟保鲜窗口时重新核对账号
    clock += 601.0
    paths.clear()
    sync.record(document, prepared.anchor_from_source(1), updated_at=stamp + 20)
    assert (await sync.sync()).status == "同步成功"
    assert "/web/login/renewal" not in paths
    assert paths.count("/api/skills/apikeyGet") == 1

    # 6. 窗口内遇认证失效且重试后仍返回 -2012：至多续期重试一次，最终判定会话失效并清理 attempt
    paths.clear()
    fail_read_once["mode"] = "always-2012"
    sync.record(document, prepared.anchor_from_source(2), updated_at=stamp + 25)
    assert (await sync.sync()).authentication_expired is True
    assert paths.count("/web/login/renewal") == 1
    assert paths.count("/web/book/read") == 2
    assert store.pending_position("reader", "1", attempt=True) is None

    # 7. 窗口内触发被动续期但续期后账号不匹配：拒绝重发并清理 attempt
    paths.clear()
    fail_read_once["mode"] = "-2012"
    account_mismatch_after_renewal = True
    renewal_seen_in_round = False
    sync.record(document, prepared.anchor_from_source(3), updated_at=stamp + 30)
    assert (await sync.sync()).authentication_expired is True
    assert paths.count("/web/login/renewal") == 1
    assert paths.count("/web/book/read") == 1
    assert store.pending_position("reader", "1", attempt=True) is None
    await provider.aclose()


async def test_write_context_cache_concurrent_fetch_and_3_to_4_request_budget(
    tmp_path: Path,
) -> None:
    """验证常态单次回传压降至 3–4 次请求、并发拉取进度与上下文、动态更新 pc 及异常/续期失效。"""
    import asyncio
    import json
    import time

    import httpx

    from weread_cli.account.credentials import Credentials
    from weread_cli.sync.position_sync import PositionSync
    from weread_cli.weread.chapter_protocol import encode_id
    from weread_cli.weread.constants import GATEWAY
    from weread_cli.weread.provider import WereadProvider

    wall_clock = time.time()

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
    sync = PositionSync(provider, store, book, clock=lambda: wall_clock)

    # 1. 首次写回：取消写前第二次冗余进度读取，gateway 仅写前 1 次 + 写后 1 次
    sync.record(doc2, prep2.anchor_from_source(1), updated_at=wall_clock - 10)
    assert (await sync.sync()).status == "同步成功"
    assert round_paths.count("/api/agent/gateway") == 2
    assert len(writes) == 1
    first_pc = writes[0]["pc"]
    first_ps = writes[0]["ps"]
    first_ct = writes[0]["ct"]
    assert isinstance(first_ct, int)

    # 2. 同章常态写回（上下文命中 + 保鲜窗口内免续期）：总计严格 3 次请求，保持初始化 pc 不变且仅推进 ct
    wall_clock += 15
    round_paths.clear()
    writes.clear()
    sync.record(doc2, prep2.anchor_from_source(3), updated_at=wall_clock - 1)
    assert (await sync.sync()).status == "同步成功"
    assert round_paths == ["/api/agent/gateway", "/web/book/read", "/api/agent/gateway"]
    assert len(writes) == 1
    assert writes[0]["ps"] == first_ps
    assert writes[0]["pc"] == first_pc
    second_ct = writes[0]["ct"]
    assert isinstance(second_ct, int) and second_ct > first_ct

    # 3. 切换新章（上下文未命中 + 保鲜窗口内）：严格 4 次请求，且写前进度与阅读页上下文真正并发
    wall_clock += 15
    round_paths.clear()
    writes.clear()
    enforce_concurrency = True
    gateway_arrived.clear()
    reader_arrived.clear()
    sync.record(doc3, prep3.anchor_from_source(2), updated_at=wall_clock - 1)
    outcome_ch3 = await sync.sync()
    enforce_concurrency = False
    assert outcome_ch3.status == "同步成功"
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
    assert "服务拒绝" in (await sync.sync()).status
    round_paths.clear()
    writes.clear()
    wall_clock += 5
    assert (await sync.sync(manual=True)).status == "同步成功"
    assert sum(1 for p in round_paths if p.startswith("/web/reader/")) == 1
    assert writes[0]["ps"] != ch3_ps
    await provider.aclose()


async def test_concurrent_first_writes_share_one_account_check_and_stale_retry_is_aborted(
    tmp_path: Path,
) -> None:
    """多书并发首次写回在锁内判重仅核对账号一次；重试准备期间若产生新阅读则中止重发旧报文。"""
    import asyncio
    import json
    import time

    import httpx

    from weread_cli.account.credentials import Credentials
    from weread_cli.sync.position_sync import PositionSync
    from weread_cli.weread.chapter_protocol import encode_id
    from weread_cli.weread.constants import GATEWAY
    from weread_cli.weread.provider import WereadProvider

    stamp = time.time() - 30
    clouds: dict[str, dict[str, int | float]] = {
        "1": {"chapterUid": 2, "chapterOffset": 0, "updateTime": stamp - 60, "progress": 20},
        "2": {"chapterUid": 2, "chapterOffset": 0, "updateTime": stamp - 60, "progress": 30},
    }
    renewals = 0
    account_checks = 0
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
        nonlocal renewals, account_checks, reject_book1_once
        if str(request.url) == GATEWAY:
            bid = str(json.loads(request.content)["bookId"])
            return httpx.Response(200, json={"bookId": bid, "book": clouds[bid]})
        path = request.url.path
        if path == "/api/skills/apikeyGet":
            account_checks += 1
            await asyncio.sleep(0)
            return httpx.Response(200, json={"apikey": "key"})
        if path == "/web/login/renewal":
            renewals += 1
            await asyncio.sleep(0)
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

    # 1. 两书并发首次写回：在 session.lock 内重检后仅核对一次账号
    outcome1, outcome2 = await asyncio.gather(sync1.sync(), sync2.sync())
    assert outcome1.status == "同步成功" and outcome2.status == "同步成功"
    assert renewals == 0 and account_checks == 1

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


async def test_stale_attempt_without_pending_adopts_newer_cloud_after_online_verify(
    tmp_path: Path,
) -> None:
    """无 pending 仅存旧 attempt 时，他端云端更晚仍应在线核实正文并采用远端、清理旧意图。"""
    import time

    import httpx

    from weread_cli.account.credentials import Credentials
    from weread_cli.sync.models import PendingPosition
    from weread_cli.sync.position_sync import PositionSync
    from weread_cli.weread.provider import WereadProvider

    book = Book("reader", "1", "书")
    local_doc = ChapterDocument(book, Chapter("2", "旧章"), "甲乙丙", "txt")
    remote_doc = ChapterDocument(book, Chapter("3", "新章"), "天地玄黄", "txt")
    stamp = time.time() - 60
    writes = 0

    def respond(request: httpx.Request) -> httpx.Response:
        """只允许官方进度读回，绝不触发任何写入请求。"""
        nonlocal writes
        if request.url.path == "/web/book/read":
            writes += 1
        assert request.url.path == "/api/agent/gateway"
        return httpx.Response(
            200,
            json={
                "bookId": "1",
                "book": {
                    "chapterUid": 3,
                    "chapterOffset": 2,
                    "updateTime": stamp + 30,
                    "progress": 40,
                },
            },
        )

    store = ProgressStore(tmp_path / "progress.sqlite3")
    anchor = prepare_document(local_doc.source, "txt").anchor_from_source(1)
    saved_local = store.save(local_doc, anchor, updated_at=stamp)
    store.start_attempt(PendingPosition("old-attempt", saved_local, 1))
    assert store.pending_position("reader", "1") is None
    assert store.pending_position("reader", "1", attempt=True) is not None

    provider = WereadProvider(
        Credentials(vid="reader", api_key="key"), httpx.MockTransport(respond)
    )
    sync = PositionSync(provider, store, book)
    sync.attach(remote_doc)
    outcome = await sync.sync()

    assert writes == 0
    assert outcome.remote is not None
    assert outcome.remote.chapter_uid == "3" and outcome.remote.chapter_offset == 2
    assert outcome.status == "已采用较新云端位置"
    assert store.pending_position("reader", "1", attempt=True) is None
    assert store.pending_position("reader", "1") is None
    adopted = store.load("reader", "1")
    assert adopted is not None and adopted.chapter_uid == "3" and adopted.updated_at == stamp + 30
    await provider.aclose()


async def test_stale_attempt_superseded_by_newer_position_new_time_or_manual_without_replaying_old_time(
    tmp_path: Path,
) -> None:
    """陈旧未匹配 attempt：同位置自动核实仍只读；新位置、全新在线时长或手动按 s 可放弃旧意图继续同步，旧待确认时长永不重放。"""
    import json
    import time
    from dataclasses import asdict

    import httpx

    from weread_cli.account.credentials import Credentials
    from weread_cli.storage.reading_time import TimeInterval
    from weread_cli.sync.models import PendingPosition
    from weread_cli.sync.position_sync import PositionSync
    from weread_cli.weread.provider import WereadProvider

    book = Book("reader", "1", "书")
    doc1 = ChapterDocument(book, Chapter("2", "章2"), "甲乙丙丁戊己庚辛", "txt")
    doc2 = ChapterDocument(book, Chapter("3", "章3"), "子丑寅卯辰巳午未", "txt")
    prep1 = prepare_document(doc1.source, "txt")
    prep2 = prepare_document(doc2.source, "txt")
    stamp = time.time() - 300
    cloud: dict[str, int | float] = {
        "chapterUid": 2,
        "chapterOffset": 0,
        "updateTime": stamp - 60,
        "progress": 25,
    }
    writes: list[dict[str, object]] = []
    return_unknown_next = False

    def respond(request: httpx.Request) -> httpx.Response:
        """按 return_unknown_next 返回空对象 unknown 或确认写回并更新云端。"""
        nonlocal return_unknown_next
        if request.url.path == "/api/agent/gateway":
            return httpx.Response(200, json={"bookId": "1", "book": dict(cloud)})
        if request.url.path == "/api/skills/apikeyGet":
            return httpx.Response(200, json={"apikey": "key"})
        if request.url.path == "/web/login/renewal":
            return httpx.Response(200, json={"succ": 1})
        if request.url.path == "/web/getConfig":
            return httpx.Response(200, json={"token": "timing-token"})
        if request.method == "GET":
            from weread_cli.weread.chapter_protocol import encode_id

            uid = "3" if request.url.path.endswith(f"k{encode_id('3')}") else "2"
            idx = 2 if uid == "3" else 1
            state = {
                "reader": {
                    "psvts": "state-1",
                    "bookInfo": {"bookId": "1", "version": 3},
                    "currentChapter": {"chapterUid": int(uid), "chapterIdx": idx},
                    "token": "timing-token",
                }
            }
            return httpx.Response(
                200, text=f"<script>window.__INITIAL_STATE__={json.dumps(state)};</script>"
            )
        body = json.loads(request.content)
        writes.append(body)
        if return_unknown_next:
            return_unknown_next = False
            return httpx.Response(200, json={})
        cloud.update(
            chapterUid=3 if body["ci"] == 2 else 2,
            chapterOffset=int(body["co"]),
            updateTime=time.time(),
        )
        return httpx.Response(200, json={"succ": 1})

    provider = WereadProvider(
        Credentials(vid="reader", skey="session", api_key="key"), httpx.MockTransport(respond)
    )
    store = ProgressStore(tmp_path / "progress.sqlite3")
    sync = PositionSync(provider, store, book)

    # 1. 第 1 轮时长同步遇 unknown（{}）：iv-1 记为 unknown，attempt 残留
    a1 = prep1.anchor_from_source(2)
    sync.record(doc1, a1, updated_at=stamp)
    store.time_checkpoint(
        "s1", TimeInterval("iv-1", "reader", "1", "2", 60.0, json.dumps(asdict(a1)))
    )
    return_unknown_next = True
    r1 = await sync.settle_time("iv-1", lambda: True)
    assert r1.time_status == "unknown"
    assert len(writes) == 1
    assert store.pending_position("reader", "1", attempt=True) is not None

    # 2. 同位置自动无时长纯核实：只读不重发，维持待确认，不伪造 receipt
    r_auto = await sync.sync()
    assert "待确认" in r_auto.status
    assert len(writes) == 1
    assert store.sync_receipt("reader", "1") is None
    assert store.pending_position("reader", "1", attempt=True) is not None

    # 3. 同位置携带全新在线时长区间 iv-2：放弃旧 attempt 并上传 iv-2；旧 iv-1 永不重放
    store.time_checkpoint(
        "s1", TimeInterval("iv-2", "reader", "1", "2", 60.0, json.dumps(asdict(a1)))
    )
    r2 = await sync.settle_time("iv-2", lambda: True)
    assert r2.time_status == "accepted"
    assert r2.status == "同步成功"
    assert len(writes) == 2
    assert writes[-1].get("rt") == 60
    intervals = {item.interval_id: item.status for item in store.time_intervals("reader", "1")}
    assert intervals["iv-1"] == "unknown"
    assert intervals["iv-2"] == "accepted"

    # 4. 再次构造陈旧未匹配 attempt 后翻页到新位置（自动同步，无新时长）：放弃旧 attempt 并同步新位置
    a2 = prep1.anchor_from_source(4)
    sync.record(doc1, a2, updated_at=stamp + 60)
    return_unknown_next = True
    r3 = await sync.sync()
    assert "待确认" in r3.status
    assert store.pending_position("reader", "1", attempt=True) is not None
    a3 = prep2.anchor_from_source(3)
    sync.record(doc2, a3, updated_at=stamp + 120)
    r4 = await sync.sync()
    assert r4.status == "同步成功"
    assert cloud["chapterUid"] == 3 and cloud["chapterOffset"] == 3
    assert store.pending_position("reader", "1", attempt=True) is None
    assert store.pending_position("reader", "1") is None

    # 5. 同位置未匹配 attempt，用户手动按 s（manual=True）放弃旧意图并继续同步成功
    a4 = prep2.anchor_from_source(5)
    sync.record(doc2, a4, updated_at=stamp + 180)
    return_unknown_next = True
    assert "待确认" in (await sync.sync()).status
    r5 = await sync.sync(manual=True)
    assert r5.status == "同步成功"
    assert cloud["chapterOffset"] == 5
    assert store.pending_position("reader", "1", attempt=True) is None

    # 6. 无 pending 仅残留旧 attempt 时，用户手动按 s（manual=True）也能放弃旧意图并同步当前本地位置
    a5 = prep2.anchor_from_source(6)
    saved_no_pending = store.save(doc2, a5, updated_at=stamp + 240)
    store.start_attempt(PendingPosition("orphan-manual", saved_no_pending, 6))
    assert store.pending_position("reader", "1") is None
    r6 = await sync.sync(manual=True)
    assert r6.status == "同步成功"
    assert cloud["chapterOffset"] == 6
    assert store.pending_position("reader", "1", attempt=True) is None
    await provider.aclose()


async def test_legacy_database_stale_cross_chapter_attempt_self_heals_without_migration(
    tmp_path: Path,
) -> None:
    """历史数据库残留跨章旧 attempt（未修库、未改表结构）在首次自动同步核实后无损自愈。"""
    import json
    import sqlite3
    import time

    import httpx

    from weread_cli.account.credentials import Credentials
    from weread_cli.sync.models import PendingPosition
    from weread_cli.sync.position_sync import PositionSync
    from weread_cli.weread.provider import WereadProvider

    book = Book("reader", "3300083732", "书")
    ch31 = ChapterDocument(book, Chapter("31", "章31"), "甲乙丙丁戊己庚辛", "txt")
    ch32 = ChapterDocument(book, Chapter("32", "章32"), "子丑寅卯辰巳午未", "txt")
    prep31 = prepare_document(ch31.source, "txt")
    prep32 = prepare_document(ch32.source, "txt")
    stamp = time.time() - 120
    db_path = tmp_path / "legacy_progress.sqlite3"

    # 模拟历史数据库已残留的跨章停滞现场：ch31 的未匹配 attempt + ch32 的新 pending
    legacy_store = ProgressStore(db_path)
    pos31 = legacy_store.save(ch31, prep31.anchor_from_source(3), updated_at=stamp - 60)
    stale_attempt = PendingPosition("legacy-attempt-31", pos31, 3)
    legacy_store.save(ch32, prep32.anchor_from_source(4), updated_at=stamp, sync_offset=4)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO position_sync VALUES (?, ?, 'attempt', ?)",
            ("reader", "3300083732", stale_attempt.encode()),
        )

    cloud: dict[str, int | float] = {
        "chapterUid": 31,
        "chapterOffset": 1,
        "updateTime": stamp - 180,
        "progress": 50,
    }

    def respond(request: httpx.Request) -> httpx.Response:
        """响应旧库恢复后的进度查询与 ch32 写回。"""
        if request.url.path == "/api/agent/gateway":
            return httpx.Response(200, json={"bookId": "3300083732", "book": dict(cloud)})
        if request.url.path == "/api/skills/apikeyGet":
            return httpx.Response(200, json={"apikey": "key"})
        if request.url.path == "/web/login/renewal":
            return httpx.Response(200, json={"succ": 1})
        if request.method == "GET":
            state = {
                "reader": {
                    "psvts": "state-32",
                    "bookInfo": {"bookId": "3300083732", "version": 1},
                    "currentChapter": {"chapterUid": 32, "chapterIdx": 2},
                }
            }
            return httpx.Response(
                200, text=f"<script>window.__INITIAL_STATE__={json.dumps(state)};</script>"
            )
        body = json.loads(request.content)
        cloud.update(chapterUid=32, chapterOffset=int(body["co"]), updateTime=time.time())
        return httpx.Response(200, json={"succ": 1})

    # 以全新实例重开原库：不修库、不改表结构，首次自动同步直接自愈
    reopened = ProgressStore(db_path)
    provider = WereadProvider(
        Credentials(vid="reader", skey="session", api_key="key"), httpx.MockTransport(respond)
    )
    sync = PositionSync(provider, reopened, book)
    sync.attach(ch32)
    outcome = await sync.sync()
    assert outcome.status == "同步成功"
    assert cloud["chapterUid"] == 32 and cloud["chapterOffset"] == 4
    assert reopened.pending_position("reader", "3300083732", attempt=True) is None
    assert reopened.pending_position("reader", "3300083732") is None
    assert reopened.sync_receipt("reader", "3300083732") is not None
    await provider.aclose()


async def test_confirmed_write_readback_lag_rechecks_bounded_twice_and_unknown_skips_recheck(
    tmp_path: Path,
) -> None:
    """写回 confirmed 首次读回未匹配时按 (0.3s, 0.7s) 至多只读复核 2 次；unknown 不执行额外延迟复核。"""
    import json
    import time

    import httpx

    from weread_cli.account.credentials import Credentials
    from weread_cli.sync.position_sync import PositionSync
    from weread_cli.weread.provider import WereadProvider

    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        """记录实际延迟秒数，避免单测空等真实墙钟时间。"""
        sleeps.append(delay)

    book = Book("reader", "1", "书")
    doc = ChapterDocument(book, Chapter("2", "章"), "甲乙丙丁戊己", "txt")
    prep = prepare_document(doc.source, "txt")
    stamp = time.time() - 120
    cloud: dict[str, int | float] = {
        "chapterUid": 2,
        "chapterOffset": 0,
        "updateTime": stamp - 60,
        "progress": 20,
    }
    mode = "lag-match"
    pending_cloud_update: dict[str, int | float] | None = None
    readbacks_after_write = 0
    writes = 0

    def respond(request: httpx.Request) -> httpx.Response:
        """按 mode 控制读回滞后第 2 次匹配、持续不匹配与 unknown 响应。"""
        nonlocal pending_cloud_update, readbacks_after_write, writes
        if request.url.path == "/api/agent/gateway":
            if writes > 0:
                readbacks_after_write += 1
                if (
                    mode == "lag-match"
                    and pending_cloud_update is not None
                    and readbacks_after_write >= 2
                ) or (
                    mode == "lag-match-second"
                    and pending_cloud_update is not None
                    and readbacks_after_write >= 3
                ):
                    cloud.update(pending_cloud_update)
                    pending_cloud_update = None
            return httpx.Response(200, json={"bookId": "1", "book": dict(cloud)})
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
                }
            }
            return httpx.Response(
                200, text=f"<script>window.__INITIAL_STATE__={json.dumps(state)};</script>"
            )
        writes += 1
        body = json.loads(request.content)
        if mode == "unknown":
            return httpx.Response(200, json={})
        if mode in ("lag-match", "lag-match-second"):
            pending_cloud_update = {
                "chapterUid": 2,
                "chapterOffset": int(body["co"]),
                "updateTime": time.time(),
            }
        return httpx.Response(200, json={"succ": 1})

    provider = WereadProvider(
        Credentials(vid="reader", skey="session", api_key="key"), httpx.MockTransport(respond)
    )
    store = ProgressStore(tmp_path / "progress.sqlite3")
    sync = PositionSync(provider, store, book, sleep=fake_sleep)

    # 1. confirmed 写回 + 首次读回未匹配 + 300ms 后第 2 次读回匹配 -> 当轮完成并保存回执，仅写 1 次
    sync.record(doc, prep.anchor_from_source(2), updated_at=stamp)
    outcome1 = await sync.sync()
    assert outcome1.status == "同步成功"
    assert writes == 1
    assert readbacks_after_write == 2
    assert sleeps == [0.3]
    assert store.pending_position("reader", "1", attempt=True) is None
    assert store.sync_receipt("reader", "1") is not None

    # 1b. confirmed 写回 + 前两次读回均滞后 + 700ms 后第 3 次读回匹配 -> 最多退避 2 次完成，不重发写请求
    mode = "lag-match-second"
    writes = 0
    readbacks_after_write = 0
    sleeps.clear()
    sync.record(doc, prep.anchor_from_source(3), updated_at=stamp + 15)
    outcome1b = await sync.sync()
    assert outcome1b.status == "同步成功"
    assert writes == 1
    assert readbacks_after_write == 3
    assert sleeps == [0.3, 0.7]
    assert store.pending_position("reader", "1", attempt=True) is None

    # 2. confirmed 写回 + 三次读回均未匹配 -> 依次退避 300ms、700ms 仅复核 2 次，不重发写请求
    mode = "lag-still-mismatch"
    writes = 0
    readbacks_after_write = 0
    sleeps.clear()
    sync.record(doc, prep.anchor_from_source(4), updated_at=stamp + 30)
    outcome2 = await sync.sync()
    assert "待确认" in outcome2.status
    assert writes == 1
    assert readbacks_after_write == 3
    assert sleeps == [0.3, 0.7]
    assert store.pending_position("reader", "1", attempt=True) is not None

    # 3. unknown 写回 + 首次读回未匹配 -> 不执行额外延迟复核（仅读回 1 次）
    mode = "unknown"
    writes = 0
    readbacks_after_write = 0
    sleeps.clear()
    sync.record(doc, prep.anchor_from_source(5), updated_at=stamp + 60)
    outcome3 = await sync.sync()
    assert "待确认" in outcome3.status
    assert writes == 1
    assert readbacks_after_write == 1
    assert sleeps == []
    await provider.aclose()


async def test_unconfirmed_and_superseded_logs_carry_sanitized_diagnostics_without_leaking_secrets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """未核实与放弃意图告警均含完整结构化诊断字段，绝不泄露响应值、凭据、书名、章节名或正文。"""
    import json
    import time

    import httpx

    from weread_cli.account.credentials import Credentials
    from weread_cli.core import diagnostics
    from weread_cli.sync.position_sync import PositionSync
    from weread_cli.weread.provider import WereadProvider

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    assert diagnostics.configure(level="warning")

    async def fast_sleep(_delay: float) -> None:
        """跳过读回复核真实墙钟等待。"""

    book = Book("reader", "b1", "隐私书名_SECRET")
    doc = ChapterDocument(book, Chapter("2", "隐私章节_SECRET"), "隐私正文甲乙丙丁戊己", "txt")
    prep = prepare_document(doc.source, "txt")
    stamp = time.time() - 120
    cloud: dict[str, int | float] = {
        "chapterUid": 2,
        "chapterOffset": 1,
        "updateTime": stamp - 60,
        "progress": 20,
    }
    write_response_mode = "unknown-dict"

    def respond(request: httpx.Request) -> httpx.Response:
        """按 write_response_mode 返回带敏感值的 unknown 或 confirmed 响应，且云端保持旧坐标。"""
        if request.url.path == "/api/agent/gateway":
            return httpx.Response(200, json={"bookId": "b1", "book": dict(cloud)})
        if request.url.path == "/api/skills/apikeyGet":
            return httpx.Response(200, json={"apikey": "SECRET_APIKEY"})
        if request.url.path == "/web/login/renewal":
            return httpx.Response(200, json={"succ": 1})
        if request.method == "GET":
            state = {
                "reader": {
                    "psvts": "SECRET_PSVTS",
                    "bookInfo": {"bookId": "b1", "version": 3},
                    "currentChapter": {"chapterUid": 2, "chapterIdx": 1},
                }
            }
            return httpx.Response(
                200, text=f"<script>window.__INITIAL_STATE__={json.dumps(state)};</script>"
            )
        if write_response_mode == "unknown-dict":
            return httpx.Response(
                200,
                json={"zKey": "SECRET_RESP_VAL_Z", "aKey": "SECRET_RESP_VAL_A"},
            )
        return httpx.Response(200, json={"succ": 1, "extra": "SECRET_CONFIRMED_VAL"})

    provider = WereadProvider(
        Credentials(vid="reader", skey="SECRET_SKEY", api_key="SECRET_APIKEY"),
        httpx.MockTransport(respond),
    )
    store = ProgressStore(tmp_path / "progress.sqlite3")
    sync = PositionSync(provider, store, book, sleep=fast_sleep)

    # 1. 写回 unknown（缺 succ 且含敏感值）-> sync.position.unconfirmed
    sync.record(doc, prep.anchor_from_source(4), updated_at=stamp)
    await sync.sync()

    # 2. 同位置自动核实 -> sync.position.unconfirmed (attempt_unmatched)
    await sync.sync()

    # 3. 翻页到新位置 -> sync.position.attempt_superseded (newer_position) + 写回 confirmed 但读回未匹配 -> sync.position.unconfirmed (readback_mismatch)
    write_response_mode = "confirmed-mismatch"
    sync.record(doc, prep.anchor_from_source(6), updated_at=stamp + 30)
    await sync.sync()
    await provider.aclose()

    content = (tmp_path / ".local/state/weread-cli/weread.log").read_text()
    for sensitive in (
        "隐私书名_SECRET",
        "隐私章节_SECRET",
        "隐私正文",
        "SECRET_RESP_VAL_Z",
        "SECRET_RESP_VAL_A",
        "SECRET_CONFIRMED_VAL",
        "SECRET_SKEY",
        "SECRET_APIKEY",
        "SECRET_PSVTS",
    ):
        assert sensitive not in content

    records = [json.loads(line.split(" ", 3)[3]) for line in content.splitlines() if line.strip()]
    unconfirmed = [rec for rec in records if rec.get("stage") == "sync.position.unconfirmed"]
    superseded = [rec for rec in records if rec.get("stage") == "sync.position.attempt_superseded"]

    assert len(unconfirmed) == 3
    # 第 1 条：写回 unknown (missing_succ)
    assert unconfirmed[0]["write_result"] == "unknown"
    assert unconfirmed[0]["http_status"] == 200
    assert unconfirmed[0]["reason"] == "missing_succ"
    assert unconfirmed[0]["response_keys"] == ["aKey", "zKey"]
    assert unconfirmed[0]["expected_chapter_uid"] == "2"
    assert unconfirmed[0]["expected_offset"] == 4
    assert unconfirmed[0]["cloud_chapter_uid"] == "2"
    assert unconfirmed[0]["cloud_offset"] == 1

    # 第 2 条：同位置自动核实未匹配
    assert unconfirmed[1]["write_result"] is None
    assert unconfirmed[1]["http_status"] is None
    assert unconfirmed[1]["reason"] == "attempt_unmatched"
    assert unconfirmed[1]["response_keys"] == []
    assert unconfirmed[1]["expected_chapter_uid"] == "2"
    assert unconfirmed[1]["expected_offset"] == 4
    assert unconfirmed[1]["cloud_chapter_uid"] == "2"
    assert unconfirmed[1]["cloud_offset"] == 1

    # 放弃旧意图告警
    assert len(superseded) == 1
    assert superseded[0]["write_result"] is None
    assert superseded[0]["http_status"] is None
    assert superseded[0]["reason"] == "newer_position"
    assert superseded[0]["response_keys"] == []
    assert superseded[0]["expected_chapter_uid"] == "2"
    assert superseded[0]["expected_offset"] == 4
    assert superseded[0]["cloud_chapter_uid"] == "2"
    assert superseded[0]["cloud_offset"] == 1

    # 第 3 条：写回 confirmed 但复核后读回仍未匹配
    assert unconfirmed[2]["write_result"] == "confirmed"
    assert unconfirmed[2]["http_status"] == 200
    assert unconfirmed[2]["reason"] == "readback_mismatch"
    assert unconfirmed[2]["response_keys"] == ["extra", "succ"]
    assert unconfirmed[2]["expected_chapter_uid"] == "2"
    assert unconfirmed[2]["expected_offset"] == 6
    assert unconfirmed[2]["cloud_chapter_uid"] == "2"
    assert unconfirmed[2]["cloud_offset"] == 1


async def test_blocked_position_unblocks_on_page_flip_chapter_switch_and_clears_on_adopt(
    tmp_path: Path,
) -> None:
    """翻页或切章产生新位置不再命中旧阻塞，核实成功或手动重试采用云端后清理陈旧阻塞记录。"""
    import json
    import time

    import httpx

    from weread_cli.account.credentials import Credentials
    from weread_cli.sync.position_sync import PositionSync
    from weread_cli.weread.chapter_protocol import encode_id
    from weread_cli.weread.constants import GATEWAY
    from weread_cli.weread.provider import WereadProvider

    book = Book("reader", "1", "书")
    doc2 = ChapterDocument(book, Chapter("2", "二章"), "甲乙丙丁戊", "txt")
    doc3 = ChapterDocument(book, Chapter("3", "三章"), "己庚辛壬癸", "txt")
    prep2 = prepare_document(doc2.source, "txt")
    prep3 = prepare_document(doc3.source, "txt")
    stamp = time.time() - 300
    cloud: dict[str, int | float] = {
        "chapterUid": 2,
        "chapterOffset": 0,
        "updateTime": stamp - 120,
        "progress": 20,
    }
    reject_writes = True
    writes: list[dict[str, object]] = []
    encoded_ch3 = encode_id("3")

    def respond(request: httpx.Request) -> httpx.Response:
        """受控网关与写回桩，按阶段切换拒绝或云端领先。"""
        if str(request.url) == GATEWAY:
            return httpx.Response(200, json={"bookId": "1", "book": cloud})
        if request.url.path == "/api/skills/apikeyGet":
            return httpx.Response(200, json={"apikey": "key"})
        if request.url.path == "/web/login/renewal":
            return httpx.Response(200, json={"succ": 1})
        if request.method == "GET":
            uid = 3 if request.url.path.endswith(f"k{encoded_ch3}") else 2
            state = {
                "reader": {
                    "psvts": f"state-{uid}",
                    "bookInfo": {"bookId": "1", "version": 3},
                    "currentChapter": {"chapterUid": uid, "chapterIdx": uid - 1},
                }
            }
            return httpx.Response(
                200, text=f"<script>window.__INITIAL_STATE__={json.dumps(state)};</script>"
            )
        body = json.loads(request.content)
        writes.append(body)
        if reject_writes:
            return httpx.Response(200, json={"succ": 0})
        cloud.update(
            chapterUid=3 if body["c"] == encoded_ch3 else 2,
            chapterOffset=int(body["co"]),
            updateTime=time.time(),
        )
        return httpx.Response(200, json={"succ": 1})

    provider = WereadProvider(
        Credentials(vid="reader", skey="session", api_key="key"),
        httpx.MockTransport(respond),
    )
    store = ProgressStore(tmp_path / "progress.sqlite3")
    sync = PositionSync(provider, store, book)
    sync.attach(doc2)
    sync.attach(doc3)

    # 1. 第 2 章位置 1 触发拒绝阻塞；同位置自动重试不重打服务端。
    sync.record(doc2, prep2.anchor_from_source(1), updated_at=stamp)
    blocked_p1 = store.pending_position("reader", "1")
    assert blocked_p1 is not None
    assert "服务拒绝" in (await sync.sync()).status
    assert store.sync_blocked(blocked_p1) is True
    assert len(writes) == 1
    assert "服务拒绝" in (await sync.sync()).status
    assert len(writes) == 1

    # 2. 同章翻页到位置 3 -> 不再命中旧阻塞，核实成功后清理陈旧阻塞记录。
    reject_writes = False
    sync.record(doc2, prep2.anchor_from_source(3), updated_at=stamp + 10)
    assert (await sync.sync()).status == "同步成功"
    assert len(writes) == 2
    assert store.sync_blocked(blocked_p1) is False

    # 3. 再次在位置 3 触发拒绝，随后切章到第 3 章位置 2 -> 不再命中旧阻塞并核实清理。
    reject_writes = True
    sync.record(doc2, prep2.anchor_from_source(3), updated_at=stamp + 20)
    blocked_p3 = store.pending_position("reader", "1")
    assert blocked_p3 is not None
    await sync.sync()
    assert store.sync_blocked(blocked_p3) is True
    reject_writes = False
    sync.record(doc3, prep3.anchor_from_source(2), updated_at=stamp + 30)
    assert (await sync.sync()).status == "同步成功"
    assert len(writes) == 4
    assert store.sync_blocked(blocked_p3) is False

    # 4. 第 3 章位置 2 再次触发拒绝，随后他端云端更晚 -> 手动按 s 越过阻塞并采用云端，清理陈旧阻塞记录。
    reject_writes = True
    sync.record(doc3, prep3.anchor_from_source(2), updated_at=stamp + 40)
    blocked_ch3 = store.pending_position("reader", "1")
    assert blocked_ch3 is not None
    await sync.sync()
    assert store.sync_blocked(blocked_ch3) is True
    cloud.update(chapterUid=3, chapterOffset=4, updateTime=stamp + 200)
    adopted = await sync.sync(manual=True)
    assert adopted.remote is not None
    assert adopted.status == "已采用较新云端位置"
    assert store.sync_blocked(blocked_ch3) is False
    await provider.aclose()


async def test_no_pending_stale_attempt_with_newer_blocked_local_uses_local_offset_without_refetch(
    tmp_path: Path,
) -> None:
    """无 pending 仅存旧 attempt 且本地已推进到被拒新位置时，应按本地位置偏移命中阻塞而不误用旧偏移或重拉正文。"""
    import time

    import httpx

    from weread_cli.account.credentials import Credentials
    from weread_cli.sync.models import PendingPosition
    from weread_cli.sync.position_sync import PositionSync
    from weread_cli.weread.constants import GATEWAY
    from weread_cli.weread.provider import WereadProvider

    book = Book("reader", "1", "书")
    # 故意标记 from_cache=True：若阻塞检查误用旧 attempt.offset 漏判，
    # 后续 _prepare_send_event 会因无法信任缓存正文而额外发起目录与章节拉取请求。
    doc = ChapterDocument(book, Chapter("2", "二章"), "甲😀乙丙丁", "txt", from_cache=True)
    prepared = prepare_document(doc.source, "txt")
    stamp = time.time() - 120
    cloud: dict[str, int | float] = {
        "chapterUid": 2,
        "chapterOffset": 0,
        "updateTime": stamp - 120,
        "progress": 20,
    }
    requests: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """记录所有出站请求；只允许核实旧 attempt 的单次云端进度查询。"""
        requests.append(f"{request.method} {request.url.path}")
        if str(request.url) == GATEWAY:
            return httpx.Response(200, json={"bookId": "1", "book": cloud})
        raise AssertionError(f"不应触发额外网络请求: {request.method} {request.url}")

    store = ProgressStore(tmp_path / "progress.sqlite3")
    pos_old = store.save(doc, prepared.anchor_from_source(1), updated_at=stamp - 60)
    stale_attempt = PendingPosition("stale-attempt", pos_old, 1)
    store.start_attempt(stale_attempt)
    # 推进到本地更新位置（"丙" 的 UTF-16 源偏移为 4）且不写入 pending，并预设该位置被服务拒绝阻塞。
    pos_new = store.save(doc, prepared.anchor_from_source(3), updated_at=stamp)
    store.block_sync(PendingPosition("blocked-new", pos_new, 4))
    assert store.pending_position("reader", "1") is None
    assert store.pending_position("reader", "1", attempt=True) == stale_attempt

    provider = WereadProvider(
        Credentials(vid="reader", skey="session", api_key="key"),
        httpx.MockTransport(respond),
    )
    sync = PositionSync(provider, store, book)
    sync.attach(doc)

    outcome = await sync.sync()
    assert outcome.notice_level == "error"
    assert "服务拒绝" in outcome.status
    assert store.pending_position("reader", "1", attempt=True) is None
    assert requests == ["POST /api/agent/gateway"]
    await provider.aclose()


async def test_write_context_initializes_pc_without_future_offset_and_keeps_pc_fixed_with_official_rn_range(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """初始化写回上下文须直接编码当前秒（避免 +1 导致首帧 ct < pc 倒挂），缓存复用期间保持 pc 固定仅推进 ct/ts，且 rn 落在 0..999。"""
    import json
    import time

    import httpx

    from weread_cli.account.credentials import Credentials
    from weread_cli.storage.reading_time import TimeInterval
    from weread_cli.sync.position_sync import PositionSync
    from weread_cli.weread.chapter_protocol import encode_id
    from weread_cli.weread.provider import WereadProvider

    book = Book("reader", "1", "书")
    doc = ChapterDocument(book, Chapter("2", "二章"), "甲乙丙丁戊己庚辛壬癸", "txt")
    prep = prepare_document(doc.source, "txt")
    wall = [1_796_268_000.0]
    cloud: dict[str, int | float] = {
        "chapterUid": 2,
        "chapterOffset": 0,
        "updateTime": int(wall[0] - 120),
        "progress": 20,
    }
    writes: list[dict[str, object]] = []

    monkeypatch.setattr(time, "time", lambda: wall[0])

    def respond(request: httpx.Request) -> httpx.Response:
        """返回与当前墙钟同秒的 psvts，记录所有 /web/book/read 报文。"""
        if request.url.path == "/api/agent/gateway":
            return httpx.Response(200, json={"bookId": "1", "book": dict(cloud)})
        if request.url.path == "/api/skills/apikeyGet":
            return httpx.Response(200, json={"apikey": "key"})
        if request.url.path == "/web/login/renewal":
            return httpx.Response(200, json={"succ": 1})
        if request.method == "GET":
            state = {
                "reader": {
                    "psvts": encode_id(str(int(wall[0]))),
                    "pclts": 0,
                    "token": "tok-1",
                    "bookInfo": {"bookId": "1", "version": 3},
                    "currentChapter": {"chapterUid": 2, "chapterIdx": 1},
                }
            }
            return httpx.Response(
                200, text=f"<script>window.__INITIAL_STATE__={json.dumps(state)};</script>"
            )
        body = json.loads(request.content)
        writes.append(body)
        cloud.update(chapterOffset=int(body["co"]), updateTime=int(body["ct"]))
        return httpx.Response(200, json={"succ": 1, "synckey": int(body["ct"])})

    provider = WereadProvider(
        Credentials(vid="reader", skey="session", api_key="key"),
        httpx.MockTransport(respond),
        tmp_path / "cache",
    )
    store = ProgressStore(tmp_path / "progress.sqlite3")
    sync = PositionSync(provider, store, book, clock=lambda: wall[0])

    for index in range(6):
        saved = sync.record(doc, prep.anchor_from_source(index + 1), updated_at=wall[0] - 5)
        interval = TimeInterval(f"iv-{index}", "reader", "1", "2", 60.0, anchor=saved.anchor.run_id)
        store.time_checkpoint("sess-1", interval)
        outcome = await sync.settle_time(interval.interval_id, lambda: True)
        assert outcome.time_status == "accepted"
        wall[0] += 60.0

    await provider.aclose()
    assert len(writes) == 6
    assert writes[0]["pc"] == encode_id(str(writes[0]["ct"]))
    assert writes[0]["pc"] == writes[0]["ps"]
    assert all(item["ps"] == writes[0]["ps"] for item in writes)
    assert all(item["pc"] == writes[0]["pc"] for item in writes)
    assert [item["ct"] for item in writes] == [1_796_268_000 + i * 60 for i in range(6)]
    assert all(isinstance(item["rn"], int) and 0 <= item["rn"] < 1000 for item in writes)


async def test_same_page_lagged_readback_update_time_does_not_write_stale_receipt_or_trigger_cloud_reload(
    tmp_path: Path,
) -> None:
    """同页时长同步写后读回返回旧 updateTime 时不得保存陈旧回执，下轮读到新时间后正常上传而不触发云端重载。"""
    import json

    import httpx

    from weread_cli.account.credentials import Credentials
    from weread_cli.storage.reading_time import TimeInterval
    from weread_cli.sync.position_sync import PositionSync
    from weread_cli.weread.provider import WereadProvider

    async def fast_sleep(_delay: float) -> None:
        """跳过退避复核真实等待。"""

    book = Book("reader", "3300083732", "书")
    doc = ChapterDocument(book, Chapter("32", "三十二章"), "天地玄黄宇宙洪荒日月盈昃", "txt")
    prep = prepare_document(doc.source, "txt")
    wall = [1_796_268_000.0]

    committed: dict[str, int | float] = {
        "chapterUid": 32,
        "chapterOffset": 1,
        "updateTime": int(wall[0] - 120),
        "progress": 20,
    }
    visible = dict(committed)
    stale_reads_left = 0
    write_count = 0

    def respond(request: httpx.Request) -> httpx.Response:
        """第 2 轮同页写入后持续滞后 3 次读回（超过 2 次复核），第 3 轮开头才可见新 updateTime。"""
        nonlocal stale_reads_left, write_count
        if request.url.path == "/api/agent/gateway":
            if stale_reads_left > 0:
                stale_reads_left -= 1
                return httpx.Response(200, json={"bookId": book.book_id, "book": dict(visible)})
            visible.update(committed)
            return httpx.Response(200, json={"bookId": book.book_id, "book": dict(visible)})
        if request.url.path == "/api/skills/apikeyGet":
            return httpx.Response(200, json={"apikey": "key"})
        if request.url.path == "/web/login/renewal":
            return httpx.Response(200, json={"succ": 1})
        if request.method == "GET":
            state = {
                "reader": {
                    "psvts": "state-32",
                    "pclts": 0,
                    "token": "tok-32",
                    "bookInfo": {"bookId": book.book_id, "version": 1},
                    "currentChapter": {"chapterUid": 32, "chapterIdx": 1},
                }
            }
            return httpx.Response(
                200, text=f"<script>window.__INITIAL_STATE__={json.dumps(state)};</script>"
            )
        body = json.loads(request.content)
        write_count += 1
        committed.update(chapterOffset=int(body["co"]), updateTime=int(body["ct"]))
        if write_count == 2:
            # 写后首读 + 2 次复核共 3 次读回均见旧 updateTime，第 3 轮读回才追平。
            stale_reads_left = 3
        else:
            visible.update(committed)
        return httpx.Response(200, json={"succ": 1, "synckey": int(body["ct"])})

    provider = WereadProvider(
        Credentials(vid="reader", skey="session", api_key="key"),
        httpx.MockTransport(respond),
        tmp_path / "cache",
    )
    store = ProgressStore(tmp_path / "progress.sqlite3")
    sync = PositionSync(provider, store, book, clock=lambda: wall[0], sleep=fast_sleep)

    saved = sync.record(doc, prep.anchor_from_source(4), updated_at=wall[0])

    wall[0] += 30.0
    iv1 = TimeInterval("lag-1", "reader", book.book_id, "32", 60.0, anchor=saved.anchor.run_id)
    store.time_checkpoint("sess-1", iv1)
    o1 = await sync.settle_time(iv1.interval_id, lambda: True)
    assert o1.time_status == "accepted"
    assert o1.remote is None

    # 第 2 轮同页滞后：不得写入陈旧回执并应保留 attempt 供下轮核实。
    wall[0] += 60.0
    iv2 = TimeInterval("lag-2", "reader", book.book_id, "32", 60.0, anchor=saved.anchor.run_id)
    store.time_checkpoint("sess-1", iv2)
    o2 = await sync.settle_time(iv2.interval_id, lambda: True)
    assert o2.time_status == "accepted"
    assert store.pending_position("reader", book.book_id, attempt=True) is not None

    # 第 3 轮同页：先核实旧 attempt 写入最新回执，再正常上传第 3 轮 60s，绝不误判为他端云端重载。
    wall[0] += 60.0
    iv3 = TimeInterval("lag-3", "reader", book.book_id, "32", 60.0, anchor=saved.anchor.run_id)
    store.time_checkpoint("sess-1", iv3)
    o3 = await sync.settle_time(iv3.interval_id, lambda: True)
    assert o3.remote is None
    assert o3.time_status == "accepted"
    assert write_count == 3
    await provider.aclose()


async def test_same_anchor_newer_cloud_adopts_in_place_without_reload_and_uploads_reading_time(
    tmp_path: Path,
) -> None:
    """云端时间戳较新但章节与阅读锚点完全一致时，应原地更新本地时间与回执、不返回 remote 且继续上传 60s 时长。"""
    import json

    import httpx

    from weread_cli.account.credentials import Credentials
    from weread_cli.storage.reading_time import TimeInterval
    from weread_cli.sync.position_sync import PositionSync
    from weread_cli.weread.provider import WereadProvider

    book = Book("reader", "1", "书")
    doc = ChapterDocument(book, Chapter("2", "二章"), "甲乙丙丁戊己庚辛", "txt")
    prep = prepare_document(doc.source, "txt")
    wall = [1_796_268_200.0]

    # 本地停在 offset=3、updated_at=T0；云端同样在 offset=3，但 updated_at=T0+40 且无匹配回执。
    cloud: dict[str, int | float] = {
        "chapterUid": 2,
        "chapterOffset": 3,
        "updateTime": int(wall[0] - 20),
        "progress": 30,
    }
    writes: list[dict[str, object]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """支持进度读写与上下文获取，记录写回报文。"""
        if request.url.path == "/api/agent/gateway":
            return httpx.Response(200, json={"bookId": "1", "book": dict(cloud)})
        if request.url.path == "/api/skills/apikeyGet":
            return httpx.Response(200, json={"apikey": "key"})
        if request.url.path == "/web/login/renewal":
            return httpx.Response(200, json={"succ": 1})
        if request.method == "GET":
            state = {
                "reader": {
                    "psvts": "state-2",
                    "pclts": 0,
                    "token": "tok-2",
                    "bookInfo": {"bookId": "1", "version": 1},
                    "currentChapter": {"chapterUid": 2, "chapterIdx": 1},
                }
            }
            return httpx.Response(
                200, text=f"<script>window.__INITIAL_STATE__={json.dumps(state)};</script>"
            )
        body = json.loads(request.content)
        writes.append(body)
        cloud.update(chapterOffset=int(body["co"]), updateTime=int(body["ct"]))
        return httpx.Response(200, json={"succ": 1, "synckey": int(body["ct"])})

    provider = WereadProvider(
        Credentials(vid="reader", skey="session", api_key="key"),
        httpx.MockTransport(respond),
        tmp_path / "cache",
    )
    store = ProgressStore(tmp_path / "progress.sqlite3")
    sync = PositionSync(provider, store, book, clock=lambda: wall[0])
    sync.attach(doc)
    saved = store.save(doc, prep.anchor_from_source(3), updated_at=wall[0] - 60)

    # 1. 纯位置同步（无时长）：原地采用后直接完成，不发写回、不返回 remote。
    sync.record(doc, prep.anchor_from_source(3), updated_at=wall[0] - 60)
    pos_outcome = await sync.sync()
    assert pos_outcome.remote is None
    assert pos_outcome.status == "同步成功"
    assert writes == []
    reloaded_local = store.load("reader", "1")
    assert reloaded_local is not None and reloaded_local.updated_at == float(cloud["updateTime"])
    assert store.sync_receipt("reader", "1") is not None

    # 2. 带 60s 在线时长同步：云端同锚点再次推进时间戳后，原地更新并继续上传本轮 60s，不触发 remote 重载。
    cloud["updateTime"] = int(wall[0] - 5)
    interval = TimeInterval("in-place-60", "reader", "1", "2", 60.0, anchor=saved.anchor.run_id)
    store.time_checkpoint("sess-1", interval)
    time_outcome = await sync.settle_time(interval.interval_id, lambda: True)
    assert time_outcome.remote is None
    assert time_outcome.time_status == "accepted"
    assert len(writes) == 1
    assert writes[0]["rt"] == 60
    await provider.aclose()


async def test_unconfirmed_and_unknown_time_logs_include_sanitized_context_diagnostics(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """sync.position.unconfirmed 与 sync.reading_time.unknown 均记录脱敏上下文诊断字段且不泄露敏感值。"""
    import json

    import httpx

    from weread_cli.account.credentials import Credentials
    from weread_cli.core import diagnostics
    from weread_cli.storage.reading_time import TimeInterval
    from weread_cli.sync.position_sync import PositionSync
    from weread_cli.weread.provider import WereadProvider

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    assert diagnostics.configure(level="warning")

    book = Book("reader", "b2", "隐私书名_DIAG")
    doc = ChapterDocument(book, Chapter("2", "隐私章_DIAG"), "甲乙丙丁戊己庚辛", "txt")
    prep = prepare_document(doc.source, "txt")
    now = 1_796_268_000.0
    cloud: dict[str, int | float] = {
        "chapterUid": 2,
        "chapterOffset": 1,
        "updateTime": now - 120,
        "progress": 10,
    }
    fail_second = False

    def respond(request: httpx.Request) -> httpx.Response:
        """首次成功缓存上下文，第二次命中缓存返回空对象 {}。"""
        if request.url.path == "/api/agent/gateway":
            return httpx.Response(200, json={"bookId": "b2", "book": dict(cloud)})
        if request.url.path == "/api/skills/apikeyGet":
            return httpx.Response(200, json={"apikey": "SECRET_KEY_DIAG"})
        if request.url.path == "/web/login/renewal":
            return httpx.Response(200, json={"succ": 1})
        if request.method == "GET":
            state = {
                "reader": {
                    "psvts": "SECRET_PSVTS_DIAG",
                    "pclts": 0,
                    "token": "SECRET_TOKEN_DIAG",
                    "bookInfo": {"bookId": "b2", "version": 1},
                    "currentChapter": {"chapterUid": 2, "chapterIdx": 1},
                }
            }
            return httpx.Response(
                200, text=f"<script>window.__INITIAL_STATE__={json.dumps(state)};</script>"
            )
        body = json.loads(request.content)
        if fail_second:
            return httpx.Response(200, json={})
        cloud.update(chapterOffset=int(body["co"]), updateTime=int(body["ct"]))
        return httpx.Response(200, json={"succ": 1, "synckey": int(body["ct"])})

    provider = WereadProvider(
        Credentials(vid="reader", skey="SECRET_SKEY_DIAG", api_key="SECRET_KEY_DIAG"),
        httpx.MockTransport(respond),
        tmp_path / "cache",
    )
    store = ProgressStore(tmp_path / "progress.sqlite3")
    sync = PositionSync(provider, store, book)

    saved1 = sync.record(doc, prep.anchor_from_source(2), updated_at=now - 10)
    iv1 = TimeInterval("d-1", "reader", "b2", "2", 60.0, anchor=saved1.anchor.run_id)
    store.time_checkpoint("sess-1", iv1)
    assert (await sync.settle_time(iv1.interval_id, lambda: True)).time_status == "accepted"

    fail_second = True
    saved2 = sync.record(doc, prep.anchor_from_source(4), updated_at=now)
    iv2 = TimeInterval("d-2", "reader", "b2", "2", 60.0, anchor=saved2.anchor.run_id)
    store.time_checkpoint("sess-1", iv2)
    outcome = await sync.settle_time(iv2.interval_id, lambda: True)
    assert outcome.time_status == "unknown"
    await provider.aclose()

    content = (tmp_path / ".local/state/weread-cli/weread.log").read_text()
    for secret in (
        "SECRET_PSVTS_DIAG",
        "SECRET_TOKEN_DIAG",
        "SECRET_SKEY_DIAG",
        "SECRET_KEY_DIAG",
        "隐私书名_DIAG",
    ):
        assert secret not in content
    records = [json.loads(line.split(" ", 3)[3]) for line in content.splitlines() if line.strip()]
    unconfirmed = next(rec for rec in records if rec.get("stage") == "sync.position.unconfirmed")
    unknown_time = next(rec for rec in records if rec.get("stage") == "sync.reading_time.unknown")
    for record in (unconfirmed, unknown_time):
        assert record["context_cached"] is True
        assert isinstance(record["context_age_s"], (int, float))
        assert record["context_age_s"] >= 0
        assert record["pc_eq_ps"] is False
        assert record["renewed_this_sync"] is False


async def test_write_context_expires_after_25_minute_ttl_and_refreshes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同章 WriteContext 在 1500 秒内复用缓存，达到 1500 秒后惰性失效并重新拉取新上下文。"""
    import json

    import httpx

    from weread_cli.account.credentials import Credentials
    from weread_cli.sync.position_sync import PositionSync
    from weread_cli.weread.provider import WereadProvider

    book = Book("reader", "1", "书")
    doc = ChapterDocument(book, Chapter("2", "章"), "甲乙丙丁戊己庚辛", "txt")
    prep = prepare_document(doc.source, "txt")
    mono = [100.0]
    wall = [1_796_268_000.0]
    monkeypatch.setattr("weread_cli.weread.write_context.time.time", lambda: wall[0])
    cloud: dict[str, int | float] = {
        "chapterUid": 2,
        "chapterOffset": 0,
        "updateTime": wall[0] - 120,
        "progress": 10,
    }
    reader_fetches = 0
    writes: list[dict[str, object]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal reader_fetches
        if request.url.path == "/api/agent/gateway":
            return httpx.Response(200, json={"bookId": "1", "book": dict(cloud)})
        if request.url.path == "/api/skills/apikeyGet":
            return httpx.Response(200, json={"apikey": "key"})
        if request.url.path == "/web/login/renewal":
            return httpx.Response(200, json={"succ": 1})
        if request.method == "GET":
            reader_fetches += 1
            state = {
                "reader": {
                    "psvts": f"ps-gen-{reader_fetches}",
                    "pclts": reader_fetches * 100,
                    "bookInfo": {"bookId": "1", "version": 1},
                    "currentChapter": {"chapterUid": 2, "chapterIdx": 1},
                }
            }
            return httpx.Response(
                200, text=f"<script>window.__INITIAL_STATE__={json.dumps(state)};</script>"
            )
        body = json.loads(request.content)
        writes.append(body)
        cloud.update(chapterOffset=int(body["co"]), updateTime=int(body["ct"]))
        return httpx.Response(200, json={"succ": 1, "synckey": int(body["ct"])})

    provider = WereadProvider(
        Credentials(vid="reader", skey="session", api_key="key"),
        httpx.MockTransport(respond),
        tmp_path / "cache",
        clock=lambda: mono[0],
    )
    store = ProgressStore(tmp_path / "progress.sqlite3")
    sync = PositionSync(provider, store, book, clock=lambda: wall[0])

    # 1. 首次同步拉取并缓存第 1 代 WriteContext。
    sync.record(doc, prep.anchor_from_source(1), updated_at=wall[0])
    assert (await sync.sync()).status == "同步成功"
    assert reader_fetches == 1
    assert writes[0]["ps"] == "ps-gen-1"

    # 2. 单调时钟推进 1499s（< 1500s）：复用已缓存的第 1 代 WriteContext，不重新拉取阅读页。
    mono[0] += 1499.0
    wall[0] += 1499.0
    sync.record(doc, prep.anchor_from_source(2), updated_at=wall[0])
    assert (await sync.sync()).status == "同步成功"
    assert reader_fetches == 1
    assert writes[1]["ps"] == "ps-gen-1"

    # 3. 单调时钟再推进 1s（总计 1500s >= TTL）：缓存惰性失效，重新拉取第 2 代 WriteContext。
    mono[0] += 1.0
    wall[0] += 1.0
    sync.record(doc, prep.anchor_from_source(3), updated_at=wall[0])
    assert (await sync.sync()).status == "同步成功"
    assert reader_fetches == 2
    assert writes[2]["ps"] == "ps-gen-2"
    assert writes[2]["pc"] != writes[1]["pc"]
    await provider.aclose()


async def test_readback_mismatch_invalidates_cached_context_and_recovers_next_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """confirmed + readback_mismatch 不当轮重发、保留诊断日志、立即失效缓存并在下轮同步刷新恢复。"""
    import json

    import httpx

    from weread_cli.account.credentials import Credentials
    from weread_cli.core import diagnostics
    from weread_cli.sync.position_sync import PositionSync
    from weread_cli.weread.provider import WereadProvider

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    assert diagnostics.configure(level="warning")

    book = Book("reader", "1", "书")
    doc = ChapterDocument(book, Chapter("2", "章"), "甲乙丙丁戊己庚辛", "txt")
    prep = prepare_document(doc.source, "txt")
    mono = [500.0]
    wall = [1_796_268_000.0]
    cloud: dict[str, int | float] = {
        "chapterUid": 2,
        "chapterOffset": 0,
        "updateTime": wall[0] - 120,
        "progress": 10,
    }
    reader_fetches = 0
    writes: list[dict[str, object]] = []
    silently_ignore_stale_ps = False

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal reader_fetches
        if request.url.path == "/api/agent/gateway":
            return httpx.Response(200, json={"bookId": "1", "book": dict(cloud)})
        if request.url.path == "/api/skills/apikeyGet":
            return httpx.Response(200, json={"apikey": "key"})
        if request.url.path == "/web/login/renewal":
            return httpx.Response(200, json={"succ": 1})
        if request.method == "GET":
            reader_fetches += 1
            state = {
                "reader": {
                    "psvts": f"ps-gen-{reader_fetches}",
                    "pclts": 0,
                    "bookInfo": {"bookId": "1", "version": 1},
                    "currentChapter": {"chapterUid": 2, "chapterIdx": 1},
                }
            }
            return httpx.Response(
                200, text=f"<script>window.__INITIAL_STATE__={json.dumps(state)};</script>"
            )
        body = json.loads(request.content)
        writes.append(body)
        if silently_ignore_stale_ps and body["ps"] == "ps-gen-1":
            # 模拟微信读书对老化上下文静默返回 {"succ": 1} 且不落盘进度。
            return httpx.Response(200, json={"succ": 1})
        cloud.update(chapterOffset=int(body["co"]), updateTime=int(body["ct"]))
        return httpx.Response(200, json={"succ": 1, "synckey": int(body["ct"])})

    async def no_sleep(_: float) -> None:
        return None

    provider = WereadProvider(
        Credentials(vid="reader", skey="session", api_key="key"),
        httpx.MockTransport(respond),
        tmp_path / "cache",
        clock=lambda: mono[0],
    )
    store = ProgressStore(tmp_path / "progress.sqlite3")
    sync = PositionSync(provider, store, book, clock=lambda: wall[0], sleep=no_sleep)

    # 1. 首轮正常同步，建立第 1 代 WriteContext 缓存。
    sync.record(doc, prep.anchor_from_source(1), updated_at=wall[0])
    assert (await sync.sync()).status == "同步成功"
    assert reader_fetches == 1
    assert provider.cached_write_context("1", "2") is not None

    # 2. 次轮复用缓存（推进 120s），服务端静默忽略返回 {"succ": 1} -> 触发 readback_mismatch。
    mono[0] += 120.0
    wall[0] += 120.0
    silently_ignore_stale_ps = True
    sync.record(doc, prep.anchor_from_source(2), updated_at=wall[0])
    mismatch_outcome = await sync.sync()
    assert mismatch_outcome.notice_level == "warning"
    assert "未重发" in mismatch_outcome.status
    # 绝不当轮重发：本轮仅发 1 次 POST（累计 2 次）。
    assert len(writes) == 2
    # 写后读回未匹配后立即失效该章缓存上下文。
    assert provider.cached_write_context("1", "2") is None

    # 核查 sync.position.unconfirmed 日志仍完整保留发送前快照的 context_cached 与 context_age_s。
    content = (tmp_path / ".local/state/weread-cli/weread.log").read_text()
    records = [json.loads(line.split(" ", 3)[3]) for line in content.splitlines() if line.strip()]
    unconfirmed = next(rec for rec in records if rec.get("stage") == "sync.position.unconfirmed")
    assert unconfirmed["reason"] == "readback_mismatch"
    assert unconfirmed["context_cached"] is True
    assert unconfirmed["context_age_s"] == 120.0

    # 3. 下一轮用户手动按 s（或继续翻页）：自动拉取第 2 代新鲜 WriteContext 后成功落盘回执。
    wall[0] += 10.0
    recovered = await sync.sync(manual=True)
    assert recovered.status == "同步成功"
    assert reader_fetches == 2
    assert len(writes) == 3
    assert writes[2]["ps"] == "ps-gen-2"
    assert store.pending_position("reader", "1") is None
    assert store.sync_receipt("reader", "1") is not None
    await provider.aclose()


@pytest.mark.parametrize(
    "initial_cloud",
    [
        {"chapterUid": 0, "chapterOffset": 0, "progress": 0, "isStartReading": 0, "updateTime": 0},
        {},
    ],
)
async def test_unread_book_first_position_sync_writes_with_zero_percentage(
    tmp_path: Path, initial_cloud: dict[str, int]
) -> None:
    """云端未读新书（chapterUid=0 或空进度对象）首次同步以 pr=0 写入并核实回执。"""
    import json

    import httpx

    from weread_cli.account.credentials import Credentials
    from weread_cli.sync.position_sync import PositionSync
    from weread_cli.weread.provider import WereadProvider

    book = Book("reader", "1", "新书")
    doc = ChapterDocument(book, Chapter("2", "第一章"), "甲乙丙丁戊", "txt")
    prep = prepare_document(doc.source, "txt")
    wall = 1_796_268_000.0
    cloud: dict[str, int | float] = dict(initial_cloud)
    writes: list[dict[str, object]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/agent/gateway":
            return httpx.Response(200, json={"bookId": "1", "book": dict(cloud)})
        if request.url.path == "/api/skills/apikeyGet":
            return httpx.Response(200, json={"apikey": "key"})
        if request.url.path == "/web/login/renewal":
            return httpx.Response(200, json={"succ": 1})
        if request.method == "GET":
            state = {
                "reader": {
                    "psvts": "ps-unread-1",
                    "pclts": 0,
                    "bookInfo": {"bookId": "1", "version": 1},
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
        Credentials(vid="reader", skey="session", api_key="key"),
        httpx.MockTransport(respond),
        tmp_path / "cache",
    )
    store = ProgressStore(tmp_path / "progress.sqlite3")
    sync = PositionSync(provider, store, book, clock=lambda: wall)
    sync.record(doc, prep.anchor_from_source(2), updated_at=wall)

    outcome = await sync.sync()
    assert outcome.status == "同步成功"
    assert outcome.notice_level == "information"
    assert len(writes) == 1
    assert writes[0]["pr"] == 0
    assert writes[0]["co"] == 2
    assert store.pending_position("reader", "1") is None
    assert store.sync_receipt("reader", "1") is not None
    await provider.aclose()


async def test_cloud_chapter_without_progress_percentage_still_refuses_guess(
    tmp_path: Path,
) -> None:
    """云端已有章节记录但缺少合法 progress 字段时仍拒绝猜测且不发送写回请求。"""
    import httpx

    from weread_cli.account.credentials import Credentials
    from weread_cli.sync.position_sync import PositionSync
    from weread_cli.weread.provider import WereadProvider

    book = Book("reader", "1", "书")
    doc = ChapterDocument(book, Chapter("2", "章"), "甲乙丙丁戊", "txt")
    prep = prepare_document(doc.source, "txt")
    wall = 1_796_268_000.0
    writes = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal writes
        if request.url.path == "/api/agent/gateway":
            return httpx.Response(
                200,
                json={
                    "bookId": "1",
                    "book": {"chapterUid": 2, "chapterOffset": 10, "updateTime": wall - 120},
                },
            )
        if request.url.path == "/web/book/read":
            writes += 1
        raise AssertionError(f"不应触发写回或额外请求: {request.method} {request.url.path}")

    provider = WereadProvider(
        Credentials(vid="reader", skey="session", api_key="key"),
        httpx.MockTransport(respond),
        tmp_path / "cache",
    )
    store = ProgressStore(tmp_path / "progress.sqlite3")
    sync = PositionSync(provider, store, book, clock=lambda: wall)
    sync.record(doc, prep.anchor_from_source(2), updated_at=wall)

    outcome = await sync.sync()
    assert outcome.notice_level == "error"
    assert "云端缺少可沿用的实际百分比，未猜测写入。" in outcome.status
    assert writes == 0
    assert store.pending_position("reader", "1") is not None
    await provider.aclose()
