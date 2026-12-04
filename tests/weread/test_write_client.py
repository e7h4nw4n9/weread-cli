"""只在外部 HTTP 边界验证写入报文与结果分类。"""

import json

import httpx
import pytest

from weread_cli.account.credentials import Credentials
from weread_cli.weread.client import create_web_client
from weread_cli.weread.write_client import (
    WriteClient,
    is_auth_http_status,
    matching_account,
    renew_session,
)
from weread_cli.weread.write_protocol import WriteContext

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


@pytest.mark.parametrize(
    "response_factory,expected_status,expected_http,expected_reason,expected_keys,expected_auth,expected_token_expired",
    [
        (
            lambda: httpx.Response(429, json={"z_secret": "SECRET_VAL", "a_info": "SECRET_2"}),
            "not_sent",
            429,
            "rate_limited",
            ("a_info", "z_secret"),
            False,
            False,
        ),
        (
            lambda: httpx.Response(302, headers={"Location": "https://weread.qq.com/login"}),
            "rejected",
            302,
            "auth_redirect",
            (),
            True,
            False,
        ),
        (
            lambda: httpx.Response(307),
            "rejected",
            307,
            "auth_redirect",
            (),
            True,
            False,
        ),
        (
            lambda: httpx.Response(401),
            "rejected",
            401,
            "http_auth_rejected",
            (),
            True,
            False,
        ),
        (
            lambda: httpx.Response(403),
            "rejected",
            403,
            "http_auth_rejected",
            (),
            True,
            False,
        ),
        (
            lambda: httpx.Response(400),
            "rejected",
            400,
            "http_client_rejected",
            (),
            False,
            False,
        ),
        (
            lambda: httpx.Response(200, json={}),
            "unknown",
            200,
            "empty_json_object",
            (),
            False,
            False,
        ),
        (
            lambda: httpx.Response(200, json={"zKey": "SECRET_VAL", "aKey": "TOKEN_VAL"}),
            "unknown",
            200,
            "missing_succ",
            ("aKey", "zKey"),
            False,
            False,
        ),
        (
            lambda: httpx.Response(200, json={"succ": 1, "extra": "SECRET_VAL"}),
            "confirmed",
            200,
            "confirmed",
            ("extra", "succ"),
            False,
            False,
        ),
        (
            lambda: httpx.Response(200, json={"errCode": -2012, "errMsg": "SECRET_MSG"}),
            "rejected",
            200,
            "auth_error_code",
            ("errCode", "errMsg"),
            True,
            False,
        ),
        (
            lambda: httpx.Response(200, json={"errCode": -2054, "detail": "SECRET_TOKEN"}),
            "rejected",
            200,
            "token_expired",
            ("detail", "errCode"),
            False,
            True,
        ),
        (
            lambda: httpx.Response(200, json={"errCode": -9999, "errMsg": "SECRET_ERR"}),
            "rejected",
            200,
            "service_error_code",
            ("errCode", "errMsg"),
            False,
            False,
        ),
        (
            lambda: httpx.Response(200, json={"succ": 0, "msg": "SECRET_FAIL"}),
            "rejected",
            200,
            "succ_false",
            ("msg", "succ"),
            False,
            False,
        ),
    ],
)
async def test_write_result_classifies_429_3xx_and_exposes_sanitized_reason_and_sorted_keys(
    response_factory: object,
    expected_status: str,
    expected_http: int,
    expected_reason: str,
    expected_keys: tuple[str, ...],
    expected_auth: bool,
    expected_token_expired: bool,
) -> None:
    """HTTP 429 归类为未发送，3xx/401/403 归类为认证失效拒绝，WriteResult 仅暴露脱敏原因与排序顶层键。"""
    assert callable(response_factory)

    def respond(_request: httpx.Request) -> httpx.Response:
        """返回预设合成响应验证错误分类与脱敏字段。"""
        response = response_factory()
        assert isinstance(response, httpx.Response)
        return response

    async with create_web_client(Credentials(), httpx.MockTransport(respond)) as client:
        result = await WriteClient(client, CONTEXT).write_position({"co": 1})
    assert result.status == expected_status
    assert result.http_status == expected_http
    assert result.reason == expected_reason
    assert result.response_keys == expected_keys
    assert result.is_auth_rejection is expected_auth
    assert result.is_token_expired is expected_token_expired
    assert is_auth_http_status(expected_http) is (
        expected_http in (401, 403) or 300 <= expected_http < 400
    )
    rendered = repr(result)
    for secret in (
        "SECRET_VAL",
        "SECRET_2",
        "TOKEN_VAL",
        "SECRET_MSG",
        "SECRET_TOKEN",
        "SECRET_ERR",
        "SECRET_FAIL",
    ):
        assert secret not in rendered


async def test_write_client_propagates_response_account_mismatch() -> None:
    """写回响应携带其他账号 wr_vid 时，专用异常穿透写回边界且兼容 httpx.RequestError。"""
    from weread_cli.account.web_session import ResponseAccountMismatch

    def respond(_request: httpx.Request) -> httpx.Response:
        """模拟服务端写回响应下发跨账号 Cookie。"""
        return httpx.Response(
            200,
            json={"succ": 1},
            headers={"Set-Cookie": "wr_vid=other-account; Domain=.weread.qq.com; Path=/"},
        )

    credentials = Credentials(vid="reader", skey="secret")
    async with create_web_client(credentials, httpx.MockTransport(respond)) as client:
        with pytest.raises(ResponseAccountMismatch) as exc_info:
            await WriteClient(client, CONTEXT).write_position({"co": 1})
    assert isinstance(exc_info.value, httpx.RequestError)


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
