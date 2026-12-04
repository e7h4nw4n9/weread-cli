"""当前账号的认证 Cookie 状态与单次续期协调。"""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from http.cookiejar import Cookie
from http.cookies import SimpleCookie
from time import time
from typing import Any

import httpx

from weread_cli.core.diagnostics import debug

AUTH_COOKIE_NAMES = frozenset({"wr_vid", "wr_skey", "wr_rt", "wr_ql"})


class ResponseAccountMismatch(httpx.RequestError):
    """网页响应返回了其他账号的认证标识；继承 RequestError 以保持只读链路异常兼容。"""


def cookie_record(cookie: Cookie) -> dict[str, Any]:
    """提取Cookie的实际作用域与有效期，令牌值仅用于Keychain和请求。"""
    return {
        "name": cookie.name,
        "value": cookie.value,
        "domain": cookie.domain,
        "path": cookie.path,
        "expires": cookie.expires,
        "secure": cookie.secure,
        "domain_specified": cookie.domain_specified,
    }


def cookie_identity(cookie: dict[str, Any]) -> tuple[str, str, str]:
    """按名称、规范域及路径标识Cookie，保留服务器实际作用域。"""
    return cookie["name"], cookie["domain"].lstrip("."), cookie["path"]


def _cookie_material_state(
    cookie: dict[str, Any], *, now: float
) -> tuple[str, str, str, bool, str, bool, bool]:
    """提取 cookie 在当前时间 now 下的实质认证特征（值、域/路径作用域、安全标志与删除状态），忽略活跃 Cookie 过期时间微调。"""
    expires = cookie.get("expires")
    deleted = expires is not None and float(expires) <= now
    return (
        str(cookie["name"]),
        str(cookie["value"]),
        str(cookie["domain"]),
        bool(cookie["domain_specified"]),
        str(cookie["path"]),
        bool(cookie["secure"]),
        deleted,
    )


@dataclass(frozen=True)
class SessionRenewal:
    """记录本网页会话的最近一次续期结果、已完成前核对的 API Key 和后核对状态。"""

    response: dict[str, Any] | Exception = field(repr=False)
    generation: int
    checked_key: str | None = field(default=None, repr=False)
    post_checked: bool = False
    post_error: Exception | None = field(default=None, repr=False)


@dataclass
class WebSessionState:
    """持有实际响应的 Cookie 元数据；保存回调仅属于当前登录账号。"""

    cookies: list[dict[str, Any]] = field(default_factory=list, repr=False)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    save: Callable[[], Awaitable[None]] | None = field(default=None, repr=False)
    generation: int = 0
    renewal_epoch: int = 0
    renewal: SessionRenewal | None = field(default=None, repr=False)
    account_id: str = ""
    active: bool = True

    async def prepare(self, request: httpx.Request) -> None:
        """发送前使用共享状态，避免存活客户端继续发送旧认证。"""
        request.extensions["weread_generation"] = self.generation
        request.extensions["weread_renewal_epoch"] = self.renewal_epoch
        if request.url.host != "weread.qq.com":
            request.headers.pop("X-Skey", None)
            request.headers.pop("X-Vid", None)
            return
        if not self.cookies:
            return
        jar = httpx.Cookies()
        # CookieJar 根据实际域、路径及安全标志挑选 Cookie。
        for item in self.cookies:
            jar.jar.set_cookie(
                Cookie(
                    0,
                    item["name"],
                    item["value"],
                    None,
                    False,
                    item["domain"],
                    item["domain_specified"],
                    item["domain"].startswith("."),
                    item["path"],
                    True,
                    item["secure"],
                    item["expires"],
                    item["expires"] is None,
                    None,
                    None,
                    {},
                )
            )
        names = {item["name"] for item in self.cookies}
        existing = request.headers.get("cookie", "")
        retained = [
            part for part in existing.split("; ") if part and part.split("=", 1)[0] not in names
        ]
        request.headers.pop("cookie", None)
        jar.set_cookie_header(request)
        current = request.headers.get("cookie", "")
        request.headers["cookie"] = "; ".join(retained + ([current] if current else []))
        selected = dict(part.split("=", 1) for part in current.split("; ") if "=" in part)
        if "wr_skey" in names:
            request.headers.pop("X-Skey", None)
            if "wr_skey" in selected:
                request.headers["X-Skey"] = selected["wr_skey"]

    async def capture(self, response: httpx.Response) -> None:
        """只合并微信读书认证响应 Cookie，不保存响应正文或完整请求。"""
        if (
            not self.active
            or response.request.url.host != "weread.qq.com"
            or response.request.extensions.get("weread_generation", self.generation)
            != self.generation
        ):
            return
        response_vids = {
            cookie.value
            for cookie in response.cookies.jar
            if cookie.name == "wr_vid" and cookie.value
        }
        if self.account_id and any(vid != self.account_id for vid in response_vids):
            raise ResponseAccountMismatch(
                "网页响应账号不匹配，已停止本次读取。", request=response.request
            )
        incoming = [cookie_record(cookie) for cookie in response.cookies.jar]
        # CookieJar 不返回删除指令；保留过期墓碑，阻止旧凭据在重启后复活。
        for header in response.headers.get_list("set-cookie"):
            parsed: SimpleCookie = SimpleCookie()
            parsed.load(header)
            for name, morsel in parsed.items():
                if name not in AUTH_COOKIE_NAMES:
                    continue
                try:
                    expires = (
                        parsedate_to_datetime(morsel["expires"]).timestamp()
                        if morsel["expires"]
                        else None
                    )
                except (ValueError, TypeError):
                    expires = None
                try:
                    age = int(morsel["max-age"]) if morsel["max-age"] else None
                except ValueError:
                    age = None
                # RFC6265：有效Max-Age优先于Expires，无效Max-Age忽略。
                deleted = age <= 0 if age is not None else expires is not None and expires <= time()
                if deleted:
                    request_path = response.request.url.raw_path.split(b"?", 1)[0].decode("ascii")
                    default_path = request_path.rpartition("/")[0] or "/"
                    path = morsel["path"] if morsel["path"].startswith("/") else default_path
                    incoming.append(
                        {
                            "name": name,
                            "value": "",
                            "domain": morsel["domain"] or response.request.url.host,
                            "path": path,
                            "expires": 0,
                            "secure": bool(morsel["secure"]),
                            "domain_specified": bool(morsel["domain"]),
                        }
                    )
        now = time()
        material_changed = False
        for item in incoming:
            if item["name"] not in AUTH_COOKIE_NAMES:
                continue
            identity = cookie_identity(item)
            previous = next(
                (existing for existing in self.cookies if cookie_identity(existing) == identity),
                None,
            )
            if previous != item:
                self.cookies[:] = [
                    existing for existing in self.cookies if cookie_identity(existing) != identity
                ]
                self.cookies.append(item)
                if previous is None or _cookie_material_state(
                    previous, now=now
                ) != _cookie_material_state(item, now=now):
                    material_changed = True
        if material_changed:
            self.generation += 1
            debug("web_session.cookie_updated", generation=self.generation)
            if self.save is not None:
                await self.save()
