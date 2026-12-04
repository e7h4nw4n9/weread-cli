"""网页只读续期在合成 HTTP 边界中的恢复与失效判定。"""

import asyncio
from pathlib import Path

import httpx
import pytest

from weread_cli.account.credentials import Credentials
from weread_cli.weread.provider import WereadProvider
from weread_cli.weread.web_reader import (
    ChapterUnavailable,
    WebSessionExpired,
    check_response,
    check_service_error,
)


async def read_metadata(client: httpx.AsyncClient) -> dict[str, object]:
    """读取 client 的元数据并沿用真实业务错误解析。"""
    response = await client.get("/web/book/chapterInfos")
    check_response(response)
    data: dict[str, object] = response.json()
    check_service_error(data)
    return data


@pytest.mark.asyncio
@pytest.mark.parametrize("renewal", [{"succ": 1}, {"errCode": -12013}])
async def test_rotation_recovers_concurrent_reads_once(
    tmp_path: Path, renewal: dict[str, int]
) -> None:
    """同时拒绝的读取共享一次续期，重试携带轮换后的认证。"""
    renewals = 0
    old_reads = 0
    both_failed = asyncio.Event()

    async def respond(request: httpx.Request) -> httpx.Response:
        """协调两个旧会话 request 同时拒绝，再轮换 Cookie。"""
        nonlocal renewals, old_reads
        if request.url.path.endswith("renewal"):
            renewals += 1
            return httpx.Response(
                200, json=renewal, headers={"set-cookie": "wr_skey=fresh; Path=/; Secure"}
            )
        if request.url.path.endswith("apikeyGet"):
            return httpx.Response(200, json={"validKey": True})
        if request.headers.get("X-Skey") != "fresh":
            old_reads += 1
            if old_reads == 2:
                both_failed.set()
            await both_failed.wait()
            return httpx.Response(200, json={"errCode": -2012})
        assert "wr_skey=fresh" in request.headers["cookie"]
        return httpx.Response(200, json={"ok": True})

    provider = WereadProvider(
        Credentials(vid="reader", skey="old"), httpx.MockTransport(respond), tmp_path
    )
    results = await asyncio.gather(
        *(provider._read_web(read_metadata, "/web/book/chapterInfos") for _ in range(2))
    )
    assert results == [{"ok": True}, {"ok": True}]
    assert renewals == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status,code", [(401, None), (200, -2012)])
async def test_only_confirmed_invalid_probe_expires(
    tmp_path: Path, status: int, code: int | None
) -> None:
    """续期及核验明确拒绝时才要求扫码。"""

    def respond(request: httpx.Request) -> httpx.Response:
        """为 request 返回明确失效，而非资源服务器异常。"""
        if request.url.path.endswith(("renewal", "apikeyGet")):
            return httpx.Response(status, json={"errCode": code} if code else {})
        return httpx.Response(200, json={"errCode": -2012})

    provider = WereadProvider(
        Credentials(vid="reader", skey="old"), httpx.MockTransport(respond), tmp_path
    )
    with pytest.raises(WebSessionExpired):
        await provider._read_web(read_metadata, "/web/book/chapterInfos")


@pytest.mark.asyncio
async def test_valid_session_with_denied_resource_does_not_expire(tmp_path: Path) -> None:
    """资源仍拒绝但私有核验有效时保留登录，仅报告内容不可用。"""

    def respond(request: httpx.Request) -> httpx.Response:
        """认证接口接受 request，元数据继续拒绝。"""
        if request.url.path.endswith("renewal"):
            return httpx.Response(200, json={"succ": 1})
        if request.url.path.endswith("apikeyGet"):
            return httpx.Response(200, json={"validKey": True})
        return httpx.Response(200, json={"errCode": -2012})

    provider = WereadProvider(
        Credentials(vid="reader", skey="old"), httpx.MockTransport(respond), tmp_path
    )
    with pytest.raises(ChapterUnavailable):
        await provider._read_web(read_metadata, "/web/book/chapterInfos")


@pytest.mark.asyncio
async def test_network_error_does_not_trigger_authentication_requests(tmp_path: Path) -> None:
    """读取断网直接报告原错误，不续期或要求扫码。"""
    paths: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """记录 request 后模拟连接失败。"""
        paths.append(request.url.path)
        raise httpx.ConnectError("offline", request=request)

    provider = WereadProvider(
        Credentials(vid="reader", skey="old"), httpx.MockTransport(respond), tmp_path
    )
    with pytest.raises((httpx.RequestError, ChapterUnavailable)) as failure:
        await provider._read_web(read_metadata, "/web/book/chapterInfos")
    assert not isinstance(failure.value, WebSessionExpired)
    assert paths == ["/web/book/chapterInfos"]


async def test_explicitly_expired_read_session_does_not_renew(tmp_path: Path) -> None:
    """正文明确返回 -2013 时直接报告失效，仅发送原请求。"""

    def respond(request: httpx.Request) -> httpx.Response:
        """request 只允许访问章节元数据。"""
        assert request.url.path == "/web/book/chapterInfos"
        return httpx.Response(200, json={"errCode": -2013})

    provider = WereadProvider(
        Credentials(vid="reader", skey="old"), httpx.MockTransport(respond), tmp_path
    )
    try:
        with pytest.raises(WebSessionExpired) as error:
            await provider._read_web(read_metadata, "/web/book/chapterInfos")
        assert error.value.code == -2013
    finally:
        await provider.aclose()
