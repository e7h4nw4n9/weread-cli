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


@pytest.mark.parametrize("read_first", [False, True])
async def test_read_and_write_share_only_eligible_session_renewal(
    tmp_path: Path, read_first: bool
) -> None:
    """read_first 决定谁先续期，只有经双重核对的回执可供写回复用。"""
    renewed = asyncio.Event()
    release = asyncio.Event()
    read_rejected = asyncio.Event()
    paths: list[str] = []
    renewals = 0

    async def respond(request: httpx.Request) -> httpx.Response:
        """在两个入口之间安排竞争，并用 -12013 表示可重试回执。"""
        nonlocal renewals
        path = request.url.path
        paths.append(path)
        if path.endswith("apikeyGet"):
            return httpx.Response(200, json={"apikey": "key"})
        if path.endswith("renewal"):
            renewals += 1
            if renewals == 1:
                renewed.set()
                await release.wait()
            return httpx.Response(200, json={"errCode": -12013})
        if not read_rejected.is_set():
            read_rejected.set()
            return httpx.Response(200, json={"errCode": -2012})
        return httpx.Response(200, json={"ok": True})

    provider = WereadProvider(
        Credentials(vid="reader", skey="old", api_key="key"),
        httpx.MockTransport(respond),
        tmp_path,
    )
    epoch = provider.renewal_epoch

    async def write_renewal() -> None:
        """模拟已经明确收到 -2012 的写回进入续期。"""
        await provider.renew_write_session(
            expected_epoch=epoch, rejection_code=-2012, target_path="/web/book/read"
        )

    try:
        async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
            if read_first:
                read = tasks.create_task(
                    provider._read_web(read_metadata, "/web/book/chapterInfos")
                )
                await renewed.wait()
                tasks.create_task(write_renewal())
            else:
                tasks.create_task(write_renewal())
                await renewed.wait()
                read = tasks.create_task(
                    provider._read_web(read_metadata, "/web/book/chapterInfos")
                )
                await read_rejected.wait()
            release.set()
        assert read.result() == {"ok": True}
        assert renewals == (2 if read_first else 1)
        assert paths.count("/api/skills/apikeyGet") == 2
        with pytest.raises(ValueError, match="续期未确认"):
            await provider.renew_write_session(
                expected_epoch=epoch, rejection_code=401, target_path="/web/book/read"
            )
        assert renewals == (2 if read_first else 1)
    finally:
        await provider.aclose()


async def test_failed_renewal_is_shared_by_waiting_readers(tmp_path: Path) -> None:
    """HTTP 401 的续期结果仍由同一轮已经被拒的读取共享。"""
    both_rejected = asyncio.Event()
    reads = renewals = 0

    def respond(request: httpx.Request) -> httpx.Response:
        """记录 request 的续期次数，独立核验仍接受当前网页登录。"""
        nonlocal renewals
        if request.url.path.endswith("renewal"):
            renewals += 1
            return httpx.Response(401)
        return httpx.Response(200, json={})

    async def rejected(_client: httpx.AsyncClient) -> None:
        """保证两个读取都已开始，再交由续期协调。"""
        nonlocal reads
        reads += 1
        if reads == 2:
            both_rejected.set()
        await both_rejected.wait()
        raise WebSessionExpired("fixture", code=-2012)

    provider = WereadProvider(
        Credentials(vid="reader", skey="old"), httpx.MockTransport(respond), tmp_path
    )
    async with asyncio.timeout(2):
        outcomes = await asyncio.gather(
            *(provider._read_web(rejected, "/web/book/chapterInfos") for _ in range(2)),
            return_exceptions=True,
        )
    await provider.aclose()
    assert all(isinstance(outcome, ChapterUnavailable) for outcome in outcomes)
    assert renewals == 1


async def test_12013_reused_by_write_with_eligible_rejection(tmp_path: Path) -> None:
    """首个写回拒绝码不同，后续同 Key 写回仍可按自己的拒绝码完成后核对。"""
    paths: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """记录 request；重复发出续期时立即失败。"""
        path = request.url.path
        paths.append(path)
        if path.endswith("renewal"):
            assert paths.count(path) == 1
            return httpx.Response(200, json={"errCode": -12013})
        return httpx.Response(200, json={"apikey": "key"})

    provider = WereadProvider(
        Credentials(vid="reader", skey="old", api_key="key"),
        httpx.MockTransport(respond),
        tmp_path,
    )
    epoch = provider.renewal_epoch
    try:
        with pytest.raises(ValueError, match="续期未确认"):
            await provider.renew_write_session(
                expected_epoch=epoch, rejection_code=401, target_path="/web/book/read"
            )
        await provider.renew_write_session(
            expected_epoch=epoch, rejection_code=-2012, target_path="/web/book/read"
        )
        assert paths == ["/api/skills/apikeyGet", "/web/login/renewal", "/api/skills/apikeyGet"]
    finally:
        await provider.aclose()


async def test_reusing_renewal_discards_other_provider_context(tmp_path: Path) -> None:
    """两个 Provider 持有同一会话，等待方复用回执时失效自己的写回上下文。"""
    from weread_cli.weread.write_protocol import WriteContext

    def respond(request: httpx.Request) -> httpx.Response:
        """模拟 request 的续期回执与账号核对。"""
        if request.url.path.endswith("renewal"):
            return httpx.Response(200, json={"succ": 1})
        return httpx.Response(200, json={"apikey": "key"})

    credentials = Credentials(vid="reader", skey="old", api_key="key")
    transport = httpx.MockTransport(respond)
    first = WereadProvider(credentials, transport, tmp_path)
    second = WereadProvider(credentials, transport, tmp_path)
    context = WriteContext("1", "2", 1, 1, "ps", "pc", "")
    second.store_write_context(context)
    epoch = first.renewal_epoch
    try:
        await first.renew_write_session(
            expected_epoch=epoch, rejection_code=-2012, target_path="/web/book/read"
        )
        assert second.cached_write_context("1", "2") is None
        await second.renew_write_session(
            expected_epoch=epoch, rejection_code=-2012, target_path="/web/book/read"
        )
        assert second.cached_write_context("1", "2") is None
        assert first.renewal_epoch == epoch + 1
    finally:
        await first.aclose()
        await second.aclose()


async def test_late_fragment_rejection_uses_its_own_renewal_epoch(tmp_path: Path) -> None:
    """整章读取中间续期，之后才发出的分片不能复用较旧的续期。"""
    import json

    from weread_cli.weread.web_reader import fetch_chapter_with_page_state

    page_started = asyncio.Event()
    release = asyncio.Event()
    renewals: list[str] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        """挂起阅读页 request，让其他请求的续期在分片之前完成。"""
        path = request.url.path
        if path.startswith("/web/reader/"):
            page_started.set()
            await release.wait()
            state = {
                "reader": {
                    "psvts": "fixture",
                    "bookInfo": {"bookId": "1"},
                    "currentChapter": {"chapterUid": 2},
                }
            }
            return httpx.Response(200, text=f"window.__INITIAL_STATE__={json.dumps(state)}")
        if path.endswith("renewal"):
            renewals.append(json.loads(request.content)["rq"])
            return httpx.Response(200, json={"succ": 1})
        if path.endswith("apikeyGet"):
            return httpx.Response(200, json={"apikey": "key"})
        return httpx.Response(200, json={"errCode": -2012})

    provider = WereadProvider(
        Credentials(vid="reader", skey="old", api_key="key"),
        httpx.MockTransport(respond),
        tmp_path,
    )
    try:
        async with asyncio.timeout(2):

            async def read_chapter() -> None:
                """触发完整读取并验证最终的已拒绝结果。"""
                with pytest.raises(ChapterUnavailable):
                    await provider._read_web(
                        lambda client: fetch_chapter_with_page_state(client, "1", "2"),
                        "/web/reader/",
                    )

            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(read_chapter())
                await page_started.wait()
                try:
                    await provider.renew_write_session(
                        expected_epoch=0, rejection_code=-2012, target_path="/web/book/read"
                    )
                finally:
                    release.set()
        assert renewals == ["%2Fweb%2Fbook%2Fread", "%2Fweb%2Fbook%2Fchapter%2Fe_0"]
    finally:
        await provider.aclose()


async def test_failed_post_renewal_account_check_is_shared(tmp_path: Path) -> None:
    """后核对失败时，同轮写回不得重复续期或重复后核对。"""
    requests: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """允许首次账号核对和续期，其后的 request 均返回 401。"""
        path = request.url.path
        requests.append(path)
        if len(requests) == 1:
            return httpx.Response(200, json={"apikey": "key"})
        if path.endswith("renewal"):
            return httpx.Response(200, json={"succ": 1})
        return httpx.Response(401)

    provider = WereadProvider(
        Credentials(vid="reader", skey="old", api_key="key"),
        httpx.MockTransport(respond),
        tmp_path,
    )
    epoch = provider.renewal_epoch
    try:
        for _ in range(2):
            with pytest.raises(WebSessionExpired):
                await provider.renew_write_session(
                    expected_epoch=epoch, rejection_code=-2012, target_path="/web/book/read"
                )
        assert requests == ["/api/skills/apikeyGet", "/web/login/renewal", "/api/skills/apikeyGet"]
    finally:
        await provider.aclose()


async def test_shared_renewal_preserves_response_account_mismatch(tmp_path: Path) -> None:
    """共享错误仍按异账号响应处理，避免误走普通网络重试。"""
    from weread_cli.account.web_session import ResponseAccountMismatch

    requests: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """给续期 request 返回异账号的 Cookie。"""
        requests.append(request.url.path)
        if request.url.path.endswith("renewal"):
            return httpx.Response(
                200, json={"succ": 1}, headers={"set-cookie": "wr_vid=other; Path=/"}
            )
        return httpx.Response(200, json={"apikey": "key"})

    provider = WereadProvider(
        Credentials(vid="reader", skey="old", api_key="key"),
        httpx.MockTransport(respond),
        tmp_path,
    )
    try:
        for _ in range(2):
            with pytest.raises(ResponseAccountMismatch):
                await provider.renew_write_session(
                    expected_epoch=0, rejection_code=-2012, target_path="/web/book/read"
                )
        assert requests == ["/api/skills/apikeyGet", "/web/login/renewal"]
    finally:
        await provider.aclose()
