"""账号恢复、凭据检查和登录后的保存。"""

import asyncio

import httpx

from weread_tui.account.credentials import Credentials, CredentialStore
from weread_tui.core.diagnostics import info, warning
from weread_tui.weread.client import create_web_client
from weread_tui.weread.constants import GATEWAY, SKILL_VERSION


def _http_status(error: BaseException) -> int | None:
    """仅从 HTTPStatusError 提取状态码，避免在日志中暴露响应正文。"""
    return error.response.status_code if isinstance(error, httpx.HTTPStatusError) else None


def credential_status(response: httpx.Response) -> str:
    """将验证 response 转为状态，网络或业务异常不冒充凭据失效。"""
    if response.status_code in (401, 403):
        return "已失效"
    response.raise_for_status()
    data = response.json()
    code = data.get("errcode", data.get("errCode", 0))
    if code in (-2010, -2012):
        return "已失效"
    return "待验证" if code else "可用"


class AccountService:
    """分别维护网页会话与官方密钥，不将二者视为同一登录状态。"""

    def __init__(
        self, store: CredentialStore, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        """store 保存凭据，transport 可替换 HTTP 系统边界用于测试。"""
        self.store = store
        self.transport = transport
        self.credentials = Credentials()
        self.web_status = "未提供"
        self.key_status = "未提供"

    def web_client(
        self, credentials: Credentials | None = None, *, user_agent: str | None = None
    ) -> httpx.AsyncClient:
        """credentials 为空时匿名扫码；user_agent 指定本次扫码的浏览器身份。"""
        return create_web_client(credentials, self.transport, user_agent=user_agent)

    async def restore(self) -> None:
        """读取已保存的凭据并分别验证当前有效性。"""
        self.credentials = await asyncio.to_thread(self.store.load)
        self.bind_session()
        self.web_status, self.key_status = await self.validate(self.credentials)
        info("account.restore", web_status=self.web_status, key_status=self.key_status)

    def bind_session(self) -> None:
        """会话 Cookie 更新后仅持久化仍属于当前账号的状态。"""
        credentials = self.credentials

        async def save() -> None:
            """旧账号响应不得覆盖新的登录凭据。"""
            if self.credentials is credentials and credentials.session.active:
                await asyncio.to_thread(self.store.save, credentials)

        credentials.session.save = save

    async def validate(self, credentials: Credentials) -> tuple[str, str]:
        """分别验证 credentials，返回两项状态而不提前修改当前账号。"""
        web_status = "未提供"
        if credentials.vid and credentials.skey:
            web_status = "待验证"
            try:
                async with self.web_client(credentials) as client:
                    response = await client.get(
                        "/api/userInfo", params={"userVid": credentials.vid}
                    )
                    web_status = credential_status(response)
            except (httpx.HTTPError, ValueError) as error:
                warning(
                    "account.validate",
                    target="web",
                    exception=type(error).__name__,
                    status_code=_http_status(error),
                )
        key_status = "未提供"
        if credentials.api_key:
            key_status = "待验证"
            try:
                async with httpx.AsyncClient(transport=self.transport, timeout=15) as client:
                    response = await client.post(
                        GATEWAY,
                        headers={"Authorization": f"Bearer {credentials.api_key}"},
                        json={"api_name": "/_list", "skill_version": SKILL_VERSION},
                    )
                    key_status = credential_status(response)
            except (httpx.HTTPError, ValueError) as error:
                warning(
                    "account.validate",
                    target="api_key",
                    exception=type(error).__name__,
                    status_code=_http_status(error),
                )
        return web_status, key_status

    async def accept_login(self, credentials: Credentials) -> None:
        """保存扫码 credentials，并尝试读取该账号的官方密钥。"""
        if credentials.vid == self.credentials.vid and not credentials.api_key:
            credentials.api_key = self.credentials.api_key
        try:
            async with self.web_client(credentials) as client:
                response = await client.get("/api/skills/apikeyGet", params={"only_show": "1"})
                response.raise_for_status()
                credentials.api_key = str(response.json().get("apikey") or credentials.api_key)
        except (httpx.HTTPError, ValueError) as error:
            warning(
                "account.apikey_fetch",
                exception=type(error).__name__,
                status_code=_http_status(error),
            )
        web_status, key_status = await self.validate(credentials)
        self.credentials.session.active = False
        self.credentials.session.save = None
        await asyncio.to_thread(self.store.save, credentials)
        self.credentials = credentials
        self.bind_session()
        self.web_status, self.key_status = web_status, key_status
        info("account.login", web_status=self.web_status, key_status=self.key_status)

    async def set_api_key(self, api_key: str) -> None:
        """保存用户补充的 api_key，不替换已有网页会话。"""
        self.credentials.api_key = api_key.strip()
        await asyncio.to_thread(self.store.save, self.credentials)
        self.web_status, self.key_status = await self.validate(self.credentials)
        info("account.api_key", web_status=self.web_status, key_status=self.key_status)
