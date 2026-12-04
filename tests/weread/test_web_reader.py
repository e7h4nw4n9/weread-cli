"""在真实 HTTP 边界模拟正常响应和明确拒绝。"""

import asyncio
import json
from hashlib import md5
from pathlib import Path

import httpx
import pytest

from weread_cli.weread.chapter_protocol import ContentError
from weread_cli.weread.web_reader import (
    ChapterPageState,
    WebSessionExpired,
    fetch_chapter,
    fetch_chapter_with_page_state,
    fetch_stylesheet,
)


async def test_txt_chapter_joins_parts_before_decoding() -> None:
    """TXT 元数据不加入正文，t_1 的合法空对象不当作网络失败。"""

    def respond(request: httpx.Request) -> httpx.Response:
        """为 request 返回独立手算的短正文样本。"""
        if request.method == "GET":
            state = {
                "reader": {
                    "psvts": "state",
                    "bookInfo": {"bookId": "1"},
                    "currentChapter": {"chapterUid": 2},
                }
            }
            return httpx.Response(
                200, text=f"<script>window.__INITIAL_STATE__={json.dumps(state)};</script>"
            )
        data = json.loads(request.content)
        assert data["ps"] == "state"
        assert data["prevChapter"] is False
        assert type(data["ct"]) is int and type(data["r"]) is int
        assert "s" in data and "pc" in data
        if request.url.path.endswith("e_0"):
            return httpx.Response(200, json={"bookId": "1", "chapterUid": 2})
        if request.url.path.endswith("t_0"):
            payload = "!QkJDRA=="
            return httpx.Response(200, text=md5(payload.encode()).hexdigest() + payload)
        assert request.url.path.endswith("t_1")
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(
        base_url="https://weread.qq.com", transport=httpx.MockTransport(respond)
    ) as client:
        source, format_name = await fetch_chapter(client, "1", "2")
    assert source == "$4$D"
    assert format_name == "txt"


async def test_denied_chapter_is_not_decoded_or_retried() -> None:
    """HTTP 403 表示拒绝访问，不尝试改变参数再次请求。"""

    def respond(request: httpx.Request) -> httpx.Response:
        """拒绝 request，不提供任何正文分片。"""
        return httpx.Response(403)

    async with httpx.AsyncClient(
        base_url="https://weread.qq.com", transport=httpx.MockTransport(respond)
    ) as client:
        with pytest.raises(ContentError, match="访问"):
            await fetch_chapter(client, "1", "2")


@pytest.mark.parametrize(
    "payloads,expected",
    [
        (["a", "bbbb", "c"], "版本"),
        (["!AAAAA", "AAAAAA", "AAAAA"], "XML"),
    ],
)
async def test_inconsistent_epub_parts_are_not_displayed(
    payloads: list[str], expected: str
) -> None:
    """payloads 为独立有效 MD5 的错误分片组，expected 为完整性错误原因。"""

    def respond(request: httpx.Request) -> httpx.Response:
        """按 request 返回单片有效但整组不可用的内容。"""
        if request.method == "GET":
            state = {
                "reader": {
                    "psvts": "state",
                    "bookInfo": {"bookId": "1"},
                    "currentChapter": {"chapterUid": 2},
                }
            }
            return httpx.Response(
                200, text=f"<script>window.__INITIAL_STATE__={json.dumps(state)};</script>"
            )
        index = {"e_0": 0, "e_1": 1, "e_3": 2}[request.url.path.rsplit("/", 1)[1]]
        payload = payloads[index]
        return httpx.Response(200, text=md5(payload.encode()).hexdigest() + payload)

    async with httpx.AsyncClient(
        base_url="https://weread.qq.com", transport=httpx.MockTransport(respond)
    ) as client:
        with pytest.raises(ContentError, match=expected):
            await fetch_chapter(client, "1", "2")


@pytest.mark.parametrize("code,expired", [(-2013, True), (-2999, False)])
async def test_service_error_distinguishes_expired_session(code: int, expired: bool) -> None:
    """code 为官网已识别的失效码或未知拒绝，expired 表示是否应结束会话。"""

    def respond(request: httpx.Request) -> httpx.Response:
        """对 request 返回指定正文业务码。"""
        if request.method == "GET":
            state = {
                "reader": {
                    "psvts": "state",
                    "bookInfo": {"bookId": "1"},
                    "currentChapter": {"chapterUid": 2},
                }
            }
            return httpx.Response(
                200, text=f"<script>window.__INITIAL_STATE__={json.dumps(state)};</script>"
            )
        return httpx.Response(200, json={"errCode": code})

    async with httpx.AsyncClient(
        base_url="https://weread.qq.com", transport=httpx.MockTransport(respond)
    ) as client:
        with pytest.raises(ContentError) as error:
            await fetch_chapter(client, "1", "2")
    assert isinstance(error.value, WebSessionExpired) == expired


@pytest.mark.parametrize(
    ("state", "expect_book_matched", "expect_returned_uid"),
    [
        (
            {
                "reader": {
                    "psvts": "state",
                    "bookInfo": {"bookId": "1"},
                    "currentChapter": {"chapterUid": 3},
                }
            },
            True,
            "3",
        ),
        (
            {
                "reader": {
                    "psvts": "state",
                    "bookInfo": {"bookId": "999"},
                    "currentChapter": {"chapterUid": 2},
                }
            },
            False,
            "2",
        ),
    ],
)
async def test_chapter_or_book_mismatch_fails_and_logs_warning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    state: dict[str, object],
    expect_book_matched: bool,
    expect_returned_uid: str,
) -> None:
    """tmp_path/monkeypatch 隔离日志；state 模拟错书或错章，校验 expect_book_matched/expect_returned_uid 诊断。"""
    from weread_cli.core import diagnostics

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    assert diagnostics.configure(level="warning")
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            200, text=f"<script>window.__INITIAL_STATE__={json.dumps(state)};</script>"
        )
    )
    async with httpx.AsyncClient(base_url="https://weread.qq.com", transport=transport) as client:
        with pytest.raises(ContentError, match="其他书籍或章节"):
            await fetch_chapter(client, "1", "2")

    content = (tmp_path / ".local/state/weread-cli/weread.log").read_text()
    entries = [
        (line.split(" ", 3)[2], json.loads(line.split(" ", 3)[3]))
        for line in content.splitlines()
        if line.strip()
    ]
    assert any(
        level == "WARNING"
        and record["stage"] == "chapter.state_mismatch"
        and record["book_id"] == "1"
        and record["book_matched"] is expect_book_matched
        and record["requested_chapter_uid"] == "2"
        and record["returned_chapter_uid"] == expect_returned_uid
        for level, record in entries
    )


async def test_fetch_chapter_with_page_state_fetches_epub_parts_concurrently_without_stylesheet(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """确认 e_0 后并发请求 e_1 与 e_3，返回页面状态令牌且不请求 e_2 样式分片。"""
    fixture = json.loads((Path(__file__).parents[1] / "fixtures/chapter.json").read_text())
    parts = fixture["parts"]
    clock = iter(range(100, 120))
    monkeypatch.setattr("weread_cli.weread.web_reader.time", lambda: next(clock))
    requested_paths: list[str] = []
    sent_fields: list[dict[str, object]] = []
    in_flight: set[str] = set()
    both_started = asyncio.Event()

    async def respond(request: httpx.Request) -> httpx.Response:
        """协调 e_1 与 e_3 必须同时在途才放行，验证并发拉取而非串行等待。"""
        requested_paths.append(request.url.path)
        if request.method == "GET":
            state = {
                "reader": {
                    "psvts": "token-ep1",
                    "bookInfo": {"bookId": "1"},
                    "currentChapter": {"chapterUid": 2},
                }
            }
            return httpx.Response(
                200, text=f"<script>window.__INITIAL_STATE__={json.dumps(state)};</script>"
            )
        endpoint = request.url.path.rsplit("/", 1)[1]
        assert endpoint != "e_2"
        sent_fields.append(json.loads(request.content))
        if endpoint in ("e_1", "e_3"):
            in_flight.add(endpoint)
            if in_flight == {"e_1", "e_3"}:
                both_started.set()
            await asyncio.wait_for(both_started.wait(), timeout=1.0)
        return httpx.Response(200, text=str(parts[("e_0", "e_1", "e_3").index(endpoint)]))

    async with httpx.AsyncClient(
        base_url="https://weread.qq.com", transport=httpx.MockTransport(respond)
    ) as client:
        source, format_name, psvts = await fetch_chapter_with_page_state(client, "1", "2")
    assert source == fixture["source"]
    assert format_name == "epub"
    assert psvts.psvts == "token-ep1"
    assert {fields["ct"] for fields in sent_fields} == {101, 102, 103}
    assert {fields["pc"] for fields in sent_fields} == {psvts.pclts}
    assert sum(path.startswith("/web/reader/") for path in requested_paths) == 1
    assert not any(path.endswith("/e_2") for path in requested_paths)

    # 单独调用 fetch_chapter 保持 (source, format_name) 返回契约且不请求 e_2。
    requested_paths.clear()
    in_flight.clear()
    both_started.clear()
    async with httpx.AsyncClient(
        base_url="https://weread.qq.com", transport=httpx.MockTransport(respond)
    ) as client:
        plain_source, plain_format = await fetch_chapter(client, "1", "2")
    assert (plain_source, plain_format) == (fixture["source"], "epub")
    assert not any(path.endswith("/e_2") for path in requested_paths)


async def test_fetch_stylesheet_reuses_psvts_and_falls_back_on_stale_token() -> None:
    """传入有效 psvts 时直取 e_2 省去阅读页请求；令牌异常时自动重取阅读页，会话过期则直接上抛。"""
    style = json.loads(
        (Path(__file__).parents[1] / "fixtures/hidden-heading-style.json").read_text()
    )
    requested: list[tuple[str, str]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """按 ps 模拟有效令牌直出、陈旧令牌拒绝与会话过期。"""
        requested.append((request.method, request.url.path))
        if request.method == "GET":
            state = {
                "reader": {
                    "psvts": "refreshed-ps",
                    "bookInfo": {"bookId": "1"},
                    "currentChapter": {"chapterUid": 2},
                }
            }
            return httpx.Response(
                200, text=f"<script>window.__INITIAL_STATE__={json.dumps(state)};</script>"
            )
        data = json.loads(request.content)
        if data["ps"] == "expired-session-ps":
            return httpx.Response(200, json={"errCode": -2012})
        if data["ps"] == "stale-ps":
            return httpx.Response(200, json={"errCode": -1})
        assert data["ps"] in ("valid-ps", "refreshed-ps")
        return httpx.Response(200, text=style["part"])

    async with httpx.AsyncClient(
        base_url="https://weread.qq.com", transport=httpx.MockTransport(respond)
    ) as client:
        css = await fetch_stylesheet(
            client, "1", "2", page_state=ChapterPageState.from_token("valid-ps")
        )
        assert css == style["source"]
        assert requested == [("POST", "/web/book/chapter/e_2")]

        requested.clear()
        recovered = await fetch_stylesheet(
            client, "1", "2", page_state=ChapterPageState.from_token("stale-ps")
        )
        assert recovered == style["source"]
        assert requested[0] == ("POST", "/web/book/chapter/e_2")
        assert requested[1][0] == "GET" and requested[1][1].startswith("/web/reader/")
        assert requested[2] == ("POST", "/web/book/chapter/e_2")

        requested.clear()
        with pytest.raises(WebSessionExpired):
            await fetch_stylesheet(
                client, "1", "2", page_state=ChapterPageState.from_token("expired-session-ps")
            )
        assert requested == [("POST", "/web/book/chapter/e_2")]


@pytest.mark.parametrize(
    "status,body",
    [(403, "denied"), (503, "unavailable"), (200, "{"), (200, "bad-fragment")],
)
async def test_stylesheet_other_failures_do_not_refresh_page(status: int, body: str) -> None:
    """status 和 body 模拟非旧页面状态故障，只允许发出一次样式请求。"""
    requests: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """记录 request，阅读页刷新会使断言失败。"""
        requests.append(request.url.path)
        return httpx.Response(status, text=body)

    async with httpx.AsyncClient(
        base_url="https://weread.qq.com", transport=httpx.MockTransport(respond)
    ) as client:
        with pytest.raises(ContentError):
            await fetch_stylesheet(
                client, "1", "2", page_state=ChapterPageState.from_token("cached")
            )
    assert requests == ["/web/book/chapter/e_2"]
