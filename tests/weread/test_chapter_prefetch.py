"""验证章节本地缓存优先读取、强制刷新与后台静默预缓存。"""

import io
import json
from pathlib import Path
from time import time
import zipfile

import httpx
from PIL import Image
import pytest

from weread_tui.account.credentials import Credentials
from weread_tui.core import diagnostics
from weread_tui.core.models import Book, Chapter, ChapterDocument
from weread_tui.reading.source_positions import prepare_document
from weread_tui.storage.progress import ProgressStore
from weread_tui.sync.position_sync import PositionSync
from weread_tui.weread.chapter_protocol import ContentError
from weread_tui.weread.provider import WereadProvider
from weread_tui.weread.write_protocol import utf16_length


def _chapter_fixture(name: str = "chapter.json") -> dict[str, object]:
    """读取 fixtures 目录下名称为 name 的自造章节样本。"""
    data: dict[str, object] = json.loads((Path(__file__).parents[1] / "fixtures" / name).read_text())
    return data


def _style_fixture() -> dict[str, str]:
    """读取自造 EPUB 样式分片样本。"""
    data: dict[str, str] = json.loads((Path(__file__).parents[1] / "fixtures/hidden-heading-style.json").read_text())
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
            state = {"reader": {"psvts": "state", "bookInfo": {"bookId": "1"}, "currentChapter": {"chapterUid": 2}}}
            return httpx.Response(200, text=f"<script>window.__INITIAL_STATE__={json.dumps(state)};</script>")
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


async def test_prefer_cache_false_forces_network_refresh_and_overwrites_cache(tmp_path: Path) -> None:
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
            state = {"reader": {"psvts": "state", "bookInfo": {"bookId": "1"}, "currentChapter": {"chapterUid": 2}}}
            return httpx.Response(200, text=f"<script>window.__INITIAL_STATE__={json.dumps(state)};</script>")
        endpoint = request.url.path.rsplit("/", 1)[1]
        if endpoint == "e_2":
            return httpx.Response(200, text=style_v2["part"]) if use_v2 else httpx.Response(200, json={})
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
            state = {"reader": {"psvts": "state", "bookInfo": {"bookId": "1"}, "currentChapter": {"chapterUid": 2}}}
            return httpx.Response(200, text=f"<script>window.__INITIAL_STATE__={json.dumps(state)};</script>")
        endpoint = request.url.path.rsplit("/", 1)[1]
        return httpx.Response(200, text=str(parts[("e_0", "e_1", "e_3").index(endpoint)]))

    credentials = Credentials(vid="reader", skey="session", api_key="wrk-test")
    root = tmp_path / "resources"
    book = Book("reader", "1", "测试书")
    chapter = Chapter("2", "第一章")
    seeder = WereadProvider(credentials, httpx.MockTransport(online), root, cache_reads=True)
    await seeder.get_chapter(book, chapter)

    for status in (401, 403):
        denied = WereadProvider(credentials, httpx.MockTransport(lambda _req: httpx.Response(status)), root, cache_reads=True)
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
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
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
            state = {"reader": {"psvts": "state", "bookInfo": {"bookId": "1"}, "currentChapter": {"chapterUid": 3}}}
            return httpx.Response(200, text=f"<script>window.__INITIAL_STATE__={json.dumps(state)};</script>")
        if request.url.path.startswith("/web/book/chapter/"):
            endpoint = request.url.path.rsplit("/", 1)[1]
            if endpoint == "e_2":
                return httpx.Response(200, text=style["part"])
            return httpx.Response(200, text=str(parts[("e_0", "e_1", "e_3").index(endpoint)]))
        if request.url.path == "/web/book/chapterInfos":
            return httpx.Response(200, json=[{"bookId": "1", "updated": [
                {"chapterUid": 3, "tar": "https://res.weread.qq.com/ch3-assets"},
            ]}])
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
            state = {"reader": {"psvts": "state", "bookInfo": {"bookId": "1"}, "currentChapter": {"chapterUid": 3}}}
            return httpx.Response(200, text=f"<script>window.__INITIAL_STATE__={json.dumps(state)};</script>")
        if request.url.path.startswith("/web/book/chapter/"):
            endpoint = request.url.path.rsplit("/", 1)[1]
            if endpoint == "e_2":
                return httpx.Response(500)
            return httpx.Response(200, text=str(parts[("e_0", "e_1", "e_3").index(endpoint)]))
        if request.url.path == "/web/book/chapterInfos":
            return httpx.Response(200, json=[{"bookId": "1", "updated": [
                {"chapterUid": 3, "tar": "https://res.weread.qq.com/ch3-assets"},
            ]}])
        return httpx.Response(200, content=archive)

    credentials = Credentials(vid="reader", skey="session", api_key="wrk-test")
    root = tmp_path / "resources"
    book = Book("reader", "1", "书")
    chapter = Chapter("3", "第二章")
    provider = WereadProvider(credentials, httpx.MockTransport(respond), root, cache_reads=True)

    assert await provider.prefetch_chapter(book, chapter) is True
    assert not provider.using_cache
    offline = WereadProvider(credentials, httpx.MockTransport(lambda req: (_ for _ in ()).throw(httpx.ConnectError("offline", request=req))), root, cache_reads=True)
    cached_doc = await offline.get_chapter(book, chapter, prefer_cache=True)
    cached_images = await offline.get_images(cached_doc)
    assert cached_doc.source == chapter_data["source"]
    assert not cached_images.missing and "Images/picture-key" in cached_images.paths


@pytest.mark.parametrize("failure_mode", ["network", "forbidden", "unauthorized"])
async def test_prefetch_chapter_silently_fails_without_raising_or_marking_offline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure_mode: str,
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
    provider = WereadProvider(credentials, httpx.MockTransport(respond), tmp_path / "resources", cache_reads=True)
    book = Book("reader", "1", "书")
    chapter = Chapter("3", "第二章")

    assert await provider.prefetch_chapter(book, chapter) is False
    assert not provider.using_cache
    failed = [event for event in _read_log_events(tmp_path) if event.get("stage") == "chapter.prefetch.failed"]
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

    no_cache = WereadProvider(Credentials(vid="reader", skey="session", api_key="wrk"), transport, tmp_path / "r", cache_reads=False)
    assert await no_cache.prefetch_chapter(book, chapter) is False

    wrong_account = WereadProvider(Credentials(vid="other", skey="session", api_key="wrk"), transport, tmp_path / "r", cache_reads=True)
    assert await wrong_account.prefetch_chapter(book, chapter) is False

    no_skey = WereadProvider(Credentials(vid="reader", skey="", api_key="wrk"), transport, tmp_path / "r", cache_reads=True)
    assert await no_skey.prefetch_chapter(book, chapter) is False

    assert not called


async def test_position_sync_verifies_online_after_prefer_cache_hit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """prefer_cache=True 命中缓存后，PositionSync 上传核对与采纳远端仍必须走 prefer_cache=False 联网核实。"""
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
            state = {"reader": {
                "psvts": "state",
                "bookInfo": {"bookId": "1", "version": 1},
                "currentChapter": {"chapterUid": 2, "chapterIdx": 1},
            }}
            return httpx.Response(200, text=f"<script>window.__INITIAL_STATE__={json.dumps(state)};</script>")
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
            return httpx.Response(200, json={"chapters": [{"chapterUid": 2, "title": "第一章", "level": 1}]})
        assert api == "/book/getprogress"
        return httpx.Response(200, json={"bookId": "1", "book": cloud})

    credentials = Credentials(vid="reader", skey="session", api_key="wrk-test")
    book = Book("reader", "1", "测试书")
    chapter = Chapter("2", "第一章")
    provider = WereadProvider(credentials, httpx.MockTransport(respond), tmp_path / "resources", cache_reads=True)

    await provider.get_chapter(book, chapter)
    requests.clear()
    cached_doc = await provider.get_chapter(book, chapter, prefer_cache=True)
    assert not cached_doc.from_cache
    assert not cached_doc.verified_online
    assert requests == []

    get_chapter_calls: list[tuple[str, bool]] = []
    original_get_chapter = WereadProvider.get_chapter

    async def spy_get_chapter(
        self: WereadProvider, target_book: Book, target_chapter: Chapter, *, prefer_cache: bool = False,
    ) -> ChapterDocument:
        """记录 PositionSync 发起的章节读取参数并转发真实实现。"""
        get_chapter_calls.append((target_chapter.uid, prefer_cache))
        return await original_get_chapter(self, target_book, target_chapter, prefer_cache=prefer_cache)

    monkeypatch.setattr(WereadProvider, "get_chapter", spy_get_chapter)

    prepared = prepare_document(cached_doc.source, cached_doc.format)
    target_offset = cached_doc.source.index("你好")
    anchor = prepared.anchor_from_source(target_offset)

    # 1. 上传本地位置时，尽管已附着 prefer_cache=True 缓存正文，仍必须在线核实正文版本
    upload_sync = PositionSync(provider, ProgressStore(tmp_path / "upload.sqlite3"), book)
    upload_sync.record(cached_doc, anchor, updated_at=time() - 10)
    requests.clear()
    get_chapter_calls.clear()
    await upload_sync.sync()
    assert upload_sync.status == "同步成功"
    assert ("2", False) in get_chapter_calls
    assert "/web/book/chapter/e_0" in requests

    # 2. 采纳较新云端位置时，同样不得信任未在线核实的缓存正文，必须走 prefer_cache=False
    cloud.update(chapterUid=2, chapterOffset=utf16_length(source[:target_offset]), updateTime=time() - 5, progress=30)
    adopt_sync = PositionSync(provider, ProgressStore(tmp_path / "adopt.sqlite3"), book)
    adopt_sync.record(cached_doc, prepared.anchor_from_source(0), updated_at=time() - 200)
    requests.clear()
    get_chapter_calls.clear()
    await adopt_sync.sync()
    assert adopt_sync.remote is not None
    assert adopt_sync.status == "已采用较新云端位置"
    assert ("2", False) in get_chapter_calls
    assert "/web/book/chapter/e_0" in requests
