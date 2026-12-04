"""读取当前网页会话有权访问的章节，不改变服务端权限判断。"""

import asyncio
import json
import re
from dataclasses import dataclass
from secrets import randbelow
from time import time
from typing import Any

import httpx

from weread_cli.core.diagnostics import warning
from weread_cli.weread.chapter_protocol import (
    ContentError,
    decode_content,
    encode_id,
    signature,
    verify_fragment,
)
from weread_cli.weread.constants import WEB_ORIGIN


class WebSessionExpired(ContentError):
    """认证被拒绝，由账号会话协调器判断续期或重新扫码。"""

    def __init__(
        self,
        message: str,
        *,
        code: int | None = None,
        target: str = "",
        renewal_epoch: int | None = None,
    ) -> None:
        """code/target 仅供续期协调，不携带响应正文或凭据。"""
        super().__init__(message)
        self.code, self.target = code, target
        self.renewal_epoch = renewal_epoch


class ChapterUnavailable(ContentError):
    """网络无法访问正文或样式，可尝试本人已有的阅读缓存。"""


class StaleStyleState(ContentError):
    """样式请求的旧页面状态遭遇兼容性拒绝。"""


def check_response(response: httpx.Response) -> None:
    """区分 response 的登录失效和访问拒绝，其他 HTTP 错误由上层显示。"""
    if response.status_code == 401:
        raise WebSessionExpired(
            "网页会话已失效，请重新扫码登录。",
            code=401,
            target=response.request.url.path,
            renewal_epoch=response.request.extensions.get("weread_renewal_epoch"),
        )
    if response.status_code == 403:
        raise ContentError("该章节被拒绝访问，请在官方网页端确认阅读权限。")
    response.raise_for_status()


def check_service_error(
    data: dict[str, Any], *, target: str = "", response: httpx.Response | None = None
) -> None:
    """识别正文端点在 HTTP 成功响应 data 中返回的错误。"""
    code = data.get("errCode", data.get("errcode", 0))
    if code in (-2010, -2012, -2013):
        raise WebSessionExpired(
            "网页会话已失效，请重新扫码登录。",
            code=code,
            target=target,
            renewal_epoch=response.request.extensions.get("weread_renewal_epoch")
            if response
            else None,
        )
    if code:
        detail = f"（{code}）" if type(code) is int else ""
        raise ContentError(f"正文服务拒绝请求{detail}，请检查官方网页端的访问权限。")


def reader_state(html: str, book_id: str, chapter_uid: str) -> dict[str, Any]:
    """只解析 html 内嵌 JSON，并确认其确实属于 book_id/chapter_uid。"""
    marker = re.search(r"window\.__INITIAL_STATE__\s*=\s*", html)
    if marker is None:
        raise ContentError("未找到网页阅读状态，可能是访问受限或网页接口已变化。")
    try:
        state, _ = json.JSONDecoder().raw_decode(html[marker.end() :].lstrip())
        reader: dict[str, Any] = state["reader"]
        returned_book_id = str(reader["bookInfo"]["bookId"])
        returned_chapter_uid = str(reader["currentChapter"]["chapterUid"])
        if returned_book_id != book_id or returned_chapter_uid != chapter_uid:
            warning(
                "chapter.state_mismatch",
                book_id=book_id,
                book_matched=returned_book_id == book_id,
                requested_chapter_uid=chapter_uid,
                returned_chapter_uid=returned_chapter_uid,
            )
            raise ContentError("网页返回了其他书籍或章节，未显示错误位置的内容。")
        if not isinstance(reader["psvts"], str) or not reader["psvts"]:
            raise ContentError("当前章节的网页状态不可用，请确认网页端可正常阅读。")
        return reader
    except (KeyError, TypeError, ValueError) as error:
        if isinstance(error, ContentError):
            raise
        raise ContentError("网页阅读状态格式已变化，无法读取当前章节。") from None


@dataclass(frozen=True)
class ChapterPageState:
    """正文与样式共享同一次页面初始化的服务端状态和页面时钟。"""

    psvts: str
    pclts: str
    renewal_epoch: int | None = None

    @classmethod
    def from_token(cls, psvts: str, *, renewal_epoch: int | None = None) -> "ChapterPageState":
        """用 psvts 和阅读页请求代次建立页面状态，初始化时钟只取一次。"""
        return cls(psvts, encode_id(str(int(time()))), renewal_epoch)


async def chapter_part(
    client: httpx.AsyncClient,
    endpoint: str,
    book_id: str,
    chapter_uid: str,
    page: ChapterPageState,
    referer: str,
) -> str | dict[str, Any]:
    """用当前章节的 page 状态请求 endpoint；referer 对应当前章节页面。"""
    timestamp = int(time())
    fields: dict[str, str | int | bool] = {
        "b": encode_id(book_id),
        "c": encode_id(chapter_uid),
        "ps": page.psvts,
        "ct": timestamp,
        "pc": page.pclts,
        "r": randbelow(10000) ** 2,
        "sc": 0 if endpoint in ("e_3", "t_1") else 1,
        "prevChapter": False,
        "st": 1 if endpoint == "e_2" else 0,
    }
    fields["s"] = signature(fields, safe="-_.~!*'()")
    response = await client.post(
        f"/web/book/chapter/{endpoint}", json=fields, headers={"Referer": referer}
    )
    check_response(response)
    text = response.text
    if text.lstrip().startswith("{"):
        data: dict[str, Any] = response.json()
        if endpoint == "e_2" and data.get("errCode", data.get("errcode")) == -1:
            raise StaleStyleState("原书样式的页面状态不可用。")
        check_service_error(data, target=f"/web/book/chapter/{endpoint}", response=response)
        return data
    return verify_fragment(text)


async def fetch_chapter_with_page_state(
    client: httpx.AsyncClient, book_id: str, chapter_uid: str
) -> tuple[str, str, ChapterPageState]:
    """获取 book_id/chapter_uid 的正文、格式与短期页面状态；client 仅使用本人授权会话。"""
    path = f"/web/reader/{encode_id(book_id)}k{encode_id(chapter_uid)}"
    referer = WEB_ORIGIN + path
    try:
        response = await client.get(path)
        check_response(response)
        state = reader_state(response.text, book_id, chapter_uid)
        page = ChapterPageState.from_token(
            state["psvts"], renewal_epoch=response.request.extensions.get("weread_renewal_epoch")
        )
        first = await chapter_part(client, "e_0", book_id, chapter_uid, page, referer)
        format_name = "epub"
        parts: list[str] = []
        if isinstance(first, dict):
            if not any(key in first for key in ("bookId", "chapterUid", "title")):
                raise ContentError("正文服务返回了未支持的响应格式。")
            format_name = "txt"
            endpoints: tuple[str, str] = ("t_0", "t_1")
        else:
            parts.append(first)
            endpoints = ("e_1", "e_3")
        fetched = await asyncio.gather(
            *(
                chapter_part(client, endpoint, book_id, chapter_uid, page, referer)
                for endpoint in endpoints
            )
        )
        for endpoint, part in zip(endpoints, fetched, strict=True):
            if part == {} and endpoint == "t_1":
                continue
            if not isinstance(part, str):
                raise ContentError("正文分片缺失，未输出不完整章节。")
            parts.append(part)
        if format_name == "epub" and max(map(len, parts)) - min(map(len, parts)) > 2:
            raise ContentError("正文分片长度不一致，可能来自不同版本，请重新加载。")
        source = decode_content("".join(parts))
        if format_name == "epub" and any(
            ord(character) < 32 and character not in "\t\n\r" for character in source
        ):
            raise ContentError("正文包含非法 XML 字符，可能存在分片版本不一致。")
        return source, format_name, page
    except httpx.RequestError:
        raise ChapterUnavailable("正文网络不可用，请检查网络后重新加载。") from None
    except httpx.HTTPError:
        raise ContentError("正文请求失败，请检查网络后重新加载。") from None
    except (json.JSONDecodeError, UnicodeError):
        raise ContentError("正文响应编码或结构异常，请重新加载。") from None


async def fetch_chapter(
    client: httpx.AsyncClient, book_id: str, chapter_uid: str
) -> tuple[str, str]:
    """获取 book_id/chapter_uid 的正文与格式；client 仅使用本人授权会话。"""
    source, format_name, _ = await fetch_chapter_with_page_state(client, book_id, chapter_uid)
    return source, format_name


async def _fetch_style_part(
    client: httpx.AsyncClient, book_id: str, chapter_uid: str, page: ChapterPageState, referer: str
) -> str:
    """用页面状态 page 请求并解码 book_id/chapter_uid 的 e_2 原书样式分片，referer 为章节页地址。"""
    part = await chapter_part(client, "e_2", book_id, chapter_uid, page, referer)
    if part == {}:
        return ""
    if not isinstance(part, str):
        raise ContentError("当前章节未返回可用的原书样式。")
    return decode_content(part)


async def fetch_stylesheet(
    client: httpx.AsyncClient,
    book_id: str,
    chapter_uid: str,
    *,
    page_state: ChapterPageState | None = None,
) -> str:
    """读取 book_id/chapter_uid 的原书 CSS；传入短期 page_state 时直取 e_2，仅 -1 拒绝时回退重取阅读页一次。"""
    path = f"/web/reader/{encode_id(book_id)}k{encode_id(chapter_uid)}"
    referer = WEB_ORIGIN + path
    try:
        if page_state is not None:
            try:
                return await _fetch_style_part(client, book_id, chapter_uid, page_state, referer)
            except StaleStyleState:
                # 仅保留既有 -1 回执的单次兼容刷新。
                pass
        response = await client.get(path)
        check_response(response)
        state = reader_state(response.text, book_id, chapter_uid)
        page = ChapterPageState.from_token(
            state["psvts"], renewal_epoch=response.request.extensions.get("weread_renewal_epoch")
        )
        return await _fetch_style_part(client, book_id, chapter_uid, page, referer)
    except httpx.RequestError:
        raise ChapterUnavailable("原书样式网络不可用。") from None
    except (httpx.HTTPError, json.JSONDecodeError, UnicodeError):
        raise ContentError("原书样式暂时无法读取。") from None
