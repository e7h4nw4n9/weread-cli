"""共享网页认证状态的 HTTP 边界回归，不访问真实账号。"""

from dataclasses import replace

import httpx
import pytest

from weread_cli.account.credentials import Credentials, CredentialStore
from weread_cli.weread.client import create_web_client


@pytest.mark.asyncio
async def test_rotation_updates_existing_and_new_clients() -> None:
    """响应轮换后现有和新客户端均发送新认证，且只编码一次刷新令牌。"""
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """记录 request 并在首个响应轮换认证。"""
        requests.append(request)
        headers = (
            {"set-cookie": "wr_skey=rotated; Domain=.weread.qq.com; Path=/; Secure"}
            if len(requests) == 1
            else {}
        )
        return httpx.Response(200, headers=headers)

    credentials = Credentials(vid="reader", skey="initial", refresh_token="a/b")
    transport = httpx.MockTransport(respond)
    async with create_web_client(credentials, transport) as client:
        await client.get("/first")
        copied = replace(credentials)
        assert copied.session is credentials.session
        assert copied.session.cookies[0]["value"] == "rotated"
        await client.get("/second")
    async with create_web_client(copied, transport) as client:
        await client.get("/third")
    assert "wr_rt=a%2Fb" in requests[0].headers["cookie"]
    for request in requests[1:]:
        assert request.headers["X-Skey"] == "rotated"
        assert request.headers["cookie"].count("wr_skey=") == 1
        assert "wr_skey=rotated" in request.headers["cookie"]


@pytest.mark.asyncio
async def test_capture_rejects_old_generation_and_other_account() -> None:
    """过时代次、其他账号和已退出的响应均不得持久化认证。"""
    credentials = Credentials(vid="reader", skey="initial")
    state = credentials.session
    saved: list[int] = []

    async def save() -> None:
        """记录当前保存代次。"""
        saved.append(state.generation)

    state.save = save
    old = httpx.Request("GET", "https://weread.qq.com/", extensions={"weread_generation": 0})
    await state.capture(
        httpx.Response(200, request=old, headers={"set-cookie": "wr_skey=new; Path=/"})
    )
    await state.capture(
        httpx.Response(200, request=old, headers={"set-cookie": "wr_skey=old; Path=/"})
    )
    current = httpx.Request("GET", "https://weread.qq.com/")
    with pytest.raises(httpx.RequestError):
        await state.capture(
            httpx.Response(
                200,
                request=current,
                headers=[
                    ("set-cookie", "wr_vid=other; Path=/"),
                    ("set-cookie", "wr_skey=other; Path=/"),
                ],
            )
        )
    state.active = False
    await state.capture(
        httpx.Response(200, request=current, headers={"set-cookie": "wr_skey=late; Path=/"})
    )
    assert saved == [1]
    assert state.cookies[0]["value"] == "new"


@pytest.mark.asyncio
async def test_cookie_scope_and_expiry_are_preserved() -> None:
    """实际域、路径、过期时间及安全标志控制后续 Cookie 发送。"""
    credentials = Credentials(vid="reader", skey="initial")
    state = credentials.session
    request = httpx.Request("GET", "https://weread.qq.com/private/start")
    await state.capture(
        httpx.Response(
            200,
            request=request,
            headers={
                "set-cookie": "wr_skey=scoped; Path=/private; Secure; Expires=Wed, 01 Jan 2031 00:00:00 GMT"
            },
        )
    )
    assert state.cookies[0]["path"] == "/private"
    assert state.cookies[0]["secure"] is True
    assert state.cookies[0]["expires"] is not None
    for url, expected in [
        ("https://weread.qq.com/private/read", True),
        ("https://weread.qq.com/public", False),
        ("http://weread.qq.com/private/read", False),
    ]:
        outgoing = httpx.Request("GET", url, headers={"cookie": "wr_skey=initial"})
        await state.prepare(outgoing)
        assert ("wr_skey=scoped" in outgoing.headers["cookie"]) is expected


def test_clear_revokes_old_session() -> None:
    """删除凭据同时撤销旧会话，迟到响应不能恢复存储。"""
    store = CredentialStore()
    credentials = Credentials(vid="reader", skey="initial")
    store.save(credentials)
    store.clear()
    assert credentials.session.active is False
    assert credentials.session.save is None
    assert store.load().vid == ""


def test_keychain_roundtrip_preserves_cookie_metadata() -> None:
    """系统边界序列化 Cookie 元数据，不尝试序列化异步锁。"""
    from keyring.backend import KeyringBackend

    class MemoryKeyring(KeyringBackend):
        """只保存测试 JSON 的系统边界替身。"""

        priority = 1
        payload: str | None = None

        def __init__(self) -> None:
            """初始化纯内存系统凭据替身。"""
            self.payload = None

        def get_password(self, service: str, username: str) -> str | None:
            """读取 service、username 的测试数据。"""
            return self.payload

        def set_password(self, service: str, username: str, password: str) -> None:
            """保存 service、username 的 password。"""
            self.payload = password

        def delete_password(self, service: str, username: str) -> None:
            """删除 service、username 的测试数据。"""
            self.payload = None

    backend = MemoryKeyring()
    cookie = {
        "name": "wr_skey",
        "value": "rotated",
        "domain": ".weread.qq.com",
        "domain_specified": True,
        "path": "/",
        "secure": True,
        "expires": 1924992000,
    }
    credentials = Credentials(vid="reader", skey="initial", cookies=[cookie])
    CredentialStore(backend).save(credentials)
    restored = CredentialStore(backend).load()
    assert restored.session.cookies == [cookie]
    assert restored.session.account_id == "reader"


@pytest.mark.asyncio
@pytest.mark.parametrize("deletion", ["Max-Age=0", "Expires=Thu, 01 Jan 1970 00:00:00 GMT"])
async def test_deleted_cookie_stays_deleted_after_restart(deletion: str) -> None:
    """删除 Cookie 保留过期元数据，恢复旧凭据后也不会发送旧认证。"""
    import json

    credentials = Credentials(vid="reader", skey="old")
    saved: list[str] = []

    async def save() -> None:
        """记录可用于重启恢复的元数据。"""
        saved.append(json.dumps(credentials.session.cookies))

    credentials.session.save = save
    request = httpx.Request("GET", "https://weread.qq.com/")
    await credentials.session.capture(
        httpx.Response(
            200, request=request, headers={"set-cookie": f"wr_skey=; Path=/; Secure; {deletion}"}
        )
    )
    restored = Credentials(vid="reader", skey="old", cookies=json.loads(saved[-1]))
    seen: list[httpx.Request] = []

    def respond(outgoing: httpx.Request) -> httpx.Response:
        """捕获恢复后实际发送的 outgoing。"""
        seen.append(outgoing)
        return httpx.Response(200)

    async with create_web_client(restored, httpx.MockTransport(respond)) as client:
        await client.get("/")
    assert "wr_skey=" not in seen[0].headers.get("cookie", "")
    assert "X-Skey" not in seen[0].headers


@pytest.mark.asyncio
async def test_foreign_host_does_not_receive_identity_headers() -> None:
    """CDN 等其他域名不接收账号认证头。"""
    state = Credentials(vid="reader", skey="secret").session
    request = httpx.Request(
        "GET", "https://res.weread.qq.com/image", headers={"X-Skey": "secret", "X-Vid": "reader"}
    )
    await state.prepare(request)
    assert "X-Skey" not in request.headers
    assert "X-Vid" not in request.headers


async def test_multiple_auth_cookies_survive_one_response() -> None:
    """一次响应中的访问令牌、刷新令牌及登录标志必须同时保留。"""
    credentials = Credentials(vid="reader", skey="old")
    request = httpx.Request("GET", "https://weread.qq.com/")
    await credentials.session.capture(
        httpx.Response(
            200,
            request=request,
            headers=[
                ("set-cookie", "wr_skey=new; Path=/; Secure"),
                ("set-cookie", "wr_rt=new-refresh; Path=/; Secure"),
                ("set-cookie", "wr_ql=1; Path=/; Secure"),
            ],
        )
    )
    assert {item["name"] for item in credentials.session.cookies} == {"wr_skey", "wr_rt", "wr_ql"}


async def test_login_captures_real_cookies_instead_of_json_only() -> None:
    """扫码Cookie优先于JSON旧值，保留仅通过Cookie返回的刷新凭据。"""
    from weread_cli.account.auth import LoginAttempt

    def respond(request: httpx.Request) -> httpx.Response:
        """只提供合成扫码回执，不访问真实账号。"""
        if request.url.path.endswith("getLoginUid"):
            return httpx.Response(200, json={"uid": "attempt"})
        if request.url.path.endswith("getLoginInfo"):
            return httpx.Response(
                200,
                json={"webLoginVid": "reader", "accessToken": "json-old"},
                headers=[
                    ("set-cookie", "wr_skey=cookie-new; Path=/; Secure; Max-Age=600"),
                    ("set-cookie", "wr_rt=cookie-refresh; Path=/; Secure"),
                ],
            )
        return httpx.Response(200)

    async with httpx.AsyncClient(
        base_url="https://weread.qq.com", transport=httpx.MockTransport(respond)
    ) as client:
        attempt = LoginAttempt(client)
        await attempt.start()
        result = await attempt.poll()
    assert result.credentials is not None
    cookies = {item["name"]: item for item in result.credentials.session.cookies}
    assert cookies["wr_skey"]["value"] == "cookie-new"
    assert cookies["wr_skey"]["expires"] is not None
    assert cookies["wr_rt"]["value"] == "cookie-refresh"


@pytest.mark.parametrize("age", ["600", "invalid"])
async def test_cookie_max_age_precedence_and_invalid_attribute(age: str) -> None:
    """Max-Age优先于Expires，无效属性不会使认证响应处理崩溃。"""
    credentials = Credentials(vid="reader", skey="old")
    expires = "Wed, 01 Jan 2020 00:00:00 GMT" if age == "600" else "Wed, 01 Jan 2031 00:00:00 GMT"
    request = httpx.Request("GET", "https://weread.qq.com/")
    await credentials.session.capture(
        httpx.Response(
            200,
            request=request,
            headers={
                "set-cookie": f"wr_skey=new; Path=/; Max-Age={age}; Expires={expires}",
            },
        )
    )
    if age == "600":
        assert credentials.session.cookies[0]["value"] == "new"
        assert credentials.session.cookies[0]["expires"] > 0


async def test_default_path_cookie_deletion_preserves_same_identity() -> None:
    """无Path的设置及删除均采用响应目录，不能留下仍可发送的旧令牌。"""
    credentials = Credentials(vid="reader", skey="old")
    request = httpx.Request("GET", "https://weread.qq.com/private/start")
    await credentials.session.capture(
        httpx.Response(200, request=request, headers={"set-cookie": "wr_skey=scoped; Secure"})
    )
    assert credentials.session.cookies[0]["path"] == "/private"
    await credentials.session.capture(
        httpx.Response(200, request=request, headers={"set-cookie": "wr_skey=; Max-Age=0"})
    )
    assert len(credentials.session.cookies) == 1
    outgoing = httpx.Request("GET", "https://weread.qq.com/private/read")
    await credentials.session.prepare(outgoing)
    assert "scoped" not in outgoing.headers.get("cookie", "")
    assert "X-Skey" not in outgoing.headers


@pytest.mark.asyncio
async def test_capture_skips_persist_on_expiry_only_change_and_persists_material_changes() -> None:
    """仅过期时间微调不递增代次也不持久化钥匙串；值、作用域、安全标志或删除状态变化才持久化。"""
    credentials = Credentials(vid="reader", skey="old")
    state = credentials.session
    saves: list[int] = []

    async def save() -> None:
        """记录每次持久化时的代次。"""
        saves.append(state.generation)

    state.save = save
    request = httpx.Request("GET", "https://weread.qq.com/")

    # 首次捕获写入初始元数据
    await state.capture(
        httpx.Response(
            200,
            request=request,
            headers={
                "set-cookie": "wr_skey=same; Domain=.weread.qq.com; Path=/; Secure; Expires=Wed, 01 Jan 2031 00:00:00 GMT"
            },
        )
    )
    assert saves == [1]
    initial_expires = state.cookies[0]["expires"]

    # 仅过期时间顺延：更新内存 expires，但不递增代次也不触发持久化
    await state.capture(
        httpx.Response(
            200,
            request=request,
            headers={
                "set-cookie": "wr_skey=same; Domain=.weread.qq.com; Path=/; Secure; Expires=Thu, 02 Jan 2031 00:00:00 GMT"
            },
        )
    )
    assert saves == [1]
    assert state.generation == 1
    assert state.cookies[0]["expires"] != initial_expires

    # 1) 认证值变化 -> 递增并持久化
    await state.capture(
        httpx.Response(
            200,
            request=request,
            headers={
                "set-cookie": "wr_skey=rotated; Domain=.weread.qq.com; Path=/; Secure; Expires=Thu, 02 Jan 2031 00:00:00 GMT"
            },
        )
    )
    assert saves == [1, 2]

    # 2) 安全标志变化 -> 递增并持久化
    await state.capture(
        httpx.Response(
            200,
            request=request,
            headers={
                "set-cookie": "wr_skey=rotated; Domain=.weread.qq.com; Path=/; Expires=Thu, 02 Jan 2031 00:00:00 GMT"
            },
        )
    )
    assert saves == [1, 2, 3]

    # 3) 域作用域标志变化（.weread.qq.com -> host-only weread.qq.com）-> 递增并持久化
    await state.capture(
        httpx.Response(
            200,
            request=request,
            headers={
                "set-cookie": "wr_skey=rotated; Path=/; Expires=Thu, 02 Jan 2031 00:00:00 GMT"
            },
        )
    )
    assert saves == [1, 2, 3, 4]

    # 4) 路径作用域变化 -> 递增并持久化
    await state.capture(
        httpx.Response(
            200,
            request=request,
            headers={
                "set-cookie": "wr_skey=rotated; Path=/web; Expires=Thu, 02 Jan 2031 00:00:00 GMT"
            },
        )
    )
    assert saves == [1, 2, 3, 4, 5]

    # 5) 删除状态变化（活跃 -> 删除墓碑）-> 递增并持久化；重复下发同一删除墓碑不再重复持久化
    await state.capture(
        httpx.Response(
            200,
            request=request,
            headers={"set-cookie": "wr_skey=; Path=/web; Max-Age=0"},
        )
    )
    assert saves == [1, 2, 3, 4, 5, 6]
    await state.capture(
        httpx.Response(
            200,
            request=request,
            headers={"set-cookie": "wr_skey=; Path=/web; Max-Age=0"},
        )
    )
    assert saves == [1, 2, 3, 4, 5, 6]
