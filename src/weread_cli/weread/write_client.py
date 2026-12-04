"""网页写回请求边界；单次发送，不在 HTTP 层自动重试。"""

import base64
from dataclasses import dataclass, field
from typing import Any, Literal
from urllib.parse import quote

import httpx

from weread_cli.account.web_session import ResponseAccountMismatch
from weread_cli.weread.chapter_protocol import encode_id
from weread_cli.weread.write_protocol import WriteContext

AUTH_ERROR_CODES = frozenset({-2010, -2012, -2013})
TOKEN_EXPIRED_CODE = -2054

RENEWAL_TRIGGER_CODES = (-2010, -2012)


def renewal_allows_retry(
    renewal: dict[str, Any], *, rejection_code: int | None, target_path: str
) -> bool:
    """按官网语义判断是否可重试明确拒绝的原请求，-12013 仅适用于非支付请求。"""
    code = renewal.get("errCode", renewal.get("errcode"))
    return (renewal.get("succ") == 1 and not code) or (
        code == -12013 and rejection_code in RENEWAL_TRIGGER_CODES and "/web/pay" not in target_path
    )


WriteReason = Literal[
    "",
    "connect_timeout",
    "pool_timeout",
    "connect_error",
    "read_timeout",
    "write_timeout",
    "timeout",
    "request_error",
    "rate_limited",
    "auth_redirect",
    "http_auth_rejected",
    "http_client_rejected",
    "http_server_error",
    "http_unexpected_status",
    "invalid_json",
    "non_object_json",
    "auth_error_code",
    "token_expired",
    "service_error_code",
    "succ_false",
    "confirmed",
    "empty_json_object",
    "missing_identifier",
    "missing_succ",
]
_AUTH_REJECTION_REASONS: frozenset[WriteReason] = frozenset(
    {"auth_redirect", "http_auth_rejected", "auth_error_code"}
)


def is_auth_http_status(status_code: int) -> bool:
    """判断 HTTP 状态码 status_code 是否属于网页会话认证失效（3xx、401 或 403）。"""
    return status_code in (401, 403) or 300 <= status_code < 400


async def renew_session(client: httpx.AsyncClient, target_path: str) -> dict[str, Any]:
    """使用 client 单次执行官网正常续期；target_path 为待验证接口，返回回执并保留响应 Cookie。"""
    response = await client.post(
        "/web/login/renewal",
        json={"rq": quote(target_path, safe="-_.!~*'()"), "ql": client.cookies.get("wr_ql") == "1"},
        headers={"Origin": "https://weread.qq.com", "Referer": "https://weread.qq.com/"},
        follow_redirects=False,
    )
    response.raise_for_status()
    data = response.json()
    if not isinstance(data, dict):
        raise ValueError("网页续期回执不是对象。")
    return data


async def matching_account(client: httpx.AsyncClient, api_key: str) -> bool:
    """确认 client 当前网页会话查询出的官方 Key 与 api_key 一致，拒绝读写跨账号。"""
    response = await client.get("/api/skills/apikeyGet", params={"only_show": "1"})
    response.raise_for_status()
    data = response.json()
    return (
        bool(api_key)
        and data.get("apikey") == api_key
        and not data.get("errcode", data.get("errCode", 0))
    )


def _sorted_keys(data: dict[Any, Any]) -> tuple[str, ...]:
    """返回字典顶层键的排序元组，仅保留脱敏键名不含任何值。"""
    return tuple(sorted(str(key) for key in data))


def _response_keys(response: httpx.Response) -> tuple[str, ...]:
    """安全提取非 2xx 响应的 JSON 顶层键，解析失败或非对象时返回空元组。"""
    try:
        parsed = response.json()
    except ValueError:
        return ()
    return _sorted_keys(parsed) if isinstance(parsed, dict) else ()


def _not_sent_reason(error: httpx.RequestError) -> WriteReason:
    """将发送前连接异常归类为固定脱敏原因标签。"""
    if isinstance(error, httpx.ConnectTimeout):
        return "connect_timeout"
    if isinstance(error, httpx.PoolTimeout):
        return "pool_timeout"
    return "connect_error"


def _unknown_request_reason(error: httpx.RequestError) -> WriteReason:
    """将发送后结果不明的网络异常归类为固定脱敏原因标签。"""
    if isinstance(error, httpx.ReadTimeout):
        return "read_timeout"
    if isinstance(error, httpx.WriteTimeout):
        return "write_timeout"
    if isinstance(error, httpx.TimeoutException):
        return "timeout"
    return "request_error"


@dataclass(frozen=True)
class WriteResult:
    """status 区分回执、拒绝、未发送和结果不明；data 不参与日志表示。

    reason 为固定脱敏分类原因，response_keys 为排序后的响应顶层键元组，绝不包含字段值。
    """

    status: Literal["confirmed", "rejected", "not_sent", "unknown"]
    data: dict[str, Any] = field(default_factory=dict, repr=False)
    http_status: int | None = None
    reason: WriteReason = ""
    response_keys: tuple[str, ...] = ()

    @property
    def is_auth_rejection(self) -> bool:
        """返回本次写回结果是否属于明确认证失效拒绝（HTTP 3xx/401/403 或 -2010/-2012/-2013）。"""
        return self.status == "rejected" and self.reason in _AUTH_REJECTION_REASONS

    @property
    def is_token_expired(self) -> bool:
        """返回本次写回结果是否属于计时 token 过期拒绝（-2054）。"""
        return self.status == "rejected" and self.reason == "token_expired"


class WriteClient:
    """只写入 context 指定的本人书籍；client 提供已有的网页会话与 HTTP 边界。"""

    def __init__(self, client: httpx.AsyncClient, context: WriteContext) -> None:
        """client 不携带官方网关 Key，context 来自当前实际阅读页。"""
        self.client = client
        self.context = context
        self.referer = f"https://weread.qq.com/web/reader/{encode_id(context.book_id)}k{encode_id(context.chapter_uid)}"

    async def _post(
        self, path: str, body: dict[str, Any], identifier: str | None = None
    ) -> WriteResult:
        """向 path 单次发送 body；identifier 指定创建操作必须返回的云端标识。"""
        try:
            response = await self.client.post(
                path,
                json=body,
                headers={"Referer": self.referer, "Origin": "https://weread.qq.com"},
                follow_redirects=False,
            )
        except ResponseAccountMismatch:
            raise
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as error:
            return WriteResult("not_sent", reason=_not_sent_reason(error))
        except httpx.RequestError as error:
            return WriteResult("unknown", reason=_unknown_request_reason(error))
        status_code = response.status_code
        if status_code == 429:
            return WriteResult(
                "not_sent",
                http_status=status_code,
                reason="rate_limited",
                response_keys=_response_keys(response),
            )
        if 300 <= status_code < 400:
            return WriteResult(
                "rejected",
                http_status=status_code,
                reason="auth_redirect",
                response_keys=_response_keys(response),
            )
        if 400 <= status_code < 500:
            return WriteResult(
                "rejected",
                http_status=status_code,
                reason="http_auth_rejected"
                if status_code in (401, 403)
                else "http_client_rejected",
                response_keys=_response_keys(response),
            )
        if not 200 <= status_code < 300:
            return WriteResult(
                "unknown",
                http_status=status_code,
                reason="http_server_error" if status_code >= 500 else "http_unexpected_status",
                response_keys=_response_keys(response),
            )
        try:
            data = response.json()
        except ValueError:
            return WriteResult("unknown", http_status=status_code, reason="invalid_json")
        if not isinstance(data, dict):
            return WriteResult("unknown", http_status=status_code, reason="non_object_json")
        keys = _sorted_keys(data)
        err_code = data.get("errCode", data.get("errcode", 0))
        if err_code or data.get("succ") in (0, False):
            reason: WriteReason
            if err_code in AUTH_ERROR_CODES:
                reason = "auth_error_code"
            elif err_code == TOKEN_EXPIRED_CODE:
                reason = "token_expired"
            elif err_code:
                reason = "service_error_code"
            else:
                reason = "succ_false"
            return WriteResult("rejected", data, status_code, reason=reason, response_keys=keys)
        accepted = bool(data.get(identifier)) if identifier else data.get("succ") == 1
        if accepted:
            return WriteResult(
                "confirmed", data, status_code, reason="confirmed", response_keys=keys
            )
        unknown_reason: WriteReason
        if not data:
            unknown_reason = "empty_json_object"
        elif identifier:
            unknown_reason = "missing_identifier"
        else:
            unknown_reason = "missing_succ"
        return WriteResult("unknown", data, status_code, reason=unknown_reason, response_keys=keys)

    def annotation_fields(self, range_value: str) -> dict[str, Any]:
        """按当前章节身份建立 range_value 的批注字段，不猜测章节序号或版本。"""
        context = self.context
        return {
            "bookId": context.book_id,
            "chapterUid": int(context.chapter_uid),
            "chapterIdx": context.chapter_idx,
            "bookVersion": context.book_version,
            "type": 1,
            "range": range_value,
        }

    async def add_highlight(self, range_value: str, text: str) -> WriteResult:
        """给 range_value 的原文 text 新建波浪线，成功需要云端 bookmarkId。"""
        body = self.annotation_fields(range_value)
        body.update(style=2, markText=base64.b64encode(text.encode()).decode())
        return await self._post("/web/book/addBookmark", body, "bookmarkId")

    async def remove_highlight(self, bookmark_id: str) -> WriteResult:
        """删除调用者已确认属于本次验证的 bookmark_id，不执行范围清空。"""
        return await self._post("/web/book/removeBookmark", {"bookmarkId": bookmark_id})

    async def add_thought(
        self, range_value: str, abstract: str, content: str, *, private: bool
    ) -> WriteResult:
        """给 range_value 的 abstract 写 content，private 决定是否发送私密标志。"""
        body = self.annotation_fields(range_value)
        body.pop("chapterIdx")
        body.update(abstract=abstract, content=content)
        if private:
            body["isPrivate"] = 1
        return await self._post("/web/review/add", body, "reviewId")

    async def delete_thought(self, review_id: str) -> WriteResult:
        """只删除调用者已经确认的本人 review_id。"""
        return await self._post("/web/review/delete", {"reviewId": review_id})

    async def write_position(self, payload: dict[str, str | int | bool]) -> WriteResult:
        """发送显式构造的 payload；有无 rt 决定是否声明实际阅读秒数。"""
        return await self._post("/web/book/read", payload)
