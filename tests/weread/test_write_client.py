"""只在外部 HTTP 边界验证写入报文与结果分类。"""

import json

import httpx
import pytest

from weread_tui.account.credentials import Credentials
from weread_tui.weread.client import create_web_client
from weread_tui.weread.write_client import WriteClient, matching_account, renew_session
from weread_tui.weread.write_protocol import WriteContext

CONTEXT = WriteContext("1", "2", 1, 7, "page-ps", "page-pc", "page-token")


async def test_native_session_renewal_preserves_response_cookie_for_subsequent_write() -> None:
    """正常续期只发 rq/ql；随后业务请求必须沿用服务端返回的 Cookie，不重放旧值。"""
    paths: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """在 HTTP 边界模拟续期成功，账号令牌只使用合成值。"""
        paths.append(request.url.path)
        if request.url.path == "/web/login/renewal":
            assert json.loads(request.content) == {"rq": "%2Fweb%2Fbook%2FaddBookmark", "ql": False}
            return httpx.Response(
                200,
                json={"succ": 1},
                headers={
                    "Set-Cookie": "wr_skey=renewed-session; Domain=.weread.qq.com; Path=/; Secure"
                },
            )
        assert request.url.path == "/web/book/addBookmark"
        assert "wr_skey=renewed-session" in request.headers["cookie"]
        assert "wr_skey=old-session" not in request.headers["cookie"]
        return httpx.Response(200, json={"bookmarkId": "created"})

    async with create_web_client(
        Credentials(vid="user", skey="old-session"), httpx.MockTransport(respond)
    ) as client:
        data = await renew_session(client, "/web/book/addBookmark")
        assert data["succ"] == 1
        result = await WriteClient(client, CONTEXT).add_highlight("4-7", "甲😀")
    assert result.status == "confirmed"
    assert paths == ["/web/login/renewal", "/web/book/addBookmark"]


@pytest.mark.parametrize(
    "actual_key,expected", [("saved-key", True), ("another-account-key", False), ("", False)]
)
async def test_account_check_compares_key_to_current_web_session(
    actual_key: str, expected: bool
) -> None:
    """actual_key 来自网页会话，不能用两个凭据各自可用来证明它们属于同一账号。"""

    def respond(request: httpx.Request) -> httpx.Response:
        """仅允许已确认的本人密钥查询，不通过未知用户接口猜身份。"""
        assert request.url.path == "/api/skills/apikeyGet"
        assert request.url.params["only_show"] == "1"
        return httpx.Response(200, json={"apikey": actual_key})

    async with create_web_client(Credentials(), httpx.MockTransport(respond)) as client:
        assert await matching_account(client, "saved-key") is expected


async def test_highlight_encodes_text_and_returns_remote_identifier() -> None:
    """验证真实请求字段，返回值必须来自服务端而非本地虚构。"""

    def respond(request: httpx.Request) -> httpx.Response:
        """request 是外部请求；只接受该固定合成划线。"""
        assert request.url.path == "/web/book/addBookmark"
        assert request.headers["origin"] == "https://weread.qq.com"
        assert request.headers.get("authorization") is None
        assert json.loads(request.content) == {
            "bookId": "1",
            "chapterUid": 2,
            "chapterIdx": 1,
            "bookVersion": 7,
            "type": 1,
            "style": 2,
            "range": "4-7",
            "markText": "55Sy8J+YgA==",
        }
        return httpx.Response(200, json={"bookmarkId": "created"})

    async with create_web_client(
        Credentials(vid="user", skey="secret"), httpx.MockTransport(respond)
    ) as client:
        result = await WriteClient(client, CONTEXT).add_highlight("4-7", "甲😀")
    assert result.status == "confirmed" and result.data["bookmarkId"] == "created"


@pytest.mark.parametrize(
    "failure,expected",
    [
        ("connect", "not_sent"),
        ("read-timeout", "unknown"),
        ("bad-json", "unknown"),
        ("server-error", "unknown"),
        ("rejected", "rejected"),
        ("denied", "rejected"),
    ],
)
async def test_failed_writes_are_classified_without_automatic_retries(
    failure: str, expected: str
) -> None:
    """failure 注入外部故障，expected 为调用者可观察的结果，任何请求都不得盲重发。"""
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """记录外部请求并返回 failure 指定的结果。"""
        requests.append(request)
        if failure == "connect":
            raise httpx.ConnectError("offline", request=request)
        if failure == "read-timeout":
            raise httpx.ReadTimeout("reply lost", request=request)
        if failure == "bad-json":
            return httpx.Response(200, text="not json")
        if failure == "server-error":
            return httpx.Response(500)
        if failure == "denied":
            return httpx.Response(403)
        return httpx.Response(200, json={"errCode": -2012})

    async with create_web_client(Credentials(), httpx.MockTransport(respond)) as client:
        result = await WriteClient(client, CONTEXT).remove_highlight("created")
    assert result.status == expected
    assert len(requests) == 1


async def test_private_thought_uses_numeric_visibility_flag() -> None:
    """官网私密字段为数值 1，不能仅凭 Python True 等于 1 就忽略 JSON 类型。"""

    def respond(request: httpx.Request) -> httpx.Response:
        """检查传输层实际 JSON 类型，不模拟项目内部对象。"""
        body = json.loads(request.content)
        assert request.url.path == "/web/review/add"
        assert type(body["isPrivate"]) is int and body["isPrivate"] == 1
        assert body["abstract"] == "原文" and body["content"] == "合成想法"
        return httpx.Response(200, json={"reviewId": "thought"})

    async with create_web_client(Credentials(), httpx.MockTransport(respond)) as client:
        result = await WriteClient(client, CONTEXT).add_thought(
            "4-7", "原文", "合成想法", private=True
        )
    assert result.status == "confirmed"
