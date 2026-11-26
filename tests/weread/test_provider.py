"""验证官方网关书架与目录的外部契约。"""

import json
from pathlib import Path

import httpx
import pytest

from weread_tui.account.credentials import Credentials
from weread_tui.weread.provider import Book
from weread_tui.weread.provider import ProviderError
from weread_tui.weread.provider import WereadProvider


async def test_bookshelf_to_catalogue_preserves_account_and_chapter_uid() -> None:
    """目录采用 chapterUid 而非序号，升级通知不阻断正常数据。"""
    requests: list[dict[str, object]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """按 request 返回自造的官方接口响应。"""
        assert request.headers["Authorization"] == "Bearer wrk-reader"
        data = json.loads(request.content)
        requests.append(data)
        if data["api_name"] == "/shelf/sync":
            return httpx.Response(200, json={
                "books": [{"bookId": "book-1", "title": "中文书", "author": "作者"}],
                "albums": [{"albumInfo": {"albumId": "audio-1", "name": "有声书"}}],
                "mp": {"name": "文章收藏"}, "upgrade_info": {"latest_version": "1.0.7"},
            })
        return httpx.Response(200, json={"chapters": [
            {"chapterUid": 81, "chapterIdx": 1, "title": "第一部分", "level": 1},
            {"chapterUid": 92, "chapterIdx": 2, "title": "第一章", "level": 2},
        ]})

    provider = WereadProvider(Credentials(vid="reader", api_key="wrk-reader"), httpx.MockTransport(respond))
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


@pytest.mark.parametrize("status,payload,expected", [
    (401, {}, "失效"),
    (429, {}, "频繁"),
    (200, {"errcode": -2012}, "失效"),
])
async def test_gateway_errors_are_actionable(status: int, payload: dict[str, object], expected: str) -> None:
    """status 与 payload 表示服务错误，expected 为用户可执行的提示。"""
    def respond(request: httpx.Request) -> httpx.Response:
        """为 request 返回指定错误。"""
        return httpx.Response(status, json=payload)

    provider = WereadProvider(Credentials(vid="reader", api_key="wrk-key"), httpx.MockTransport(respond))
    with pytest.raises(ProviderError, match=expected):
        await provider.get_bookshelf()


async def test_book_from_previous_account_is_not_requested() -> None:
    """当前账号不为上一账号的条目发送目录请求。"""
    def respond(request: httpx.Request) -> httpx.Response:
        """跨账号的 request 不应到达 HTTP 边界。"""
        raise AssertionError("不应请求另一账号的数据")

    provider = WereadProvider(Credentials(vid="new", api_key="wrk-key"), httpx.MockTransport(respond))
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
            return httpx.Response(200, json={"chapters": [
                {"chapterUid": 1, "title": "封面", "level": 1},
                {"chapterUid": 2, "title": "前言", "level": 1},
                {"chapterUid": 117, "title": "封面设计背后的故事", "level": 1},
            ]})
        if data.get("bookId") == "cover-only":
            return httpx.Response(200, json={"chapters": [
                {"chapterUid": 1, "title": "Cover", "level": 1},
            ]})
        return httpx.Response(200, json={"chapters": [
            {"chapterUid": 1, "title": "版权信息", "level": 1},
            {"chapterUid": 2, "title": "Cover", "level": 1},
            {"chapterUid": 3, "title": "第一章", "level": 1},
        ]})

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

    # 即使旧缓存已写入封面条目，断网回退也同样过滤，不展示封面。
    assert provider.read_cache is not None
    provider.read_cache.save(("chapters", "with-cover"), {"chapters": [
        {"uid": "1", "title": "封面", "level": 1},
        {"uid": "2", "title": "前言", "level": 1},
    ]})
    online = False
    cached_chapters = await provider.get_chapters(with_cover)
    assert [(chapter.uid, chapter.title) for chapter in cached_chapters] == [("2", "前言")]
