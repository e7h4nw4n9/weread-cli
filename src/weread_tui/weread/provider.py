"""微信读书统一数据入口；首版只调用官方只读能力。"""

from dataclasses import asdict, replace
from hashlib import sha256
from math import isfinite
from pathlib import Path
from typing import Any, TypeVar
from collections.abc import Awaitable, Callable

import httpx

from weread_tui.weread.constants import GATEWAY
from weread_tui.weread.constants import SKILL_VERSION
from weread_tui.weread.client import create_web_client
from weread_tui.weread.chapter_protocol import ContentError
from weread_tui.account.credentials import Credentials
from weread_tui.weread.web_reader import ChapterUnavailable, WebSessionExpired
from weread_tui.weread.write_client import renew_session
from weread_tui.core.diagnostics import debug, failure, info, warning
from weread_tui.reading.document import parse_content, ImageReference
from weread_tui.weread.web_reader import fetch_chapter
from weread_tui.weread.web_reader import fetch_stylesheet
from weread_tui.core.models import Book as Book
from weread_tui.core.models import Chapter as Chapter
from weread_tui.core.models import ChapterDocument as ChapterDocument
from weread_tui.weread.resources import ImageResources
from weread_tui.weread.resources import load_images
from weread_tui.sync.models import CloudProgress
from weread_tui.storage.read_cache import ReadCache


ReadValue = TypeVar("ReadValue")
COVER_TITLES = frozenset({"封面", "cover"})


def _filter_visible_chapters(chapters: list[Chapter]) -> list[Chapter]:
    """移除 chapters 中标题为“封面”或“Cover”的封面条目，所有书籍不再展示封面。"""
    return [chapter for chapter in chapters if chapter.title.strip().casefold() not in COVER_TITLES]


def reading_timestamp(value: object) -> float:
    """value 只接受有效的实际阅读 Unix 时间；缺失或异常时不猜测替代时间。"""
    if isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value) and value > 0:
        return float(value)
    return 0


class ProviderError(Exception):
    """可在阅读界面显示的数据源错误。"""


class AuthenticationExpired(ProviderError):
    """官方网关明确拒绝了当前凭据。"""


class ProviderUnavailable(ProviderError):
    """只读网关网络不可用，可采用已有的本地阅读缓存。"""


class WereadProvider:
    """对外统一书架与目录接口，网页正文能力在后续票据引入。"""

    capabilities = frozenset({"bookshelf", "chapters", "chapter_content", "cloud_progress"})

    def __init__(self, credentials: Credentials, transport: httpx.AsyncBaseTransport | None = None,
                 cache_root: Path | None = None, *, cache_reads: bool = False) -> None:
        """credentials 固定账号，transport/cache_root 指定边界，cache_reads 启用断网阅读缓存。"""
        self.credentials = replace(credentials)
        self.account_id = credentials.vid or f"key:{sha256(credentials.api_key.encode()).hexdigest()}"
        self.transport = transport
        self.cache_root = cache_root if cache_root is not None else Path.home() / ".cache/weread-tui/resources"
        self.upgrade_available = False
        self.read_cache = ReadCache(self.cache_root.parent / "reading", self.account_id) if cache_reads else None
        self.using_cache = False

    async def _read_web(self, operation: Callable[[httpx.AsyncClient], Awaitable[ReadValue]], target_path: str) -> ReadValue:
        """只读 operation 认证失败后至多续期并重读一次，写操作不使用此入口。"""
        session = self.credentials.session
        generation = session.generation
        try:
            async with create_web_client(self.credentials, self.transport) as client:
                return await operation(client)
        except WebSessionExpired as error:
            target_path = error.target or target_path
            warning("web_session.authentication", code=error.code, generation=session.generation)
        if not session.active:
            raise ChapterUnavailable("账号会话已变化，请重新打开书籍。")
        try:
            async with session.lock:
                if generation == session.generation:
                    async with create_web_client(self.credentials, self.transport) as client:
                        try:
                            result = await renew_session(client, target_path)
                            renewed = result.get("succ") == 1 and not result.get("errCode", result.get("errcode", 0))
                        except httpx.HTTPStatusError as error:
                            if error.response.status_code != 401:
                                raise
                            renewed = False
                        if renewed and generation == session.generation:
                            session.generation += 1
                        debug("web_session.renewal", confirmed=renewed, generation=session.generation)
                else:
                    renewed = True
            if renewed:
                try:
                    async with create_web_client(self.credentials, self.transport) as client:
                        return await operation(client)
                except WebSessionExpired:
                    pass
            # 独立核验网页登录，资源端拒绝不直接等同整个账号会话失效。
            async with create_web_client(self.credentials, self.transport) as client:
                response = await client.get("/api/skills/apikeyGet", params={"only_show": "1"})
                if response.status_code == 401:
                    raise WebSessionExpired("网页会话已失效，请重新扫码登录。")
                response.raise_for_status()
                data = response.json()
                if data.get("errCode", data.get("errcode", 0)) in (-2010, -2012):
                    raise WebSessionExpired("网页会话已失效，请重新扫码登录。")
            raise ChapterUnavailable("网页登录未确认失效，但当前阅读资源仍不可用，请稍后重试。")
        except (WebSessionExpired, ChapterUnavailable):
            raise
        except (httpx.HTTPError, ValueError) as error:
            failure("web_session.renewal", error)
            raise ChapterUnavailable("网页续期暂不可用，登录凭据已保留，请稍后重试。") from None

    async def _request(self, api_name: str, **parameters: str) -> dict[str, Any]:
        """调用 api_name，只读业务 parameters 与版本字段保持平铺。"""
        if not self.credentials.api_key:
            raise AuthenticationExpired("请先补充官方 API Key。")
        try:
            async with httpx.AsyncClient(transport=self.transport, timeout=20) as client:
                response = await client.post(
                    GATEWAY, headers={"Authorization": f"Bearer {self.credentials.api_key}"},
                    json={"api_name": api_name, "skill_version": SKILL_VERSION, **parameters},
                )
                if response.status_code in (401, 403):
                    raise AuthenticationExpired("官方 API Key 已失效，请重新登录或补充密钥。")
                if response.status_code == 429:
                    raise ProviderError("请求过于频繁，请稍后刷新。")
                response.raise_for_status()
                data: dict[str, Any] = response.json()
                if not isinstance(data, dict):
                    raise ProviderError("微信读书返回格式异常，请稍后刷新。")
        except httpx.RequestError:
            raise ProviderUnavailable("暂时无法连接微信读书，请检查网络后刷新。") from None
        except httpx.HTTPError:
            raise ProviderError("暂时无法连接微信读书，请检查网络后刷新。") from None
        except ValueError:
            raise ProviderError("微信读书返回格式异常，请稍后刷新。") from None
        code = data.get("errcode", 0)
        if code in (-2010, -2012):
            raise AuthenticationExpired("官方 API Key 已失效，请重新登录或补充密钥。")
        if code:
            raise ProviderError(f"微信读书接口返回错误（{code}），请稍后刷新。")
        if data.get("upgrade_info"):
            self.upgrade_available = True
        return data

    async def get_bookshelf(self) -> list[Book]:
        """返回全部可见书架条目，非电子书明确标记类型。"""
        try:
            data = await self._request("/shelf/sync")
        except ProviderUnavailable:
            cached = self.read_cache.load(("shelf",)) if self.read_cache else None
            if cached is None:
                raise
            self.using_cache = True
            warning("cache.fallback", resource="bookshelf")
            return [Book(**book) for book in cached["books"]]
        account = self.account_id
        books = [Book(account, str(book["bookId"]), str(book["title"]), str(book.get("author", "")),
                      pinned=book.get("isTop") == 1, read_updated_at=reading_timestamp(book.get("readUpdateTime")))
                 for book in data.get("books", [])]
        for entry in data.get("albums", []):
            album = entry["albumInfo"]
            books.append(Book(account, str(album["albumId"]), str(album["name"]),
                              str(album.get("authorName", "")), kind="audio",
                              pinned=entry.get("albumInfoExtra", {}).get("isTop") == 1,
                              read_updated_at=reading_timestamp(entry.get("albumInfoExtra", {}).get("lectureReadUpdateTime"))))
        if data.get("mp"):
            books.append(Book(account, "mp", "文章收藏", kind="articles"))
        if self.read_cache is not None:
            self.read_cache.save(("shelf",), {"books": [asdict(book) for book in books]})
        return books

    async def get_chapters(self, book: Book) -> list[Chapter]:
        """读取 book 的层级目录，不混用账号，也不为有声书请求电子书目录。"""
        if book.account_id != self.account_id:
            raise ProviderError("账号已变化，请重新打开书架。")
        if book.kind != "book":
            raise ProviderError("首版暂不支持有声书或文章收藏阅读。")
        try:
            data = await self._request("/book/chapterinfo", bookId=book.book_id)
        except ProviderUnavailable:
            cached = self.read_cache.load(("chapters", book.book_id)) if self.read_cache else None
            if cached is None:
                raise
            self.using_cache = True
            warning("cache.fallback", resource="chapters", book_id=book.book_id)
            return _filter_visible_chapters([Chapter(**chapter) for chapter in cached["chapters"]])
        chapters = _filter_visible_chapters([
            Chapter(str(chapter["chapterUid"]), str(chapter["title"]), int(chapter.get("level", 1)))
            for chapter in data.get("chapters", [])
        ])
        if self.read_cache is not None:
            self.read_cache.save(("chapters", book.book_id), {"chapters": [asdict(chapter) for chapter in chapters]})
        return chapters

    async def get_chapter(self, book: Book, chapter: Chapter, *, prefer_cache: bool = False) -> ChapterDocument:
        """读取当前账号 book 中的 chapter，保留原文；prefer_cache 允许优先命中本地缓存。"""
        if book.account_id != self.account_id:
            raise ProviderError("账号已变化，请重新打开书架。")
        if not self.credentials.skey:
            raise ContentError("缺少网页会话，请先扫码登录。")
        key = ("chapter", book.book_id, chapter.uid)
        if prefer_cache and self.read_cache is not None:
            cached = self.read_cache.load(key)
            if cached is not None:
                debug("cache.hit", resource="chapter", book_id=book.book_id, chapter_uid=chapter.uid)
                return ChapterDocument(book, chapter, cached["source"], cached["format"], from_cache=False, verified_online=False)
        try:
            source, format_name = await self._read_web(
                lambda client: fetch_chapter(client, book.book_id, chapter.uid), "/web/reader/")
        except ChapterUnavailable:
            cached = self.read_cache.load(key) if self.read_cache else None
            if cached is None:
                raise
            self.using_cache = True
            warning("cache.fallback", resource="chapter", book_id=book.book_id, chapter_uid=chapter.uid)
            return ChapterDocument(book, chapter, cached["source"], cached["format"], from_cache=True, verified_online=False)
        if self.read_cache is not None:
            self.read_cache.save(key, {"source": source, "format": format_name})
        return ChapterDocument(book, chapter, source, format_name)

    async def get_cloud_progress(self, book: Book) -> CloudProgress | None:
        """只读获取 book 的云端位置，更新时间仅取 book.updateTime。"""
        if book.account_id != self.account_id:
            raise ProviderError("账号已变化，请重新打开书架。")
        data = await self._request("/book/getprogress", bookId=book.book_id)
        if str(data.get("bookId", "")) != book.book_id:
            raise ProviderError("云端进度的书籍标识不匹配，未恢复该位置。")
        position = data.get("book")
        if not isinstance(position, dict) or not position.get("chapterUid"):
            return None
        offset = position.get("chapterOffset")
        if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
            raise ProviderError("云端章内偏移无效，未恢复该位置。")
        stamp = position.get("updateTime")
        updated_at = float(stamp) if isinstance(stamp, (int, float)) and not isinstance(stamp, bool) else None
        if updated_at is not None and (not isfinite(updated_at) or updated_at <= 0):
            updated_at = None
        percentage = position.get("progress")
        percentage = percentage if type(percentage) is int and 0 <= percentage <= 100 else None
        return CloudProgress(self.account_id, book.book_id, str(position["chapterUid"]), offset, updated_at, percentage)

    async def get_images(self, document: ChapterDocument) -> ImageResources:
        """获取 document 的图片，按当前账号及内容版本复用缓存。"""
        if document.book.account_id != self.account_id:
            raise ProviderError("账号已变化，请重新打开书架。")
        try:
            return await self._read_web(lambda client: load_images(client, document, self.cache_root, self.transport),
                                        "/web/book/chapterInfos")
        except ChapterUnavailable as error:
            failure("render.images.unavailable", error, book_id=document.book.book_id, chapter_uid=document.chapter.uid)
            references = list(dict.fromkeys(block.src for block in parse_content(document) if isinstance(block, ImageReference)))
            return ImageResources(missing=references, warning=str(error))

    async def get_stylesheet(self, document: ChapterDocument, *, prefer_cache: bool = False) -> str:
        """获取 document 的原书排版样式，TXT 不请求 EPUB 样式；prefer_cache 允许优先命中本地缓存。"""
        if document.book.account_id != self.account_id:
            raise ProviderError("账号已变化，请重新打开书架。")
        if document.format == "txt":
            return ""
        key = ("stylesheet", document.book.book_id, document.chapter.uid, document.revision)
        if prefer_cache and self.read_cache is not None:
            cached = self.read_cache.load(key)
            if cached is not None:
                debug("cache.hit", resource="stylesheet", book_id=document.book.book_id, chapter_uid=document.chapter.uid)
                return str(cached["stylesheet"])
        try:
            stylesheet = await self._read_web(
                lambda client: fetch_stylesheet(client, document.book.book_id, document.chapter.uid), "/web/book/chapter/e_2")
        except ChapterUnavailable:
            cached = self.read_cache.load(key) if self.read_cache else None
            if cached is None:
                raise
            self.using_cache = True
            warning("cache.fallback", resource="stylesheet", book_id=document.book.book_id, chapter_uid=document.chapter.uid)
            return str(cached["stylesheet"])
        if self.read_cache is not None:
            self.read_cache.save(key, {"stylesheet": stylesheet})
        return stylesheet

    async def prefetch_chapter(self, book: Book, chapter: Chapter) -> bool:
        """静默预缓存 book 中 chapter 的正文、原书样式与插图，失败仅记录脱敏日志且不污染离线状态。"""
        if self.read_cache is None or book.account_id != self.account_id or not self.credentials.skey:
            return False
        key = ("chapter", book.book_id, chapter.uid)
        try:
            cached = self.read_cache.load(key)
            if cached is not None:
                document = ChapterDocument(book, chapter, cached["source"], cached["format"])
                from_cache = True
            else:
                source, format_name = await self._read_web(
                    lambda client: fetch_chapter(client, book.book_id, chapter.uid), "/web/reader/")
                self.read_cache.save(key, {"source": source, "format": format_name})
                document = ChapterDocument(book, chapter, source, format_name)
                from_cache = False
            if document.format != "txt":
                style_key = ("stylesheet", book.book_id, chapter.uid, document.revision)
                if self.read_cache.load(style_key) is None:
                    try:
                        stylesheet = await self._read_web(
                            lambda client: fetch_stylesheet(client, book.book_id, chapter.uid), "/web/book/chapter/e_2")
                        self.read_cache.save(style_key, {"stylesheet": stylesheet})
                    except (WebSessionExpired, ProviderError, ContentError, OSError) as error:
                        warning("chapter.prefetch.stylesheet_failed", book_id=book.book_id,
                                chapter_uid=chapter.uid, exception=type(error).__name__)
            images = await self.get_images(document)
            info("chapter.prefetch.completed", book_id=book.book_id, chapter_uid=chapter.uid,
                 from_cache=from_cache, images_cached=len(images.paths))
            return True
        except (WebSessionExpired, ProviderError, ContentError, OSError) as error:
            warning("chapter.prefetch.failed", book_id=book.book_id, chapter_uid=chapter.uid,
                    exception=type(error).__name__)
            return False
