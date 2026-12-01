"""验证章节本地缓存优先读取、强制刷新与后台静默预缓存。"""

import io
import json
import zipfile
from pathlib import Path
from time import time

import httpx
import pytest
from PIL import Image

from weread_tui.account.credentials import Credentials
from weread_tui.core import diagnostics
from weread_tui.core.models import Book, Chapter, ChapterDocument
from weread_tui.reading.reading_resume import load_resume, select_resume
from weread_tui.reading.source_positions import prepare_document
from weread_tui.storage.progress import ProgressStore
from weread_tui.sync.models import CloudProgress, ReadingProgress
from weread_tui.sync.position_sync import PositionSync
from weread_tui.weread.chapter_protocol import ContentError, encode_id
from weread_tui.weread.provider import WereadProvider
from weread_tui.weread.write_protocol import utf16_length


def _chapter_fixture(name: str = "chapter.json") -> dict[str, object]:
    """读取 fixtures 目录下名称为 name 的自造章节样本。"""
    data: dict[str, object] = json.loads(
        (Path(__file__).parents[1] / "fixtures" / name).read_text()
    )
    return data


def _style_fixture() -> dict[str, str]:
    """读取自造 EPUB 样式分片样本。"""
    data: dict[str, str] = json.loads(
        (Path(__file__).parents[1] / "fixtures/hidden-heading-style.json").read_text()
    )
    return data


async def test_prefer_cache_reads_chapter_and_stylesheet_without_network(tmp_path: Path) -> None:
    """tmp_path 隔离缓存；prefer_cache=True 命中本地缓存时零请求且不标记离线降级。"""
    chapter_data = _chapter_fixture()
    parts = chapter_data["parts"]
    assert isinstance(parts, list)
    style = _style_fixture()
    requests: list[str] = []

    def online(request: httpx.Request) -> httpx.Response:
        """为 request 返回固定章节正文与原书样式并记录路径。"""
        requests.append(request.url.path)
        if request.url.path.startswith("/web/reader/"):
            state = {
                "reader": {
                    "psvts": "state",
                    "bookInfo": {"bookId": "1"},
                    "currentChapter": {"chapterUid": 2},
                }
            }
            return httpx.Response(
                200, text=f"<script>window.__INITIAL_STATE__={json.dumps(state)};</script>"
            )
        endpoint = request.url.path.rsplit("/", 1)[1]
        if endpoint == "e_2":
            return httpx.Response(200, text=style["part"])
        return httpx.Response(200, text=str(parts[("e_0", "e_1", "e_3").index(endpoint)]))

    credentials = Credentials(vid="reader", skey="session", api_key="wrk-test")
    root = tmp_path / "resources"
    book = Book("reader", "1", "测试书")
    chapter = Chapter("2", "第一章")

    provider = WereadProvider(credentials, httpx.MockTransport(online), root, cache_reads=True)
    document = await provider.get_chapter(book, chapter)
    stylesheet = await provider.get_stylesheet(document)
    assert stylesheet == style["source"]
    assert requests

    requests.clear()
    cached_doc = await provider.get_chapter(book, chapter, prefer_cache=True)
    cached_style = await provider.get_stylesheet(cached_doc, prefer_cache=True)
    assert cached_doc == document
    assert document.verified_online
    assert not cached_doc.from_cache
    assert not cached_doc.verified_online
    assert cached_style == style["source"]
    assert not provider.using_cache
    assert requests == []


async def test_prefer_cache_false_forces_network_refresh_and_overwrites_cache(
    tmp_path: Path,
) -> None:
    """tmp_path 隔离缓存；prefer_cache=False 强制联网拉取并覆盖旧缓存。"""
    chapter_v1 = _chapter_fixture("chapter.json")
    chapter_v2 = _chapter_fixture("illustrated-chapter.json")
    parts_v1 = chapter_v1["parts"]
    parts_v2 = chapter_v2["parts"]
    assert isinstance(parts_v1, list) and isinstance(parts_v2, list)
    style_v2 = _style_fixture()
    use_v2 = False
    requests: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """按 use_v2 切换服务端正文与样式版本并记录请求路径。"""
        requests.append(request.url.path)
        if request.url.path.startswith("/web/reader/"):
            state = {
                "reader": {
                    "psvts": "state",
                    "bookInfo": {"bookId": "1"},
                    "currentChapter": {"chapterUid": 2},
                }
            }
            return httpx.Response(
                200, text=f"<script>window.__INITIAL_STATE__={json.dumps(state)};</script>"
            )
        endpoint = request.url.path.rsplit("/", 1)[1]
        if endpoint == "e_2":
            return (
                httpx.Response(200, text=style_v2["part"])
                if use_v2
                else httpx.Response(200, json={})
            )
        active_parts = parts_v2 if use_v2 else parts_v1
        return httpx.Response(200, text=str(active_parts[("e_0", "e_1", "e_3").index(endpoint)]))

    credentials = Credentials(vid="reader", skey="session", api_key="wrk-test")
    root = tmp_path / "resources"
    book = Book("reader", "1", "测试书")
    chapter = Chapter("2", "第一章")
    provider = WereadProvider(credentials, httpx.MockTransport(respond), root, cache_reads=True)

    first = await provider.get_chapter(book, chapter)
    assert await provider.get_stylesheet(first) == ""

    use_v2 = True
    requests.clear()
    refreshed = await provider.get_chapter(book, chapter, prefer_cache=False)
    refreshed_style = await provider.get_stylesheet(refreshed, prefer_cache=False)
    assert refreshed.source == chapter_v2["source"]
    assert refreshed_style == style_v2["source"]
    assert requests

    requests.clear()
    from_updated_cache = await provider.get_chapter(book, chapter, prefer_cache=True)
    cached_style = await provider.get_stylesheet(from_updated_cache, prefer_cache=True)
    assert from_updated_cache == refreshed
    assert cached_style == style_v2["source"]
    assert requests == []


async def test_default_get_chapter_still_blocks_401_and_403_even_with_cache(tmp_path: Path) -> None:
    """tmp_path 隔离缓存；默认 prefer_cache=False 在 401/403 拒绝时不得绕过权限校验。"""
    chapter_data = _chapter_fixture()
    parts = chapter_data["parts"]
    assert isinstance(parts, list)

    def online(request: httpx.Request) -> httpx.Response:
        """为 request 提供初始有效章节以写入缓存。"""
        if request.url.path.startswith("/web/reader/"):
            state = {
                "reader": {
                    "psvts": "state",
                    "bookInfo": {"bookId": "1"},
                    "currentChapter": {"chapterUid": 2},
                }
            }
            return httpx.Response(
                200, text=f"<script>window.__INITIAL_STATE__={json.dumps(state)};</script>"
            )
        endpoint = request.url.path.rsplit("/", 1)[1]
        return httpx.Response(200, text=str(parts[("e_0", "e_1", "e_3").index(endpoint)]))

    credentials = Credentials(vid="reader", skey="session", api_key="wrk-test")
    root = tmp_path / "resources"
    book = Book("reader", "1", "测试书")
    chapter = Chapter("2", "第一章")
    seeder = WereadProvider(credentials, httpx.MockTransport(online), root, cache_reads=True)
    await seeder.get_chapter(book, chapter)

    for status in (401, 403):
        denied = WereadProvider(
            credentials,
            httpx.MockTransport(lambda _req, code=status: httpx.Response(code)),
            root,
            cache_reads=True,
        )
        with pytest.raises(ContentError):
            await denied.get_chapter(book, chapter)
        assert not denied.using_cache


def _image_archive() -> bytes:
    """构造包含 picture-key 有效 PNG 图片的 ZIP 归档。"""
    image = io.BytesIO()
    Image.new("RGB", (8, 8), "green").save(image, format="PNG")
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("Images/picture-key", image.getvalue())
    return archive.getvalue()


def _read_log_events(home: Path) -> list[dict[str, object]]:
    """从 home 下的本地诊断日志解析全部 JSON 事件。"""
    log_file = home / ".local/state/weread-tui/weread.log"
    events: list[dict[str, object]] = []
    for line in log_file.read_text(encoding="utf-8").splitlines():
        start = line.find("{")
        if start >= 0:
            events.append(json.loads(line[start:]))
    return events


async def test_prefetch_chapter_caches_text_stylesheet_images_and_logs_sanitized(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """tmp_path/monkeypatch 隔离缓存与日志；预缓存后正文、样式与插图零请求命中且日志脱敏。"""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    assert diagnostics.configure(level="info")
    chapter_data = _chapter_fixture("illustrated-chapter.json")
    parts = chapter_data["parts"]
    assert isinstance(parts, list)
    style = _style_fixture()
    archive = _image_archive()
    requests: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """为 request 返回插图章节正文、样式与图片归档并记录路径。"""
        requests.append(request.url.path)
        if request.url.path.startswith("/web/reader/"):
            state = {
                "reader": {
                    "psvts": "state",
                    "bookInfo": {"bookId": "1"},
                    "currentChapter": {"chapterUid": 3},
                }
            }
            return httpx.Response(
                200, text=f"<script>window.__INITIAL_STATE__={json.dumps(state)};</script>"
            )
        if request.url.path.startswith("/web/book/chapter/"):
            endpoint = request.url.path.rsplit("/", 1)[1]
            if endpoint == "e_2":
                return httpx.Response(200, text=style["part"])
            return httpx.Response(200, text=str(parts[("e_0", "e_1", "e_3").index(endpoint)]))
        if request.url.path == "/web/book/chapterInfos":
            return httpx.Response(
                200,
                json=[
                    {
                        "bookId": "1",
                        "updated": [
                            {"chapterUid": 3, "tar": "https://res.weread.qq.com/ch3-assets"},
                        ],
                    }
                ],
            )
        assert request.url.host == "res.weread.qq.com"
        return httpx.Response(200, content=archive)

    credentials = Credentials(vid="reader", skey="secret-skey", api_key="wrk-test")
    root = tmp_path / "resources"
    book = Book("reader", "1", "机密书名")
    chapter = Chapter("3", "机密章节名")
    provider = WereadProvider(credentials, httpx.MockTransport(respond), root, cache_reads=True)

    assert await provider.prefetch_chapter(book, chapter) is True
    assert not provider.using_cache
    assert requests

    requests.clear()
    document = await provider.get_chapter(book, chapter, prefer_cache=True)
    stylesheet = await provider.get_stylesheet(document, prefer_cache=True)
    images = await provider.get_images(document)
    assert document.source == chapter_data["source"]
    assert not document.from_cache
    assert stylesheet == style["source"]
    assert not images.missing and "Images/picture-key" in images.paths
    assert requests == []

    # 二次预缓存全部命中已有缓存，不再发起网络请求
    assert await provider.prefetch_chapter(book, chapter) is True
    assert requests == []

    events = _read_log_events(tmp_path)
    completed = [event for event in events if event.get("stage") == "chapter.prefetch.completed"]
    assert len(completed) == 2
    assert completed[0]["from_cache"] is False and completed[0]["images_cached"] == 1
    assert completed[1]["from_cache"] is True and completed[1]["images_cached"] == 1
    raw_logs = (tmp_path / ".local/state/weread-tui/weread.log").read_text(encoding="utf-8")
    for sensitive in ("secret-skey", "机密书名", "机密章节名", "图片之前"):
        assert sensitive not in raw_logs


async def test_prefetch_chapter_continues_images_when_stylesheet_fails(tmp_path: Path) -> None:
    """tmp_path 隔离缓存；原书样式预取失败仅记录告警，不阻断正文与插图预缓存。"""
    chapter_data = _chapter_fixture("illustrated-chapter.json")
    parts = chapter_data["parts"]
    assert isinstance(parts, list)
    archive = _image_archive()

    def respond(request: httpx.Request) -> httpx.Response:
        """e_2 返回 500 模拟样式失败，其余正文与图片正常返回。"""
        if request.url.path.startswith("/web/reader/"):
            state = {
                "reader": {
                    "psvts": "state",
                    "bookInfo": {"bookId": "1"},
                    "currentChapter": {"chapterUid": 3},
                }
            }
            return httpx.Response(
                200, text=f"<script>window.__INITIAL_STATE__={json.dumps(state)};</script>"
            )
        if request.url.path.startswith("/web/book/chapter/"):
            endpoint = request.url.path.rsplit("/", 1)[1]
            if endpoint == "e_2":
                return httpx.Response(500)
            return httpx.Response(200, text=str(parts[("e_0", "e_1", "e_3").index(endpoint)]))
        if request.url.path == "/web/book/chapterInfos":
            return httpx.Response(
                200,
                json=[
                    {
                        "bookId": "1",
                        "updated": [
                            {"chapterUid": 3, "tar": "https://res.weread.qq.com/ch3-assets"},
                        ],
                    }
                ],
            )
        return httpx.Response(200, content=archive)

    credentials = Credentials(vid="reader", skey="session", api_key="wrk-test")
    root = tmp_path / "resources"
    book = Book("reader", "1", "书")
    chapter = Chapter("3", "第二章")
    provider = WereadProvider(credentials, httpx.MockTransport(respond), root, cache_reads=True)

    assert await provider.prefetch_chapter(book, chapter) is True
    assert not provider.using_cache
    offline = WereadProvider(
        credentials,
        httpx.MockTransport(
            lambda req: (_ for _ in ()).throw(httpx.ConnectError("offline", request=req))
        ),
        root,
        cache_reads=True,
    )
    cached_doc = await offline.get_chapter(book, chapter, prefer_cache=True)
    cached_images = await offline.get_images(cached_doc)
    assert cached_doc.source == chapter_data["source"]
    assert not cached_images.missing and "Images/picture-key" in cached_images.paths


@pytest.mark.parametrize("failure_mode", ["network", "forbidden", "unauthorized"])
async def test_prefetch_chapter_silently_fails_without_raising_or_marking_offline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_mode: str,
) -> None:
    """failure_mode 覆盖网络断开、403 拒绝与 401 会话过期；均静默返回 False 且不污染 using_cache。"""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    assert diagnostics.configure(level="warning")

    def respond(request: httpx.Request) -> httpx.Response:
        """按 failure_mode 返回对应故障响应。"""
        if failure_mode == "network":
            raise httpx.ConnectError("offline", request=request)
        if failure_mode == "forbidden":
            return httpx.Response(403)
        return httpx.Response(401)

    credentials = Credentials(vid="reader", skey="session", api_key="wrk-test")
    provider = WereadProvider(
        credentials, httpx.MockTransport(respond), tmp_path / "resources", cache_reads=True
    )
    book = Book("reader", "1", "书")
    chapter = Chapter("3", "第二章")

    assert await provider.prefetch_chapter(book, chapter) is False
    assert not provider.using_cache
    failed = [
        event
        for event in _read_log_events(tmp_path)
        if event.get("stage") == "chapter.prefetch.failed"
    ]
    assert len(failed) == 1
    assert failed[0]["book_id"] == "1" and failed[0]["chapter_uid"] == "3"


async def test_prefetch_chapter_skips_when_disabled_or_unauthenticated(tmp_path: Path) -> None:
    """未开启缓存、跨账号或缺少网页会话时直接返回 False 且不发起任何请求。"""
    called = False

    def fail_if_called(request: httpx.Request) -> httpx.Response:
        """不应被调用；若触发则标记失败。"""
        nonlocal called
        called = True
        raise AssertionError(f"unexpected request: {request.url}")

    transport = httpx.MockTransport(fail_if_called)
    book = Book("reader", "1", "书")
    chapter = Chapter("3", "第二章")

    no_cache = WereadProvider(
        Credentials(vid="reader", skey="session", api_key="wrk"),
        transport,
        tmp_path / "r",
        cache_reads=False,
    )
    assert await no_cache.prefetch_chapter(book, chapter) is False

    wrong_account = WereadProvider(
        Credentials(vid="other", skey="session", api_key="wrk"),
        transport,
        tmp_path / "r",
        cache_reads=True,
    )
    assert await wrong_account.prefetch_chapter(book, chapter) is False

    no_skey = WereadProvider(
        Credentials(vid="reader", skey="", api_key="wrk"),
        transport,
        tmp_path / "r",
        cache_reads=True,
    )
    assert await no_skey.prefetch_chapter(book, chapter) is False

    assert not called


async def test_position_sync_verifies_online_after_prefer_cache_hit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """缓存章上传与书架后台补传在版本匹配时免重拉正文；断网降级禁止直接上传；采纳远端仍严格在线核实。"""
    chapter_data = _chapter_fixture()
    parts = chapter_data["parts"]
    assert isinstance(parts, list)
    source = str(chapter_data["source"])
    requests: list[str] = []
    cloud: dict[str, int | float] = {
        "chapterUid": 2,
        "chapterOffset": 0,
        "updateTime": time() - 100,
        "progress": 20,
    }

    def respond(request: httpx.Request) -> httpx.Response:
        """响应章节、鉴权、续期、读写位置与只读网关请求并记录路径。"""
        path = request.url.path
        requests.append(path)
        if path == "/api/skills/apikeyGet":
            return httpx.Response(200, json={"apikey": "wrk-test"})
        if path == "/web/login/renewal":
            return httpx.Response(200, json={"succ": 1})
        if path.startswith("/web/reader/"):
            state = {
                "reader": {
                    "psvts": "state",
                    "bookInfo": {"bookId": "1", "version": 1},
                    "currentChapter": {"chapterUid": 2, "chapterIdx": 1},
                }
            }
            return httpx.Response(
                200, text=f"<script>window.__INITIAL_STATE__={json.dumps(state)};</script>"
            )
        if path.startswith("/web/book/chapter/"):
            endpoint = path.rsplit("/", 1)[1]
            return httpx.Response(200, text=str(parts[("e_0", "e_1", "e_3").index(endpoint)]))
        if path == "/web/book/read":
            body = json.loads(request.content)
            cloud.update(chapterUid=2, chapterOffset=body["co"], updateTime=time())
            return httpx.Response(200, json={"succ": 1})
        assert path == "/api/agent/gateway"
        api = json.loads(request.content)["api_name"]
        if api == "/book/chapterinfo":
            return httpx.Response(
                200, json={"chapters": [{"chapterUid": 2, "title": "第一章", "level": 1}]}
            )
        assert api == "/book/getprogress"
        return httpx.Response(200, json={"bookId": "1", "book": cloud})

    credentials = Credentials(vid="reader", skey="session", api_key="wrk-test")
    book = Book("reader", "1", "测试书")
    chapter = Chapter("2", "第一章")
    provider = WereadProvider(
        credentials, httpx.MockTransport(respond), tmp_path / "resources", cache_reads=True
    )

    await provider.get_chapter(book, chapter)
    requests.clear()
    cached_doc = await provider.get_chapter(book, chapter, prefer_cache=True)
    assert not cached_doc.from_cache
    assert not cached_doc.verified_online
    assert requests == []

    get_chapter_calls: list[tuple[str, bool]] = []
    original_get_chapter = WereadProvider.get_chapter

    async def spy_get_chapter(
        self: WereadProvider,
        target_book: Book,
        target_chapter: Chapter,
        *,
        prefer_cache: bool = False,
    ) -> ChapterDocument:
        """记录 PositionSync 发起的章节读取参数并转发真实实现。"""
        get_chapter_calls.append((target_chapter.uid, prefer_cache))
        return await original_get_chapter(
            self, target_book, target_chapter, prefer_cache=prefer_cache
        )

    monkeypatch.setattr(WereadProvider, "get_chapter", spy_get_chapter)

    prepared = prepare_document(cached_doc.source, cached_doc.format)
    target_offset = cached_doc.source.index("你好")
    anchor = prepared.anchor_from_source(target_offset)

    # 1. 上传本地位置时，在线命中的原始阅读缓存且版本匹配直接信任，不再重拉整章正文分片
    upload_sync = PositionSync(provider, ProgressStore(tmp_path / "upload.sqlite3"), book)
    upload_sync.record(cached_doc, anchor, updated_at=time() - 10)
    requests.clear()
    get_chapter_calls.clear()
    await upload_sync.sync()
    assert upload_sync.status == "同步成功"
    assert get_chapter_calls == []
    assert "/web/book/chapter/e_0" not in requests

    # 2. 书架后台补传（新建 PositionSync 无内存附着文档）命中本人同账号缓存且版本匹配，同样免重拉正文
    cloud.update(chapterUid=2, chapterOffset=0, updateTime=time() - 100, progress=20)
    shelf_store = ProgressStore(tmp_path / "shelf.sqlite3")
    shelf_store.save(
        cached_doc,
        anchor,
        updated_at=time() - 10,
        sync_offset=utf16_length(source[:target_offset]),
    )
    shelf_sync = PositionSync(provider, shelf_store, book)
    requests.clear()
    get_chapter_calls.clear()
    await shelf_sync.sync()
    assert shelf_sync.status == "同步成功"
    assert get_chapter_calls == []
    assert "/web/book/chapter/e_0" not in requests

    # 3. 断网降级离线文档（from_cache=True）仍不允许直接信任上传，网络仍不可用时不发送写入请求
    cloud.update(chapterUid=2, chapterOffset=0, updateTime=time() - 100, progress=20)

    def offline_chapter_respond(request: httpx.Request) -> httpx.Response:
        """允许读云端进度，但网页章节接口断网，验证离线降级文档不会直接上传。"""
        path = request.url.path
        if path == "/api/agent/gateway":
            api = json.loads(request.content)["api_name"]
            if api == "/book/chapterinfo":
                return httpx.Response(
                    200, json={"chapters": [{"chapterUid": 2, "title": "第一章", "level": 1}]}
                )
            return httpx.Response(200, json={"bookId": "1", "book": cloud})
        if path == "/web/book/read":
            raise AssertionError("断网降级离线文档不应直接发出写回请求")
        raise httpx.ConnectError("offline", request=request)

    offline_provider = WereadProvider(
        credentials,
        httpx.MockTransport(offline_chapter_respond),
        tmp_path / "resources",
        cache_reads=True,
    )
    offline_provider.using_cache = True
    offline_doc = await offline_provider.get_chapter(book, chapter, prefer_cache=True)
    assert offline_doc.from_cache is True
    offline_store = ProgressStore(tmp_path / "offline.sqlite3")
    offline_sync = PositionSync(offline_provider, offline_store, book)
    offline_sync.record(offline_doc, anchor, updated_at=time() - 5)
    await offline_sync.sync()
    assert "正文版本未确认" in offline_sync.status
    assert offline_store.pending_position("reader", "1") is not None

    # 4. 采纳较新云端位置时，同样不得信任未在线核实的缓存正文，必须走 prefer_cache=False
    cloud.update(
        chapterUid=2,
        chapterOffset=utf16_length(source[:target_offset]),
        updateTime=time() - 5,
        progress=30,
    )
    adopt_sync = PositionSync(provider, ProgressStore(tmp_path / "adopt.sqlite3"), book)
    adopt_sync.record(cached_doc, prepared.anchor_from_source(0), updated_at=time() - 200)
    requests.clear()
    get_chapter_calls.clear()
    await adopt_sync.sync()
    assert adopt_sync.remote is not None
    assert adopt_sync.status == "已采用较新云端位置"
    assert ("2", False) in get_chapter_calls
    assert "/web/book/chapter/e_0" in requests


async def test_get_stylesheet_reuses_short_lived_psvts_from_get_chapter_and_prefetch(
    tmp_path: Path,
) -> None:
    """tmp_path 隔离缓存；首次取章与预取章节紧随其后的样式请求直接复用 psvts，不重复请求阅读页。"""
    chapter_data = _chapter_fixture()
    parts = chapter_data["parts"]
    assert isinstance(parts, list)
    style = _style_fixture()
    requests: list[tuple[str, str]] = []
    reject_ps: set[str] = set()

    def respond(request: httpx.Request) -> httpx.Response:
        """记录所有网页请求，支持对指定 psvts 返回异常以验证自动回退重取阅读页。"""
        requests.append((request.method, request.url.path))
        if request.url.path.startswith("/web/reader/"):
            uid = 3 if request.url.path.endswith("k" + "7") else 2
            token = f"fresh-{len(requests)}"
            state = {
                "reader": {
                    "psvts": token,
                    "bookInfo": {"bookId": "1"},
                    "currentChapter": {"chapterUid": uid},
                }
            }
            return httpx.Response(
                200, text=f"<script>window.__INITIAL_STATE__={json.dumps(state)};</script>"
            )
        endpoint = request.url.path.rsplit("/", 1)[1]
        if endpoint == "e_2":
            body = json.loads(request.content)
            if body["ps"] in reject_ps:
                return httpx.Response(200, json={"errCode": -1})
            return httpx.Response(200, text=style["part"])
        return httpx.Response(200, text=str(parts[("e_0", "e_1", "e_3").index(endpoint)]))

    credentials = Credentials(vid="reader", skey="session", api_key="wrk-test")
    book = Book("reader", "1", "测试书")
    ch2 = Chapter("2", "第一章")
    ch3 = Chapter("3", "第二章")
    provider = WereadProvider(
        credentials, httpx.MockTransport(respond), tmp_path / "resources", cache_reads=True
    )

    # 1. get_chapter 后紧跟 get_stylesheet：只请求一次 /web/reader/
    doc2 = await provider.get_chapter(book, ch2)
    css2 = await provider.get_stylesheet(doc2)
    assert css2 == style["source"]
    reader_gets = [
        path for method, path in requests if method == "GET" and path.startswith("/web/reader/")
    ]
    assert len(reader_gets) == 1

    # 2. prefetch_chapter 同时缓存正文与样式：只请求一次 /web/reader/
    requests.clear()
    # 注意：Chapter("3") 编码后路径需与 respond 匹配，直接从 chapter_protocol 编码验证
    from weread_tui.weread.chapter_protocol import encode_id

    ch3_suffix = "k" + encode_id("3")

    def respond_ch3(request: httpx.Request) -> httpx.Response:
        """响应第 3 章正文与样式请求并记录路径。"""
        requests.append((request.method, request.url.path))
        if request.url.path.startswith("/web/reader/"):
            uid = 3 if request.url.path.endswith(ch3_suffix) else 2
            token = f"ps-{len(requests)}"
            state = {
                "reader": {
                    "psvts": token,
                    "bookInfo": {"bookId": "1"},
                    "currentChapter": {"chapterUid": uid},
                }
            }
            return httpx.Response(
                200, text=f"<script>window.__INITIAL_STATE__={json.dumps(state)};</script>"
            )
        endpoint = request.url.path.rsplit("/", 1)[1]
        if endpoint == "e_2":
            body = json.loads(request.content)
            if body["ps"] in reject_ps:
                return httpx.Response(200, json={"errCode": -1})
            return httpx.Response(200, text=style["part"])
        return httpx.Response(200, text=str(parts[("e_0", "e_1", "e_3").index(endpoint)]))

    provider2 = WereadProvider(
        credentials, httpx.MockTransport(respond_ch3), tmp_path / "resources2", cache_reads=True
    )
    assert await provider2.prefetch_chapter(book, ch3) is True
    reader_gets_prefetch = [
        path for method, path in requests if method == "GET" and path.startswith("/web/reader/")
    ]
    assert len(reader_gets_prefetch) == 1

    # 3. 强刷 get_chapter 得到的 psvts 若在 e_2 被拒绝，自动回退重取阅读页一次并成功返回样式
    requests.clear()
    reject_ps.add("ps-1")
    refreshed_doc = await provider2.get_chapter(book, ch2, prefer_cache=False)
    recovered_css = await provider2.get_stylesheet(refreshed_doc, prefer_cache=False)
    assert recovered_css == style["source"]
    reader_gets_fallback = [
        path for method, path in requests if method == "GET" and path.startswith("/web/reader/")
    ]
    assert len(reader_gets_fallback) == 2

    await provider.aclose()
    await provider2.aclose()


async def test_load_resume_prefers_cache_only_for_online_local_resume(tmp_path: Path) -> None:
    """tmp_path 隔离缓存；仅在线正常且采用本地记录时直通原始缓存，断网回退或较新云端保持原有契约。"""
    chapter_data = _chapter_fixture()
    parts = chapter_data["parts"]
    assert isinstance(parts, list)
    source = str(chapter_data["source"])
    requests: list[str] = []
    state: dict[str, object] = {
        "shelf_offline": False,
        "cloud_offline": False,
        "web_offline": False,
        "cloud_uid": 2,
        "cloud_time": 150,
    }
    ch3_suffix = "k" + encode_id("3")

    def respond(request: httpx.Request) -> httpx.Response:
        """按 state 开关切换书架/云端进度/正文网络状态并记录外发路径。"""
        path = request.url.path
        requests.append(path)
        if path == "/api/agent/gateway":
            api = json.loads(request.content)["api_name"]
            if api == "/shelf/sync":
                if state["shelf_offline"]:
                    raise httpx.ConnectError("offline", request=request)
                return httpx.Response(200, json={"books": [{"bookId": "1", "title": "测试书"}]})
            assert api == "/book/getprogress"
            if state["cloud_offline"]:
                raise httpx.ConnectError("offline", request=request)
            offset = utf16_length(source[: source.index("微信")])
            return httpx.Response(
                200,
                json={
                    "bookId": "1",
                    "book": {
                        "chapterUid": state["cloud_uid"],
                        "chapterOffset": offset,
                        "updateTime": state["cloud_time"],
                    },
                },
            )
        if state["web_offline"]:
            raise httpx.ConnectError("offline", request=request)
        if path.startswith("/web/reader/"):
            uid = 3 if path.endswith(ch3_suffix) else 2
            payload = {
                "reader": {
                    "psvts": "ps-resume",
                    "bookInfo": {"bookId": "1"},
                    "currentChapter": {"chapterUid": uid},
                }
            }
            return httpx.Response(
                200, text=f"<script>window.__INITIAL_STATE__={json.dumps(payload)};</script>"
            )
        endpoint = path.rsplit("/", 1)[1]
        return httpx.Response(200, text=str(parts[("e_0", "e_1", "e_3").index(endpoint)]))

    credentials = Credentials(vid="reader", skey="session", api_key="wrk-test")
    root = tmp_path / "resources"
    book = Book("reader", "1", "测试书")
    ch2 = Chapter("2", "第一章")
    ch3 = Chapter("3", "第二章")
    chapters = [ch2, ch3]
    store = ProgressStore(tmp_path / "progress.sqlite3")

    # 预先在线填充书架、ch2 与 ch3 原始缓存及本地阅读记录（时间 200）。
    seeder = WereadProvider(credentials, httpx.MockTransport(respond), root, cache_reads=True)
    await seeder.get_bookshelf()
    doc2 = await seeder.get_chapter(book, ch2)
    await seeder.get_chapter(book, ch3)
    anchor2 = prepare_document(doc2.source).anchor_from_source(doc2.source.index("你好"))
    store.save(doc2, anchor2, updated_at=200)
    await seeder.aclose()

    # 1. 在线正常 + 本地进度更新：prefer_cache=True 零正文网络请求且不标离线。
    online_provider = WereadProvider(
        credentials, httpx.MockTransport(respond), root, cache_reads=True
    )
    plan = await select_resume(online_provider, store, book)
    assert plan is not None and isinstance(plan.position, ReadingProgress)
    assert not plan.offline_fallback
    requests.clear()
    resumed_doc, resumed_point, _ = await load_resume(
        online_provider, book, chapters, plan, prefer_cache=True
    )
    assert requests == []
    assert not resumed_doc.from_cache
    assert not online_provider.using_cache
    assert resumed_point.source == "local" and resumed_point.anchor == anchor2
    await online_provider.aclose()

    # 2. 云端进度查询断网回退 + 正文断网：保留 offline_fallback=True 与 from_cache=True。
    state.update(cloud_offline=True, web_offline=True)
    offline_provider = WereadProvider(
        credentials, httpx.MockTransport(respond), root, cache_reads=True
    )
    offline_plan = await select_resume(offline_provider, store, book)
    assert offline_plan is not None and offline_plan.offline_fallback
    offline_doc, _, _ = await load_resume(
        offline_provider, book, chapters, offline_plan, prefer_cache=True
    )
    assert offline_doc.from_cache is True
    assert offline_provider.using_cache is True
    await offline_provider.aclose()

    # 3. 书架已触发断网缓存回退（using_cache=True）时，即使云端进度恢复也不得绕过离线标记。
    state.update(shelf_offline=True, cloud_offline=False, web_offline=True)
    partial_provider = WereadProvider(
        credentials, httpx.MockTransport(respond), root, cache_reads=True
    )
    await partial_provider.get_bookshelf()
    assert partial_provider.using_cache is True
    partial_plan = await select_resume(partial_provider, store, book)
    assert partial_plan is not None and not partial_plan.offline_fallback
    partial_doc, _, _ = await load_resume(
        partial_provider, book, chapters, partial_plan, prefer_cache=True
    )
    assert partial_doc.from_cache is True
    await partial_provider.aclose()

    # 4. 续读目标为较新云端位置时，即使 prefer_cache=True 且本地已有该章缓存，仍必须联网核实。
    state.update(
        shelf_offline=False, cloud_offline=False, web_offline=False, cloud_uid=3, cloud_time=300
    )
    cloud_provider = WereadProvider(
        credentials, httpx.MockTransport(respond), root, cache_reads=True
    )
    cloud_plan = await select_resume(cloud_provider, store, book)
    assert cloud_plan is not None and isinstance(cloud_plan.position, CloudProgress)
    requests.clear()
    cloud_doc, cloud_point, _ = await load_resume(
        cloud_provider, book, chapters, cloud_plan, prefer_cache=True
    )
    assert "/web/book/chapter/e_0" in requests
    assert cloud_doc.verified_online is True
    assert cloud_point.source == "cloud"
    await cloud_provider.aclose()


async def test_prefer_cache_preserves_from_cache_when_provider_is_in_offline_cache_mode(
    tmp_path: Path,
) -> None:
    """当提供者已处于离线缓存模式（using_cache=True）时，prefer_cache=True 命中本地缓存仍应标记 from_cache=True。"""
    chapter_data = _chapter_fixture()
    parts = chapter_data["parts"]
    assert isinstance(parts, list)
    requests: list[str] = []

    def online(request: httpx.Request) -> httpx.Response:
        """提供在线书架与章节正文以预填本地原始缓存。"""
        requests.append(request.url.path)
        if request.url.path == "/api/agent/gateway":
            return httpx.Response(200, json={"books": [{"bookId": "1", "title": "测试书"}]})
        if request.url.path.startswith("/web/reader/"):
            state = {
                "reader": {
                    "psvts": "state",
                    "bookInfo": {"bookId": "1"},
                    "currentChapter": {"chapterUid": 2},
                }
            }
            return httpx.Response(
                200, text=f"<script>window.__INITIAL_STATE__={json.dumps(state)};</script>"
            )
        endpoint = request.url.path.rsplit("/", 1)[1]
        return httpx.Response(200, text=str(parts[("e_0", "e_1", "e_3").index(endpoint)]))

    def offline(request: httpx.Request) -> httpx.Response:
        """模拟断网，驱动提供者进入 using_cache=True。"""
        requests.append(request.url.path)
        raise httpx.ConnectError("offline", request=request)

    credentials = Credentials(vid="reader", skey="session", api_key="wrk-test")
    root = tmp_path / "resources"
    book = Book("reader", "1", "测试书")
    chapter = Chapter("2", "第一章")

    seeder = WereadProvider(credentials, httpx.MockTransport(online), root, cache_reads=True)
    await seeder.get_bookshelf()
    await seeder.get_chapter(book, chapter)
    await seeder.aclose()

    offline_provider = WereadProvider(
        credentials, httpx.MockTransport(offline), root, cache_reads=True
    )
    await offline_provider.get_bookshelf()
    assert offline_provider.using_cache is True

    requests.clear()
    cached_doc = await offline_provider.get_chapter(book, chapter, prefer_cache=True)
    assert cached_doc.from_cache is True
    assert cached_doc.verified_online is False
    assert offline_provider.using_cache is True
    assert requests == []
    await offline_provider.aclose()
