"""共用网页 HTTP 会话工厂。"""

from http.cookiejar import Cookie
from urllib.parse import quote

import httpx

from weread_tui.account.browser_identity import FALLBACK_USER_AGENT
from weread_tui.account.credentials import Credentials
from weread_tui.weread.constants import SKILLS_PAGE, USER_AGENT, WEB_ORIGIN


def build_session_cookies(credentials: Credentials) -> tuple[httpx.Cookies, str]:
    """根据 credentials 及共享会话 Cookie 元数据构造当前 CookieJar 与最新 X-Skey。"""
    cookies = httpx.Cookies()
    for name, value in {
        "wr_vid": credentials.vid,
        "wr_skey": credentials.skey,
        "wr_rt": quote(credentials.refresh_token, safe=""),
        "wr_ql": "0",
    }.items():
        cookies.set(name, value, domain=".weread.qq.com")
    for name in {str(item["name"]) for item in credentials.session.cookies}:
        cookies.delete(name)
    for item in credentials.session.cookies:
        cookies.jar.set_cookie(
            Cookie(
                0,
                str(item["name"]),
                str(item["value"]),
                None,
                False,
                str(item["domain"]),
                bool(item["domain_specified"]),
                str(item["domain"]).startswith("."),
                str(item["path"]),
                True,
                bool(item["secure"]),
                item["expires"],
                item["expires"] is None,
                None,
                None,
                {},
            )
        )
    current = next(
        (item["value"] for item in credentials.session.cookies if item["name"] == "wr_skey"),
        credentials.skey,
    )
    return cookies, str(current)


def create_web_client(
    credentials: Credentials | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    *,
    user_agent: str | None = None,
) -> httpx.AsyncClient:
    """credentials 提供保存的身份，transport 替换HTTP边界，user_agent 指定新扫码身份。"""
    identity = user_agent or (
        (credentials.user_agent or USER_AGENT) if credentials is not None else FALLBACK_USER_AGENT
    )
    headers = {"Referer": SKILLS_PAGE, "User-Agent": identity}
    cookies = httpx.Cookies()
    if credentials is not None:
        cookies, current_skey = build_session_cookies(credentials)
        headers.update({"X-Vid": credentials.vid, "X-Skey": current_skey})
    client = httpx.AsyncClient(
        base_url=WEB_ORIGIN,
        headers=headers,
        cookies=cookies,
        timeout=15,
        follow_redirects=True,
        transport=transport,
        event_hooks={
            "response": [credentials.session.capture],
            "request": [credentials.session.prepare],
        }
        if credentials is not None
        else None,
    )

    return client
