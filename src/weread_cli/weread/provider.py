"""微信读书统一数据入口；首版只调用官方只读能力。"""

from collections.abc import Awaitable, Callable
from dataclasses import asdict, replace
from hashlib import sha256
from math import isfinite
from pathlib import Path
from time import monotonic
from typing import Any, TypeVar

import httpx

from weread_cli.account.credentials import Credentials
from weread_cli.account.web_session import (
    AUTH_COOKIE_NAMES,
    ResponseAccountMismatch,
    SessionRenewal,
)
from weread_cli.core.diagnostics import debug, failure, info, warning
from weread_cli.core.models import Book as Book
from weread_cli.core.models import Chapter as Chapter
from weread_cli.core.models import ChapterDocument as ChapterDocument
from weread_cli.core.paths import resources_cache_dir
from weread_cli.reading.document import ImageReference, parse_content
from weread_cli.storage.image_cache import ImageCache
from weread_cli.storage.read_cache import ReadCache
from weread_cli.sync.models import CloudProgress
from weread_cli.weread.chapter_protocol import ContentError
from weread_cli.weread.client import build_session_cookies, create_web_client
from weread_cli.weread.constants import GATEWAY, SKILL_VERSION, USER_AGENT
from weread_cli.weread.resources import ImageResources, load_images
from weread_cli.weread.web_reader import (
    ChapterPageState,
    ChapterUnavailable,
    WebSessionExpired,
    fetch_chapter_with_page_state,
    fetch_stylesheet,
)
from weread_cli.weread.write_client import (
    AUTH_ERROR_CODES,
    matching_account,
    renew_session,
    renewal_allows_retry,
)
from weread_cli.weread.write_protocol import WriteContext

ReadValue = TypeVar("ReadValue")
COVER_TITLES = frozenset({"封面", "cover"})
PSVTS_TTL_SECONDS = 30.0
WRITE_ACCOUNT_CHECK_TTL_SECONDS = 600.0
WRITE_CONTEXT_TTL_SECONDS = 1500.0


def _filter_visible_chapters(chapters: list[Chapter]) -> list[Chapter]:
    """移除 chapters 中标题为“封面”或“Cover”的封面条目，所有书籍不再展示封面。"""
    return [chapter for chapter in chapters if chapter.title.strip().casefold() not in COVER_TITLES]


def reading_timestamp(value: object) -> float:
    """value 只接受有效的实际阅读 Unix 时间；缺失或异常时不猜测替代时间。"""
    if (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and isfinite(value)
        and value > 0
    ):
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

    def __init__(
        self,
        credentials: Credentials,
        transport: httpx.AsyncBaseTransport | None = None,
        cache_root: Path | None = None,
        *,
        cache_reads: bool = False,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        """credentials 固定账号，transport/cache_root 指定边界，cache_reads 启用断网阅读缓存，clock 提供单调时钟源。"""
        self.credentials = replace(credentials)
        self._clock = clock
        self.account_id = (
            credentials.vid or f"key:{sha256(credentials.api_key.encode()).hexdigest()}"
        )
        self.transport = transport
        self.cache_root = cache_root if cache_root is not None else resources_cache_dir()
        self.upgrade_available = False
        self.read_cache = (
            ReadCache(self.cache_root.parent / "reading", self.account_id) if cache_reads else None
        )
        self.using_cache = False
        self._gateway_client: httpx.AsyncClient | None = None
        self._web_client: httpx.AsyncClient | None = None
        self._web_client_generation = -1
        self._download_client: httpx.AsyncClient | None = None
        self._chapters_cache: dict[str, list[Chapter]] = {}
        self._chapter_page_cache: dict[tuple[str, str], tuple[ChapterPageState, float]] = {}
        self._tar_cache: dict[str, dict[str, str]] = {}
        self._write_contexts: dict[tuple[str, str], tuple[WriteContext, float]] = {}
        self._write_context_epoch = 0
        self._observed_renewal_epoch = self.renewal_epoch

        self._last_write_account_check_at: float | None = None
        self._checked_write_account_generation = -1

    def clear_session_cache(self) -> None:
        """清空当前会话内存中的书籍目录、短期页面状态令牌、写回上下文与资源包索引缓存。"""
        self._chapters_cache.clear()
        self._chapter_page_cache.clear()
        self._tar_cache = {}
        self.invalidate_write_context()

    def _store_chapter_page(self, book_id: str, chapter_uid: str, page: ChapterPageState) -> None:
        """在内存中短期保存 book_id/chapter_uid 的页面状态及页面时钟，供紧随的样式请求复用。"""
        self._observe_renewal()
        if page.renewal_epoch is None or page.renewal_epoch == self.renewal_epoch:
            self._chapter_page_cache[(book_id, chapter_uid)] = (
                page,
                self._clock() + PSVTS_TTL_SECONDS,
            )

    def _pop_chapter_page(self, book_id: str, chapter_uid: str) -> ChapterPageState | None:
        """取出并返回 book_id/chapter_uid 尚未过期的短期页面状态；过期或缺失返回 None。"""
        entry = self._chapter_page_cache.pop((book_id, chapter_uid), None)
        if entry is None:
            return None
        page, expires_at = entry
        return page if expires_at > self._clock() else None

    def _get_gateway_client(self) -> httpx.AsyncClient:
        """惰性创建并复用仅用于官方 API 网关的连接池，不携带网页 Cookie。"""
        if self._gateway_client is None or self._gateway_client.is_closed:
            self._gateway_client = httpx.AsyncClient(transport=self.transport, timeout=20)
        return self._gateway_client

    def web_client(self) -> httpx.AsyncClient:
        """惰性创建并复用共享网页会话连接池，会话代次变化时原地同步认证 Cookie 与 X-Skey。"""
        self._observe_renewal()
        if self._web_client is None or self._web_client.is_closed:
            self._web_client = create_web_client(self.credentials, self.transport)
            self._web_client_generation = self.credentials.session.generation
        elif self._web_client_generation != self.credentials.session.generation:
            cookies, current_skey = build_session_cookies(self.credentials)
            # 仅替换微信读书认证 Cookie，保留服务端续期下发的非认证会话 Cookie。
            auth_names = AUTH_COOKIE_NAMES | {
                str(item["name"]) for item in self.credentials.session.cookies
            }
            for name in auth_names:
                self._web_client.cookies.delete(name)
            for cookie in cookies.jar:
                self._web_client.cookies.jar.set_cookie(cookie)
            self._web_client.headers["X-Skey"] = current_skey
            self._web_client_generation = self.credentials.session.generation
        return self._web_client

    @property
    def has_web_session(self) -> bool:
        """返回当前提供者是否持有可用的网页会话令牌。"""
        return bool(self.credentials.skey)

    @property
    def write_context_epoch(self) -> tuple[int, int]:
        """返回共享续期和本地缓存两种代次，供调用方丢弃过期预取结果。"""
        return self.renewal_epoch, self._write_context_epoch

    @property
    def renewal_epoch(self) -> int:
        """返回共享续期代次，供原请求记录是否已有其他请求续期。"""
        return self.credentials.session.renewal_epoch

    def needs_write_account_check(self) -> bool:
        """判断首次写回、会话代次变化或超出 10 分钟窗口时是否需要核对账号。"""
        self._observe_renewal()
        return (
            self._last_write_account_check_at is None
            or self._checked_write_account_generation != self.credentials.session.generation
            or self._clock() - self._last_write_account_check_at >= WRITE_ACCOUNT_CHECK_TTL_SECONDS
        )

    def cached_write_context(
        self, book_id: str, chapter_uid: str, *, require_timing_token: bool = False
    ) -> WriteContext | None:
        """读取同会话内未过期的 book_id/chapter_uid 写回上下文；超时或缺少所需 token 时返回 None。"""
        self._observe_renewal()
        entry = self._write_contexts.get((book_id, chapter_uid))
        if entry is None:
            return None
        context, stored_at = entry
        # 25 分钟单调时钟惰性过期，避免同章长停留复用老化上下文；不新增后台保活轮询。
        if self._clock() - stored_at >= WRITE_CONTEXT_TTL_SECONDS:
            self._write_contexts.pop((book_id, chapter_uid), None)
            return None
        if require_timing_token and not context.token:
            return None
        return context

    def write_context_age(self, book_id: str, chapter_uid: str) -> float | None:
        """返回 book_id/chapter_uid 已缓存写回上下文的存活秒数（取整 1 位小数），未命中返回 None。"""
        self._observe_renewal()
        entry = self._write_contexts.get((book_id, chapter_uid))
        if entry is None:
            return None
        _, stored_at = entry
        return round(max(0.0, self._clock() - stored_at), 1)

    def store_write_context(self, context: WriteContext) -> None:
        """将 context 及其写入单调时间缓存在当前会话内存中，供同章后续写回复用。"""
        self._observe_renewal()
        self._write_contexts[(context.book_id, context.chapter_uid)] = (context, self._clock())

    def invalidate_write_context(
        self, book_id: str | None = None, chapter_uid: str | None = None
    ) -> None:
        """按 book_id/chapter_uid 使单章上下文失效，任一参数为空时清空当前会话全部缓存上下文并递增代次。"""
        if book_id is None or chapter_uid is None:
            self._write_contexts.clear()
            self._write_context_epoch += 1
        else:
            self._write_contexts.pop((book_id, chapter_uid), None)

    async def _call_write_auth(
        self, operation: Callable[[], Awaitable[ReadValue]], expired_message: str
    ) -> ReadValue:
        """执行认证相关请求 operation，将 HTTP 3xx/401/403 转为带 expired_message 的 WebSessionExpired，其余错误原样抛出。"""
        try:
            return await operation()
        except httpx.HTTPStatusError as error:
            status_code = error.response.status_code
            if status_code in (401, 403) or 300 <= status_code < 400:
                raise WebSessionExpired(expired_message) from None
            raise

    async def _verify_write_account(
        self, client: httpx.AsyncClient, expired_message: str, mismatch_message: str
    ) -> None:
        """通过 client 核对读写账号一致，401/403 报 expired_message，账号不匹配报 mismatch_message。"""
        matched = await self._call_write_auth(
            lambda: matching_account(client, self.credentials.api_key), expired_message
        )
        if not matched:
            raise WebSessionExpired(mismatch_message)

    async def ensure_write_account(self) -> None:
        """确认当前网页会话可写入对应官方网关账号，仅在会话保鲜窗口内复用结果。"""
        session = self.credentials.session
        if not session.active:
            raise WebSessionExpired("网页会话已失效。")
        if not self.needs_write_account_check():
            return
        async with session.lock:
            if not session.active:
                raise WebSessionExpired("网页会话已失效。")
            if self.needs_write_account_check():
                await self._verify_write_account(
                    self.web_client(), "读写账号核对已失效。", "读写账号未匹配。"
                )
                self._last_write_account_check_at = self._clock()
                self._checked_write_account_generation = session.generation

    async def _renew_web_session(
        self,
        *,
        expected_epoch: int,
        rejection_code: int | None,
        target_path: str,
        writing: bool = False,
    ) -> tuple[dict[str, Any], bool]:
        """在同一会话锁内协调续期；writing 为真时复用前必须已做同账号双重核对。"""
        session = self.credentials.session
        key = self.credentials.api_key if writing else None
        async with session.lock:
            if not session.active:
                await self._close_web_client()
                if writing:
                    raise WebSessionExpired("网页会话已失效。")
                raise ChapterUnavailable("账号会话已变化，请重新打开书籍。")
            previous = session.renewal
            if (
                session.renewal_epoch != expected_epoch
                and previous is not None
                and previous.generation == session.generation
            ):
                self._observe_renewal()
                response = previous.response
                if isinstance(response, Exception):
                    raise self._renewal_error(response)
                allowed = renewal_allows_retry(
                    response, rejection_code=rejection_code, target_path=target_path
                )
                if not writing or not allowed:
                    return response, allowed
                if previous.checked_key == key:
                    await self._verify_after_renewal(previous)
                    return response, True

            self._invalidate_renewal_caches()
            client = self.web_client()
            if writing:
                await self._verify_write_account(client, "读写账号核对已失效。", "读写账号未匹配。")
            generation = session.generation
            try:
                response = await renew_session(client, target_path)
            except (httpx.HTTPError, ValueError) as error:
                session.renewal_epoch += 1
                self._observed_renewal_epoch = session.renewal_epoch
                session.renewal = SessionRenewal(self._renewal_error(error), session.generation)
                raise
            allowed = renewal_allows_retry(
                response, rejection_code=rejection_code, target_path=target_path
            )
            if allowed and generation == session.generation:
                session.generation += 1
            session.renewal_epoch += 1
            self._observed_renewal_epoch = session.renewal_epoch
            renewal = SessionRenewal(response, session.generation, key)
            session.renewal = renewal
            if allowed and writing:
                await self._verify_after_renewal(renewal)
            return response, allowed

    async def _verify_after_renewal(self, renewal: SessionRenewal) -> None:
        """在续期锁内完成同轮后核对，等待者复用核对结果。"""
        if renewal.post_error is not None:
            raise self._renewal_error(renewal.post_error)
        if renewal.post_checked:
            return
        session = self.credentials.session
        try:
            await self._verify_write_account(
                self.web_client(), "续期后账号核对已失效。", "续期后账号未匹配。"
            )
        except (httpx.HTTPError, ValueError, WebSessionExpired) as error:
            session.renewal = replace(
                renewal, generation=session.generation, post_error=self._renewal_error(error)
            )
            raise
        session.renewal = replace(renewal, generation=session.generation, post_checked=True)

    @staticmethod
    def _renewal_error(error: Exception) -> Exception:
        """重建续期异常供等待者使用，保留 HTTP 分类并避免共享堆栈。"""
        if isinstance(error, httpx.HTTPStatusError):
            return httpx.HTTPStatusError(
                "网页续期请求失败。", request=error.request, response=error.response
            )
        if isinstance(error, ResponseAccountMismatch):
            return ResponseAccountMismatch("网页续期响应的账号不匹配。")
        if isinstance(error, httpx.RequestError):
            return httpx.RequestError("网页续期网络不可用。")
        if isinstance(error, WebSessionExpired):
            return WebSessionExpired("续期后账号核对已失效。")
        return ValueError("网页续期回执无效。")

    def _observe_renewal(self) -> None:
        """首次使用其他 Provider 续期后的会话时，使本地上下文缓存失效。"""
        epoch = self.renewal_epoch
        if self._observed_renewal_epoch != epoch:
            self._observed_renewal_epoch = epoch
            self._invalidate_renewal_caches()

    def _invalidate_renewal_caches(self) -> None:
        """丢弃此 Provider 续期前的上下文和资源索引。"""
        self._last_write_account_check_at = None
        self.invalidate_write_context()
        self._chapter_page_cache.clear()
        self._tar_cache = {}

    async def renew_write_session(
        self, *, expected_epoch: int, rejection_code: int | None, target_path: str
    ) -> None:
        """收到明确拒绝后续期，只有账号已核对且本请求可重试才返回。"""
        renewal, allowed = await self._call_write_auth(
            lambda: self._renew_web_session(
                expected_epoch=expected_epoch,
                rejection_code=rejection_code,
                target_path=target_path,
                writing=True,
            ),
            "网页会话续期已失效。",
        )
        code = renewal.get("errCode", renewal.get("errcode"))
        if type(code) is int and code in AUTH_ERROR_CODES:
            raise WebSessionExpired("网页会话续期已失效。")
        success = renewal.get("succ")
        if not allowed:
            if "succ" not in renewal:
                success_state = "missing"
            elif success == 1:
                success_state = "confirmed"
            elif success == 0:
                success_state = "failed"
            elif success == "1":
                success_state = "string_one"
            else:
                success_state = "other"
            warning(
                "web_session.write_renewal_unconfirmed",
                succ_state=success_state,
                response_empty=not renewal,
                has_error_code=bool(code),
                error_code=code if type(code) is int else None,
            )
            raise ValueError("网页会话续期未确认，未写入位置。")
        self._last_write_account_check_at = self._clock()
        self._checked_write_account_generation = self.credentials.session.generation

    async def _close_web_client(self) -> None:
        """关闭并清除当前网页会话连接池、写回续期窗口及短期状态令牌。"""
        client = self._web_client
        self._web_client = None
        self._web_client_generation = -1
        self._chapter_page_cache.clear()
        self.invalidate_write_context()
        self._last_write_account_check_at = None
        if client is not None and not client.is_closed:
            await client.aclose()

    def _get_download_client(self) -> httpx.AsyncClient:
        """惰性创建并复用无认证凭据的外链图片下载连接池，响应后丢弃 Set-Cookie 防止串域泄露。"""
        if self._download_client is None or self._download_client.is_closed:
            identity = self.credentials.user_agent or USER_AGENT
            client = httpx.AsyncClient(
                transport=self.transport,
                timeout=20,
                headers={"User-Agent": identity},
            )

            async def discard_cookies(_response: httpx.Response) -> None:
                """丢弃下载响应写入的 Cookie，保持外链下载连接池始终无状态。"""
                client.cookies.clear()

            client.event_hooks["response"].append(discard_cookies)
            self._download_client = client
        return self._download_client

    async def aclose(self) -> None:
        """幂等关闭当前数据提供者持有的三个隔离异步 HTTP 连接池。"""
        clients = (self._gateway_client, self._web_client, self._download_client)
        self._gateway_client = None
        self._web_client = None
        self._download_client = None
        self._web_client_generation = -1
        self._chapter_page_cache.clear()
        self.invalidate_write_context()
        self._last_write_account_check_at = None
        for client in clients:
            if client is not None and not client.is_closed:
                await client.aclose()

    async def _read_web(
        self, operation: Callable[[httpx.AsyncClient], Awaitable[ReadValue]], target_path: str
    ) -> ReadValue:
        """只读 operation 认证失败后至多续期并重读一次，写操作不使用此入口。"""
        session = self.credentials.session
        if not session.active:
            await self._close_web_client()
            raise ChapterUnavailable("账号会话已变化，请重新打开书籍。")
        renewal_epoch = session.renewal_epoch
        try:
            return await operation(self.web_client())
        except WebSessionExpired as error:
            if error.code == -2013:
                raise
            target_path = error.target or target_path
            rejection_code = error.code
            if error.renewal_epoch is not None:
                renewal_epoch = error.renewal_epoch
            warning("web_session.authentication", code=error.code, generation=session.generation)
        try:
            try:
                _, renewed = await self._renew_web_session(
                    expected_epoch=renewal_epoch,
                    rejection_code=rejection_code,
                    target_path=target_path,
                )
            except httpx.HTTPStatusError as error:
                if error.response.status_code != 401:
                    raise
                renewed = False
            debug("web_session.renewal", confirmed=renewed, generation=session.generation)
            if renewed:
                try:
                    return await operation(self.web_client())
                except WebSessionExpired as error:
                    if error.code == -2013:
                        raise
            # 独立核验网页登录，资源端拒绝不直接等同整个账号会话失效。
            response = await self.web_client().get(
                "/api/skills/apikeyGet", params={"only_show": "1"}
            )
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
            client = self._get_gateway_client()
            response = await client.post(
                GATEWAY,
                headers={"Authorization": f"Bearer {self.credentials.api_key}"},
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
        books = [
            Book(
                account,
                str(book["bookId"]),
                str(book["title"]),
                str(book.get("author", "")),
                pinned=book.get("isTop") == 1,
                read_updated_at=reading_timestamp(book.get("readUpdateTime")),
            )
            for book in data.get("books", [])
        ]
        for entry in data.get("albums", []):
            album = entry["albumInfo"]
            books.append(
                Book(
                    account,
                    str(album["albumId"]),
                    str(album["name"]),
                    str(album.get("authorName", "")),
                    kind="audio",
                    pinned=entry.get("albumInfoExtra", {}).get("isTop") == 1,
                    read_updated_at=reading_timestamp(
                        entry.get("albumInfoExtra", {}).get("lectureReadUpdateTime")
                    ),
                )
            )
        if data.get("mp"):
            books.append(Book(account, "mp", "文章收藏", kind="articles"))
        if self.read_cache is not None:
            self.read_cache.save(("shelf",), {"books": [asdict(book) for book in books]})
        return books

    async def get_chapters(self, book: Book) -> list[Chapter]:
        """读取 book 的层级目录，同会话内复用已获取目录，不混用账号或请求非电子书目录。"""
        if book.account_id != self.account_id:
            raise ProviderError("账号已变化，请重新打开书架。")
        if book.kind != "book":
            raise ProviderError("首版暂不支持有声书或文章收藏阅读。")
        cached_session = self._chapters_cache.get(book.book_id)
        if cached_session is not None:
            return list(cached_session)
        try:
            data = await self._request("/book/chapterinfo", bookId=book.book_id)
        except ProviderUnavailable:
            cached = self.read_cache.load(("chapters", book.book_id)) if self.read_cache else None
            if cached is None:
                raise
            self.using_cache = True
            warning("cache.fallback", resource="chapters", book_id=book.book_id)
            return _filter_visible_chapters([Chapter(**chapter) for chapter in cached["chapters"]])
        chapters = _filter_visible_chapters(
            [
                Chapter(
                    str(chapter["chapterUid"]), str(chapter["title"]), int(chapter.get("level", 1))
                )
                for chapter in data.get("chapters", [])
            ]
        )
        self._chapters_cache[book.book_id] = list(chapters)
        if self.read_cache is not None:
            self.read_cache.save(
                ("chapters", book.book_id), {"chapters": [asdict(chapter) for chapter in chapters]}
            )
        return chapters

    async def get_chapter(
        self, book: Book, chapter: Chapter, *, prefer_cache: bool = False
    ) -> ChapterDocument:
        """读取当前账号 book 中的 chapter，保留原文；prefer_cache 允许优先命中本地缓存。"""
        if book.account_id != self.account_id:
            raise ProviderError("账号已变化，请重新打开书架。")
        if not self.credentials.skey:
            raise ContentError("缺少网页会话，请先扫码登录。")
        key = ("chapter", book.book_id, chapter.uid)
        if prefer_cache and self.read_cache is not None:
            cached = self.read_cache.load(key)
            if cached is not None:
                debug(
                    "cache.hit", resource="chapter", book_id=book.book_id, chapter_uid=chapter.uid
                )
                return ChapterDocument(
                    book,
                    chapter,
                    cached["source"],
                    cached["format"],
                    from_cache=self.using_cache,
                    verified_online=False,
                )
        if not prefer_cache:
            self._chapter_page_cache.pop((book.book_id, chapter.uid), None)
        try:
            source, format_name, page = await self._read_web(
                lambda client: fetch_chapter_with_page_state(client, book.book_id, chapter.uid),
                "/web/reader/",
            )
        except ChapterUnavailable:
            cached = self.read_cache.load(key) if self.read_cache else None
            if cached is None:
                raise
            self.using_cache = True
            warning(
                "cache.fallback", resource="chapter", book_id=book.book_id, chapter_uid=chapter.uid
            )
            return ChapterDocument(
                book,
                chapter,
                cached["source"],
                cached["format"],
                from_cache=True,
                verified_online=False,
            )
        self._store_chapter_page(book.book_id, chapter.uid, page)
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
        updated_at = (
            float(stamp)
            if isinstance(stamp, (int, float)) and not isinstance(stamp, bool)
            else None
        )
        if updated_at is not None and (not isfinite(updated_at) or updated_at <= 0):
            updated_at = None
        percentage = position.get("progress")
        percentage = percentage if type(percentage) is int and 0 <= percentage <= 100 else None
        return CloudProgress(
            self.account_id,
            book.book_id,
            str(position["chapterUid"]),
            offset,
            updated_at,
            percentage,
        )

    async def get_images(self, document: ChapterDocument) -> ImageResources:
        """获取 document 的图片，按当前账号及内容版本复用缓存。"""
        if document.book.account_id != self.account_id:
            raise ProviderError("账号已变化，请重新打开书架。")
        try:
            return await self._read_web(
                lambda client: load_images(
                    client,
                    document,
                    self.cache_root,
                    self.transport,
                    tar_cache=self._tar_cache,
                    downloader=self._get_download_client(),
                ),
                "/web/book/chapterInfos",
            )
        except ChapterUnavailable as error:
            failure(
                "render.images.unavailable",
                error,
                book_id=document.book.book_id,
                chapter_uid=document.chapter.uid,
            )
            references = list(
                dict.fromkeys(
                    block.src
                    for block in parse_content(document)
                    if isinstance(block, ImageReference)
                )
            )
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
                debug(
                    "cache.hit",
                    resource="stylesheet",
                    book_id=document.book.book_id,
                    chapter_uid=document.chapter.uid,
                )
                return str(cached["stylesheet"])
        try:
            stylesheet = await self._read_web(
                lambda client: fetch_stylesheet(
                    client,
                    document.book.book_id,
                    document.chapter.uid,
                    page_state=self._pop_chapter_page(document.book.book_id, document.chapter.uid),
                ),
                "/web/book/chapter/e_2",
            )
        except ChapterUnavailable:
            cached = self.read_cache.load(key) if self.read_cache else None
            if cached is None:
                raise
            self.using_cache = True
            warning(
                "cache.fallback",
                resource="stylesheet",
                book_id=document.book.book_id,
                chapter_uid=document.chapter.uid,
            )
            return str(cached["stylesheet"])
        if self.read_cache is not None:
            self.read_cache.save(key, {"stylesheet": stylesheet})
        return stylesheet

    async def prefetch_chapter(self, book: Book, chapter: Chapter) -> bool:
        """静默预缓存 book 中 chapter 的正文、原书样式与插图，失败仅记录脱敏日志且不污染离线状态。"""
        if (
            self.read_cache is None
            or book.account_id != self.account_id
            or not self.credentials.skey
        ):
            return False
        key = ("chapter", book.book_id, chapter.uid)
        try:
            cached = self.read_cache.load(key)
            if cached is not None:
                document = ChapterDocument(book, chapter, cached["source"], cached["format"])
                from_cache = True
            else:
                source, format_name, page = await self._read_web(
                    lambda client: fetch_chapter_with_page_state(client, book.book_id, chapter.uid),
                    "/web/reader/",
                )
                self._store_chapter_page(book.book_id, chapter.uid, page)
                self.read_cache.save(key, {"source": source, "format": format_name})
                document = ChapterDocument(book, chapter, source, format_name)
                from_cache = False
            if document.format != "txt":
                style_key = ("stylesheet", book.book_id, chapter.uid, document.revision)
                if self.read_cache.load(style_key) is None:
                    try:
                        stylesheet = await self._read_web(
                            lambda client: fetch_stylesheet(
                                client,
                                book.book_id,
                                chapter.uid,
                                page_state=self._pop_chapter_page(book.book_id, chapter.uid),
                            ),
                            "/web/book/chapter/e_2",
                        )
                        self.read_cache.save(style_key, {"stylesheet": stylesheet})
                    except (WebSessionExpired, ProviderError, ContentError, OSError) as error:
                        warning(
                            "chapter.prefetch.stylesheet_failed",
                            book_id=book.book_id,
                            chapter_uid=chapter.uid,
                            exception=type(error).__name__,
                        )
            images = await self.get_images(document)
            info(
                "chapter.prefetch.completed",
                book_id=book.book_id,
                chapter_uid=chapter.uid,
                from_cache=from_cache,
                images_cached=len(images.paths),
            )
            return True
        except (WebSessionExpired, ProviderError, ContentError, OSError) as error:
            warning(
                "chapter.prefetch.failed",
                book_id=book.book_id,
                chapter_uid=chapter.uid,
                exception=type(error).__name__,
            )
            return False

    def load_cached_chapter(self, book: Book, chapter_uid: str) -> ChapterDocument | None:
        """只读加载本人同账号 book 下 chapter_uid 已落盘的原始正文缓存；离线模式下仍标记 from_cache=True。"""
        if self.read_cache is None or book.account_id != self.account_id:
            return None
        cached = self.read_cache.load(("chapter", book.book_id, chapter_uid))
        if cached is None:
            return None
        return ChapterDocument(
            book,
            Chapter(chapter_uid, ""),
            str(cached["source"]),
            str(cached["format"]),
            from_cache=self.using_cache,
            verified_online=False,
        )

    def load_cached_chapter_bundle(
        self, book: Book, chapter: Chapter
    ) -> tuple[ChapterDocument, str, dict[str, Path]] | None:
        """只读读取 book 中 chapter 已落盘的原始缓存三元组（正文、原书样式、已缓存插图映射），缺失正文或非 TXT 样式时返回 None。"""
        if self.read_cache is None or book.account_id != self.account_id:
            return None
        cached_chapter = self.read_cache.load(("chapter", book.book_id, chapter.uid))
        if cached_chapter is None:
            return None
        document = ChapterDocument(
            book, chapter, str(cached_chapter["source"]), str(cached_chapter["format"])
        )
        stylesheet = ""
        if document.format != "txt":
            cached_style = self.read_cache.load(
                ("stylesheet", book.book_id, chapter.uid, document.revision)
            )
            if cached_style is None:
                return None
            stylesheet = str(cached_style["stylesheet"])
        references = list(
            dict.fromkeys(
                block.src for block in parse_content(document) if isinstance(block, ImageReference)
            )
        )
        image_cache = ImageCache(self.cache_root, document)
        images = {
            reference: path
            for reference in references
            if (path := image_cache.get(reference)) is not None
        }
        return document, stylesheet, images
