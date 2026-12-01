"""验证官方网关书架与目录的外部契约。"""

import io
import json
from pathlib import Path

import httpx
import pytest
from PIL import Image

from weread_tui.account.credentials import Credentials
from weread_tui.core.models import Chapter, ChapterDocument
from weread_tui.weread.provider import Book, ProviderError, WereadProvider
from weread_tui.weread.web_reader import ChapterUnavailable


async def test_bookshelf_to_catalogue_preserves_account_and_chapter_uid() -> None:
    """目录采用 chapterUid 而非序号，升级通知不阻断正常数据。"""
    requests: list[dict[str, object]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """按 request 返回自造的官方接口响应。"""
        assert request.headers["Authorization"] == "Bearer wrk-reader"
        data = json.loads(request.content)
        requests.append(data)
        if data["api_name"] == "/shelf/sync":
            return httpx.Response(
                200,
                json={
                    "books": [{"bookId": "book-1", "title": "中文书", "author": "作者"}],
                    "albums": [{"albumInfo": {"albumId": "audio-1", "name": "有声书"}}],
                    "mp": {"name": "文章收藏"},
                    "upgrade_info": {"latest_version": "1.0.7"},
                },
            )
        return httpx.Response(
            200,
            json={
                "chapters": [
                    {"chapterUid": 81, "chapterIdx": 1, "title": "第一部分", "level": 1},
                    {"chapterUid": 92, "chapterIdx": 2, "title": "第一章", "level": 2},
                ]
            },
        )

    provider = WereadProvider(
        Credentials(vid="reader", api_key="wrk-reader"), httpx.MockTransport(respond)
    )
    books = await provider.get_bookshelf()
    assert len(books) == 3
    assert books[0].account_id == "reader"
    assert books[1].kind == "audio"
    assert books[2].kind == "articles"
    assert provider.upgrade_available
    chapters = await provider.get_chapters(books[0])
    assert [(chapter.uid, chapter.level) for chapter in chapters] == [("81", 1), ("92", 2)]
    assert requests[1]["bookId"] == "book-1"
    assert requests[1]["skill_version"] == "1.0.6"


@pytest.mark.parametrize(
    "status,payload,expected",
    [
        (401, {}, "失效"),
        (429, {}, "频繁"),
        (200, {"errcode": -2012}, "失效"),
    ],
)
async def test_gateway_errors_are_actionable(
    status: int, payload: dict[str, object], expected: str
) -> None:
    """status 与 payload 表示服务错误，expected 为用户可执行的提示。"""

    def respond(request: httpx.Request) -> httpx.Response:
        """为 request 返回指定错误。"""
        return httpx.Response(status, json=payload)

    provider = WereadProvider(
        Credentials(vid="reader", api_key="wrk-key"), httpx.MockTransport(respond)
    )
    with pytest.raises(ProviderError, match=expected):
        await provider.get_bookshelf()


async def test_book_from_previous_account_is_not_requested() -> None:
    """当前账号不为上一账号的条目发送目录请求。"""

    def respond(request: httpx.Request) -> httpx.Response:
        """跨账号的 request 不应到达 HTTP 边界。"""
        raise AssertionError("不应请求另一账号的数据")

    provider = WereadProvider(
        Credentials(vid="new", api_key="wrk-key"), httpx.MockTransport(respond)
    )
    with pytest.raises(ProviderError, match="账号已变化"):
        await provider.get_chapters(Book("old", "book-1", "旧账号书籍"))


async def test_api_key_only_accounts_have_separate_book_identities() -> None:
    """单独补充 API Key 时，不同密钥不能共用空账号标识。"""

    def respond(request: httpx.Request) -> httpx.Response:
        """为 request 返回相同书籍，验证身份来自凭据范围而非书名。"""
        return httpx.Response(200, json={"books": [{"bookId": "same-book", "title": "同一本书"}]})

    first = WereadProvider(Credentials(api_key="wrk-first"), httpx.MockTransport(respond))
    second = WereadProvider(Credentials(api_key="wrk-second"), httpx.MockTransport(respond))
    first_book = (await first.get_bookshelf())[0]
    second_book = (await second.get_bookshelf())[0]
    assert first_book.account_id != second_book.account_id


async def test_get_chapters_filters_cover_across_online_and_cached_reads(tmp_path: Path) -> None:
    """tmp_path 隔离缓存；联网与离线缓存均移除封面条目，保留版权信息及含“封面”正文标题。"""
    online = True

    def respond(request: httpx.Request) -> httpx.Response:
        """按 request 的 bookId 返回含封面与无封面目录，并支持断网回退缓存。"""
        if not online:
            raise httpx.ConnectError("offline", request=request)
        data = json.loads(request.content)
        if data.get("bookId") == "with-cover":
            return httpx.Response(
                200,
                json={
                    "chapters": [
                        {"chapterUid": 1, "title": "封面", "level": 1},
                        {"chapterUid": 2, "title": "前言", "level": 1},
                        {"chapterUid": 117, "title": "封面设计背后的故事", "level": 1},
                    ]
                },
            )
        if data.get("bookId") == "cover-only":
            return httpx.Response(
                200,
                json={
                    "chapters": [
                        {"chapterUid": 1, "title": "Cover", "level": 1},
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "chapters": [
                    {"chapterUid": 1, "title": "版权信息", "level": 1},
                    {"chapterUid": 2, "title": "Cover", "level": 1},
                    {"chapterUid": 3, "title": "第一章", "level": 1},
                ]
            },
        )

    provider = WereadProvider(
        Credentials(vid="reader", api_key="wrk-key"),
        httpx.MockTransport(respond),
        tmp_path / "cache" / "resources",
        cache_reads=True,
    )
    with_cover = Book("reader", "with-cover", "带封面书")
    cover_only = Book("reader", "cover-only", "仅封面书")
    no_cover = Book("reader", "no-cover", "含英文封面书")

    online_chapters = await provider.get_chapters(with_cover)
    assert [(chapter.uid, chapter.title) for chapter in online_chapters] == [
        ("2", "前言"),
        ("117", "封面设计背后的故事"),
    ]
    assert await provider.get_chapters(cover_only) == []
    kept = await provider.get_chapters(no_cover)
    assert [(chapter.uid, chapter.title) for chapter in kept] == [
        ("1", "版权信息"),
        ("3", "第一章"),
    ]

    # 即使旧缓存已写入封面条目，清空会话目录缓存后的断网回退也同样过滤，不展示封面。
    assert provider.read_cache is not None
    provider.read_cache.save(
        ("chapters", "with-cover"),
        {
            "chapters": [
                {"uid": "1", "title": "封面", "level": 1},
                {"uid": "2", "title": "前言", "level": 1},
            ]
        },
    )
    provider.clear_session_cache()
    online = False
    cached_chapters = await provider.get_chapters(with_cover)
    assert [(chapter.uid, chapter.title) for chapter in cached_chapters] == [("2", "前言")]


class _TrackingTransport(httpx.AsyncBaseTransport):
    """在真实 HTTP 传输边界记录外发请求与连接池关闭次数。"""

    def __init__(self, handler: httpx.MockTransport) -> None:
        """handler 提供响应内容，aclose_calls 统计所属连接池关闭次数。"""
        self._handler = handler
        self.requests: list[httpx.Request] = []
        self.aclose_calls = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        """记录 request 并转发至受控 MockTransport。"""
        self.requests.append(request)
        return await self._handler.handle_async_request(request)

    async def aclose(self) -> None:
        """累计连接池关闭次数。"""
        self.aclose_calls += 1


async def test_provider_reuses_isolated_http_pools_and_closes_idempotently(tmp_path: Path) -> None:
    """tmp_path 隔离缓存；三个连接池按认证边界隔离复用，aclose 显式幂等释放。"""
    chapter_data = json.loads((Path(__file__).parents[1] / "fixtures/chapter.json").read_text())
    style_data = json.loads(
        (Path(__file__).parents[1] / "fixtures/hidden-heading-style.json").read_text()
    )
    picture = io.BytesIO()
    Image.new("RGB", (8, 8), "green").save(picture, format="PNG")
    png_bytes = picture.getvalue()

    def respond(request: httpx.Request) -> httpx.Response:
        """同时响应网关、网页会话、微信图片域与腾讯云外链域请求。"""
        path = request.url.path
        if path == "/api/agent/gateway":
            api = json.loads(request.content)["api_name"]
            if api == "/shelf/sync":
                return httpx.Response(200, json={"books": [{"bookId": "1", "title": "书"}]})
            if api == "/book/chapterinfo":
                return httpx.Response(
                    200, json={"chapters": [{"chapterUid": 2, "title": "第一章", "level": 1}]}
                )
            return httpx.Response(
                200,
                json={
                    "bookId": "1",
                    "book": {"chapterUid": 2, "chapterOffset": 0, "updateTime": 100},
                },
            )
        if path.startswith("/web/reader/"):
            state = {
                "reader": {
                    "psvts": "pool-ps",
                    "bookInfo": {"bookId": "1"},
                    "currentChapter": {"chapterUid": 2},
                }
            }
            return httpx.Response(
                200, text=f"<script>window.__INITIAL_STATE__={json.dumps(state)};</script>"
            )
        if path.startswith("/web/book/chapter/"):
            endpoint = path.rsplit("/", 1)[1]
            if endpoint == "e_2":
                return httpx.Response(200, text=style_data["part"])
            return httpx.Response(
                200, text=str(chapter_data["parts"][("e_0", "e_1", "e_3").index(endpoint)])
            )
        if path == "/web/book/chapterInfos":
            return httpx.Response(200, json=[{"bookId": "1", "updated": []}])
        if request.url.host == "res.weread.qq.com":
            return httpx.Response(
                200, content=png_bytes, headers={"set-cookie": "cdn_track=secret; Path=/"}
            )
        assert request.url.host == "wrco-40036.sh.gfp.tencent-cloud.com"
        return httpx.Response(200, content=png_bytes)

    transport = _TrackingTransport(httpx.MockTransport(respond))
    credentials = Credentials(vid="reader", skey="secret-skey", api_key="wrk-secret")
    provider = WereadProvider(credentials, transport, tmp_path / "resources")

    books = await provider.get_bookshelf()
    chapters = await provider.get_chapters(books[0])
    await provider.get_cloud_progress(books[0])
    document = await provider.get_chapter(books[0], chapters[0])
    await provider.get_stylesheet(document)
    illustrated = ChapterDocument(
        books[0],
        chapters[0],
        '<img src="https://res.weread.qq.com/first.png"><img src="https://wrco-40036.sh.gfp.tencent-cloud.com/second.png">',
        "epub",
    )
    images = await provider.get_images(illustrated)
    assert not images.missing

    # 整个复用期内不反复销毁重建连接池。
    assert transport.aclose_calls == 0

    gateway_reqs = [req for req in transport.requests if req.url.path == "/api/agent/gateway"]
    web_reqs = [
        req
        for req in transport.requests
        if req.url.host == "weread.qq.com" and req.url.path != "/api/agent/gateway"
    ]
    external_reqs = [
        req for req in transport.requests if req.url.host == "wrco-40036.sh.gfp.tencent-cloud.com"
    ]
    assert len(gateway_reqs) == 3 and web_reqs and external_reqs

    for req in gateway_reqs:
        assert req.headers.get("authorization") == "Bearer wrk-secret"
        assert (
            "cookie" not in req.headers
            and "x-skey" not in req.headers
            and "x-vid" not in req.headers
        )
    for req in web_reqs:
        assert "authorization" not in req.headers
        assert req.headers.get("x-skey") == "secret-skey"
    for req in external_reqs:
        assert "cookie" not in req.headers
        assert "authorization" not in req.headers
        assert "x-skey" not in req.headers and "x-vid" not in req.headers

    await provider.aclose()
    assert transport.aclose_calls == 3
    await provider.aclose()
    assert transport.aclose_calls == 3


async def test_provider_invalidates_web_pool_when_session_becomes_inactive(tmp_path: Path) -> None:
    """credentials.session.active 变为 False 时自动关闭旧网页连接池且不再发出带旧凭据的网页请求。"""
    chapter_data = json.loads((Path(__file__).parents[1] / "fixtures/chapter.json").read_text())

    def respond(request: httpx.Request) -> httpx.Response:
        """响应首次正常网页正文读取。"""
        if request.url.path.startswith("/web/reader/"):
            state = {
                "reader": {
                    "psvts": "ps-active",
                    "bookInfo": {"bookId": "1"},
                    "currentChapter": {"chapterUid": 2},
                }
            }
            return httpx.Response(
                200, text=f"<script>window.__INITIAL_STATE__={json.dumps(state)};</script>"
            )
        endpoint = request.url.path.rsplit("/", 1)[1]
        return httpx.Response(
            200, text=str(chapter_data["parts"][("e_0", "e_1", "e_3").index(endpoint)])
        )

    transport = _TrackingTransport(httpx.MockTransport(respond))
    credentials = Credentials(vid="reader", skey="secret-skey", api_key="wrk-secret")
    provider = WereadProvider(credentials, transport, tmp_path / "resources")
    book = Book("reader", "1", "书")
    chapter = Chapter("2", "第一章")

    await provider.get_chapter(book, chapter)
    before_requests = len(transport.requests)
    assert transport.aclose_calls == 0

    credentials.session.active = False
    with pytest.raises(ChapterUnavailable):
        await provider.get_chapter(book, chapter)
    assert transport.aclose_calls == 1
    assert len(transport.requests) == before_requests
    await provider.aclose()


async def test_get_chapters_reuses_session_cache_until_clear_session_cache(tmp_path: Path) -> None:
    """同会话重复读取目录直接复用内存缓存，clear_session_cache 后重新请求最新目录。"""
    version = 1
    chapter_requests = 0

    def respond(request: httpx.Request) -> httpx.Response:
        """按 version 返回不同目录并统计目录接口调用次数。"""
        nonlocal chapter_requests
        chapter_requests += 1
        chapters = (
            [{"chapterUid": 1, "title": "第一章", "level": 1}]
            if version == 1
            else [
                {"chapterUid": 1, "title": "第一章", "level": 1},
                {"chapterUid": 2, "title": "新增第二章", "level": 1},
            ]
        )
        return httpx.Response(200, json={"chapters": chapters})

    provider = WereadProvider(
        Credentials(vid="reader", api_key="wrk-key"),
        httpx.MockTransport(respond),
        tmp_path / "resources",
    )
    book = Book("reader", "b1", "书")

    first = await provider.get_chapters(book)
    first.append(Chapter("999", "外部篡改"))
    second = await provider.get_chapters(book)
    assert chapter_requests == 1
    assert [chapter.uid for chapter in second] == ["1"]

    version = 2
    provider.clear_session_cache()
    refreshed = await provider.get_chapters(book)
    assert chapter_requests == 2
    assert [chapter.uid for chapter in refreshed] == ["1", "2"]
    await provider.aclose()
