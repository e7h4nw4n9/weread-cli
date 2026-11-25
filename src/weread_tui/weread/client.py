"""共用网页 HTTP 会话工厂。"""

from urllib.parse import quote
import httpx
from weread_tui.account.credentials import Credentials
from weread_tui.weread.constants import SKILLS_PAGE, WEB_ORIGIN

def create_web_client(credentials: Credentials | None = None, transport: httpx.AsyncBaseTransport | None = None) -> httpx.AsyncClient:
    """创建网页客户端；credentials 为空时建立独立的匿名扫码会话。"""
    headers = {"Referer": SKILLS_PAGE, "User-Agent": "Mozilla/5.0"}
    cookies = httpx.Cookies()
    if credentials is not None:
        headers.update({"X-Vid": credentials.vid, "X-Skey": credentials.skey})
        for name, value in {
            "wr_vid": credentials.vid, "wr_skey": credentials.skey,
            "wr_rt": quote(credentials.refresh_token, safe=""), "wr_ql": "0",
        }.items():
            cookies.set(name, value, domain=".weread.qq.com")
    return httpx.AsyncClient(
        base_url=WEB_ORIGIN, headers=headers, cookies=cookies, timeout=15,
        follow_redirects=True, transport=transport,
    )

