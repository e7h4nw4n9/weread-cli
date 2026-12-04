"""从章节元数据允许的资源包或同源图片获取插图。"""

import asyncio
import io
import tarfile
import zipfile
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit

import httpx
from PIL import Image

from weread_cli.core.diagnostics import debug, failure, warning
from weread_cli.core.models import ChapterDocument
from weread_cli.reading.document import ImageReference, parse_content
from weread_cli.storage.image_cache import ImageCache
from weread_cli.weread.chapter_protocol import ContentError, encode_id
from weread_cli.weread.constants import WEB_ORIGIN
from weread_cli.weread.web_reader import WebSessionExpired, check_response, check_service_error

MAX_RESOURCE_BYTES = 64 * 1024 * 1024
MAX_IMAGE_PIXELS = 16_000_000
MAX_IMAGE_CONCURRENCY = 4
# 由微信读书图片直链实际 302 响应确认的腾讯云图片域。
WEREAD_IMAGE_HOSTS = frozenset({"wrco-40036.sh.gfp.tencent-cloud.com"})


@dataclass
class ImageResources:
    """paths 对应原始引用；missing 和 warning 明确表示图片尚未完整加载。"""

    paths: dict[str, Path] = field(default_factory=dict)
    missing: list[str] = field(default_factory=list)
    warning: str = ""


def resource_name(reference: str) -> str:
    """取 reference 的路径尾段，匹配微信资源包中的图片标识。"""
    return unquote(urlsplit(reference).path).rsplit("/", 1)[-1]


def _http_status(error: BaseException) -> int | None:
    """从 error 提取 HTTP 状态码，非状态码错误返回 None。"""
    return error.response.status_code if isinstance(error, httpx.HTTPStatusError) else None


def _classify_image_error(error: BaseException, *, archive: bool = False) -> str:
    """将图片或资源包异常 error 映射为固定脱敏原因码，archive 区分归档与单图阶段。"""
    if archive and isinstance(error, (tarfile.TarError, zipfile.BadZipFile)):
        return "archive"
    if isinstance(error, ContentError):
        # 归类为固定原因码写入日志，不把原始异常文案或 URL 写入日志文件。
        message = str(error)
        if "允许范围" in message:
            return "disallowed_host"
        if "重定向" in message:
            return "redirect_limit"
        return "content"
    if isinstance(error, httpx.HTTPStatusError):
        return "http"
    if isinstance(error, httpx.HTTPError):
        return "network"
    return "error" if archive else "decode"


def archive_images(data: bytes, names: set[str]) -> dict[str, bytes]:
    """在内存读取 data 中 names 对应的普通成员，不解压路径或链接。"""
    files: dict[str, bytes] = {}
    total = 0

    def add(name: str, payload: bytes) -> None:
        """累计 name 对应的 payload，拒绝同名冲突及过大的解压总量。"""
        nonlocal total
        total += len(payload)
        if total > MAX_RESOURCE_BYTES:
            raise ContentError("章节解压后的图片资源过大。")
        if name in files and files[name] != payload:
            raise ContentError("章节图片存在同名冲突，未选择不确定的图片。")
        files[name] = payload

    if zipfile.is_zipfile(io.BytesIO(data)):
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            for member in archive.infolist():
                name = resource_name(member.filename)
                if not member.is_dir() and name in names:
                    with archive.open(member) as stream:
                        add(name, stream.read(MAX_RESOURCE_BYTES + 1))
    else:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as tar_archive:
            for tar_member in tar_archive:
                name = resource_name(tar_member.name)
                if tar_member.isfile() and name in names:
                    tar_stream = tar_archive.extractfile(tar_member)
                    if tar_stream is not None:
                        with tar_stream:
                            add(name, tar_stream.read(MAX_RESOURCE_BYTES + 1))
    return files


def verify_image(data: bytes) -> None:
    """依据 data 的实际内容校验图片，限制单图内存需求。"""
    if len(data) > MAX_RESOURCE_BYTES:
        raise ContentError("图片资源过大，未加载该图。")
    with Image.open(io.BytesIO(data)) as image:
        if image.width * image.height > MAX_IMAGE_PIXELS:
            raise ContentError("图片像素尺寸过大，未加载该图。")
        image.load()


def _same_origin_cookie_header(cookies: httpx.Cookies | None, url: str) -> str:
    """仅按 RFC6265 域/路径规则从 cookies 为微信读书同源 url 提取请求 Cookie 头。"""
    if cookies is None:
        return ""
    probe = httpx.Request("GET", url)
    cookies.set_cookie_header(probe)
    return str(probe.headers.get("cookie", ""))


async def download_image_resource(
    client: httpx.AsyncClient,
    url: str,
    allowed_hosts: set[str],
    referer: str,
    *,
    same_origin_cookies: httpx.Cookies | None = None,
) -> bytes:
    """读取 url，逐跳确认重定向仍在 allowed_hosts 或微信读书 HTTPS 域内；外链域绝不附带 Cookie。"""
    for _ in range(6):
        parsed = urlsplit(url)
        host = parsed.hostname or ""
        is_weread_host = host == "weread.qq.com" or host.endswith(".weread.qq.com")
        if parsed.scheme != "https" or not (
            host in allowed_hosts or host in WEREAD_IMAGE_HOSTS or is_weread_host
        ):
            raise ContentError(
                f"图片地址不在当前章节允许范围（{parsed.scheme or '相对引用'}://{host}）。"
            )
        headers = {"Referer": referer}
        if is_weread_host:
            cookie_header = _same_origin_cookie_header(same_origin_cookies, url)
            if cookie_header:
                headers["Cookie"] = cookie_header
        async with client.stream("GET", url, headers=headers) as response:
            if response.is_redirect and "Location" in response.headers:
                url = urljoin(url, response.headers["Location"])
                continue
            response.raise_for_status()
            data = bytearray()
            async for chunk in response.aiter_bytes():
                data.extend(chunk)
                if len(data) > MAX_RESOURCE_BYTES:
                    raise ContentError("章节资源包过大，未继续下载。")
            return bytes(data)
    raise ContentError("图片重定向次数过多，未继续下载。")


async def load_images(
    client: httpx.AsyncClient,
    document: ChapterDocument,
    cache_root: Path,
    transport: httpx.AsyncBaseTransport | None = None,
    *,
    tar_cache: dict[str, dict[str, str]] | None = None,
    downloader: httpx.AsyncClient | None = None,
) -> ImageResources:
    """用 client 查询 document 的资源位置，cache_root 保存已验证图片；tar_cache 按书复用索引，downloader 复用无凭据池。"""
    references = list(
        dict.fromkeys(
            block.src for block in parse_content(document) if isinstance(block, ImageReference)
        )
    )
    result = ImageResources()
    cache = ImageCache(cache_root, document)
    for reference in references:
        path = cache.get(reference)
        if path is not None:
            result.paths[reference] = path
    missing = [reference for reference in references if reference not in result.paths]
    debug(
        "render.images.cache",
        book_id=document.book.book_id,
        chapter_uid=document.chapter.uid,
        total=len(references),
        cached=len(result.paths),
        pending=len(missing),
    )
    if not missing:
        return result
    referer = f"{WEB_ORIGIN}/web/reader/{encode_id(document.book.book_id)}k{encode_id(document.chapter.uid)}"
    try:
        book_tars = tar_cache.get(document.book.book_id) if tar_cache is not None else None
        if book_tars is None:
            response = await client.post(
                "/web/book/chapterInfos", json={"bookIds": [document.book.book_id], "synckeys": [0]}
            )
            check_response(response)
            records = response.json()
            if isinstance(records, dict):
                check_service_error(records, target=response.request.url.path, response=response)
                records = records.get("data", [records])
            if isinstance(records, dict):
                records = [records]
            book_tars = {}
            for record in records:
                if str(record["bookId"]) == document.book.book_id:
                    chapters = record.get(
                        "updated", record.get("chapterInfos", record.get("chapters", []))
                    )
                    for chapter in chapters:
                        book_tars[str(chapter["chapterUid"])] = str(chapter.get("tar") or "")
            if tar_cache is not None and book_tars:
                tar_cache[document.book.book_id] = book_tars
        tar_url = book_tars.get(document.chapter.uid, "")
        allowed_hosts = {urlsplit(tar_url).hostname} if tar_url else set()
        hosts = {host for host in allowed_hosts if host}
        same_origin_cookies = client.cookies
        async with AsyncExitStack() as stack:
            active_downloader = downloader
            if active_downloader is None:
                active_downloader = await stack.enter_async_context(
                    httpx.AsyncClient(
                        transport=transport,
                        timeout=20,
                        headers={"User-Agent": client.headers["User-Agent"]},
                    )
                )
            packed: dict[str, bytes] = {}
            if tar_url:
                try:
                    data = await download_image_resource(
                        active_downloader,
                        tar_url,
                        hosts,
                        referer,
                        same_origin_cookies=same_origin_cookies,
                    )
                    packed = await asyncio.to_thread(
                        archive_images, data, {resource_name(ref) for ref in missing}
                    )
                except (
                    httpx.HTTPError,
                    OSError,
                    ValueError,
                    tarfile.TarError,
                    zipfile.BadZipFile,
                ) as error:
                    warning(
                        "render.images.tar",
                        book_id=document.book.book_id,
                        chapter_uid=document.chapter.uid,
                        reason=_classify_image_error(error, archive=True),
                        exception=type(error).__name__,
                        status_code=_http_status(error),
                        host=urlsplit(tar_url).hostname or "",
                    )
                    result.warning = "资源包不可用，已尝试正文中的允许范围图片地址。"
            semaphore = asyncio.Semaphore(MAX_IMAGE_CONCURRENCY)

            async def fetch_one(reference: str) -> tuple[str, Path | None, str]:
                """在并发上限内拉取、校验并保存单张图片 reference，单图失败独立隔离。"""
                async with semaphore:
                    try:
                        image_data = packed.get(resource_name(reference))
                        if image_data is None:
                            image_data = await download_image_resource(
                                active_downloader,
                                reference,
                                hosts,
                                WEB_ORIGIN + "/",
                                same_origin_cookies=same_origin_cookies,
                            )
                        await asyncio.to_thread(verify_image, image_data)
                        saved_path = await asyncio.to_thread(cache.save, reference, image_data)
                        return reference, saved_path, ""
                    except (
                        httpx.HTTPError,
                        OSError,
                        ValueError,
                        Image.DecompressionBombError,
                    ) as error:
                        if isinstance(error, ContentError):
                            item_warning = str(error)
                        elif isinstance(error, httpx.HTTPStatusError):
                            item_warning = f"图片下载被拒绝（HTTP {error.response.status_code}）。"
                        else:
                            item_warning = f"图片获取或解码失败（{type(error).__name__}）。"
                        # 仅保留协议、域名与扩展名，绝不记录完整图片路径、文件名或查询参数。
                        parsed = urlsplit(reference)
                        warning(
                            "render.images.item",
                            book_id=document.book.book_id,
                            chapter_uid=document.chapter.uid,
                            reason=_classify_image_error(error),
                            exception=type(error).__name__,
                            status_code=_http_status(error),
                            scheme=parsed.scheme or "relative",
                            host=parsed.hostname or "",
                            suffix=Path(unquote(parsed.path)).suffix.lower(),
                        )
                        return reference, None, item_warning

            outcomes = await asyncio.gather(*(fetch_one(reference) for reference in missing))
            for reference, saved_path, item_warning in outcomes:
                if saved_path is not None:
                    result.paths[reference] = saved_path
                elif item_warning:
                    result.warning = item_warning
    except WebSessionExpired:
        raise
    except (
        httpx.HTTPError,
        OSError,
        ValueError,
        KeyError,
        TypeError,
        tarfile.TarError,
        zipfile.BadZipFile,
    ) as error:
        failure(
            "render.images.fetch",
            error,
            book_id=document.book.book_id,
            chapter_uid=document.chapter.uid,
        )
        result.warning = "章节资源暂时不可用，未将图片缺失视为完整加载成功。"
    result.missing = [reference for reference in references if reference not in result.paths]
    return result
