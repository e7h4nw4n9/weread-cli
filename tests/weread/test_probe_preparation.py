"""通过实际只读准备流程复现上下文字段误拒绝，仅替换 HTTP、Keychain 和终端输入。"""

import builtins
import json
import runpy
from pathlib import Path
from typing import Any

import httpx
import pytest
from keyring.backends.macOS import Keyring

from weread_cli.account.credentials import Credentials
from weread_cli.weread.chapter_protocol import encode_id
from weread_cli.weread.client import create_web_client


@pytest.mark.parametrize("pc", [0, 1700000000, "page-pc", None])
@pytest.mark.parametrize("page_token", ["page-token", ""])
@pytest.mark.parametrize("timing", [False, True])
@pytest.mark.parametrize("select_chapter", [False, True])
async def test_book_preparation_preserves_native_page_context(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    pc: int | str | None,
    page_token: str,
    timing: bool,
    select_chapter: bool,
) -> None:
    """pc 为服务端初态；客户端按本机秒数初始化，其他参数隔离系统边界。"""
    monkeypatch.setattr("time.time", lambda: 1700000000.75)
    fixture = json.loads((Path(__file__).parents[1] / "fixtures/chapter.json").read_text())
    state = {
        "reader": {
            "bookInfo": {"bookId": "1", "version": 7},
            "currentChapter": {"chapterUid": 2, "chapterIdx": 1},
            "psvts": "page-ps",
            "pclts": pc,
            "token": page_token,
        }
    }
    renewed = False

    def respond(request: httpx.Request) -> httpx.Response:
        """只接受只读和正常会话续期端点，不接受阅读位置、时长或批注写入。"""
        nonlocal renewed
        path = request.url.path
        if path == "/web/login/renewal":
            assert request.method == "POST"
            assert json.loads(request.content) == {"rq": "%2Fweb%2Fbook%2FaddBookmark", "ql": False}
            renewed = True
            return httpx.Response(
                200,
                json={"succ": 1},
                headers={
                    "Set-Cookie": "wr_skey=renewed-session; Domain=.weread.qq.com; Path=/; Secure"
                },
            )
        if path == "/api/skills/apikeyGet":
            if renewed:
                assert "wr_skey=renewed-session" in request.headers["cookie"]
            return httpx.Response(200, json={"apikey": "test-key"})
        if path == "/api/agent/gateway":
            api = json.loads(request.content)["api_name"]
            if api == "/shelf/sync":
                return httpx.Response(200, json={"books": [{"bookId": "1", "title": "测试书"}]})
            if api == "/book/getprogress":
                return httpx.Response(
                    200, json={"bookId": "1", "book": {"chapterUid": 2, "chapterOffset": 12}}
                )
            assert api == "/book/chapterinfo"
            return httpx.Response(
                200,
                json={
                    "chapters": [
                        {"chapterUid": 2, "title": "版权信息"},
                        {"chapterUid": 3, "title": "正文"},
                    ]
                },
            )
        if path.startswith("/web/reader/"):
            uid = 3 if path.endswith("k" + encode_id("3")) else 2
            current = {
                **state["reader"],
                "currentChapter": {"chapterUid": uid, "chapterIdx": uid - 1},
            }
            return httpx.Response(
                200,
                text="<script>window.__INITIAL_STATE__="
                + json.dumps({"reader": current})
                + ";</script>",
            )
        if path == "/web/getConfig":
            assert timing and not page_token
            return httpx.Response(200, json={"token": "config-token"})
        assert path.startswith("/web/book/chapter/")
        endpoint = path.rsplit("/", 1)[1]
        assert endpoint in ("e_0", "e_1", "e_3")
        return httpx.Response(200, text=fixture["parts"][("e_0", "e_1", "e_3").index(endpoint)])

    original_client = httpx.AsyncClient

    def client(**kwargs: Any) -> httpx.AsyncClient:
        """在实际 HTTP 构造边界注入服务，不替换项目内部协作者。"""
        kwargs["transport"] = httpx.MockTransport(respond)
        return original_client(**kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client)
    monkeypatch.setattr(
        Keyring,
        "get_password",
        lambda *args: json.dumps(
            {"vid": "reader", "skey": "synthetic-session", "api_key": "test-key"}
        ),
    )
    answers = iter(["1", "2"] if select_chapter else ["1"])
    monkeypatch.setattr(builtins, "input", lambda _: next(answers))
    namespace = runpy.run_path(str(Path(__file__).parents[2] / "scripts/cloud_probe.py"))
    namespace["choose_book"].__globals__["ROOT"] = tmp_path
    book = await namespace["choose_book"](
        require_timing_token=timing, select_chapter=select_chapter
    )
    assert book.context.chapter_uid == ("3" if select_chapter else "2")
    assert book.original["chapterUid"] == 2
    assert book.context.pclts == encode_id("1700000000")
    assert book.context.psvts == "page-ps"
    assert book.context.token == ("config-token" if timing and not page_token else page_token)
    async with book.web_client() as prepared_client:
        # 从准备流程返回后重新建连接，仍必须保持服务端发放的实际 Cookie。
        await prepared_client.get("/api/skills/apikeyGet", params={"only_show": "1"})
    assert renewed
    diagnostic = (tmp_path / "context-preflight-report.json").read_text()
    assert all(
        secret not in diagnostic
        for secret in ("synthetic-session", "page-token", "config-token", "renewed-session")
    )


async def test_rejected_renewal_stops_before_business_requests(tmp_path: Path) -> None:
    """tmp_path 隔离诊断；续期被拒绝时不重试，也不开始批注或位置写入。"""
    paths: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """服务只允许一次正常续期请求。"""
        paths.append(request.url.path)
        assert request.url.path == "/web/login/renewal"
        return httpx.Response(200, json={"errCode": -2012})

    namespace = runpy.run_path(str(Path(__file__).parents[2] / "scripts/cloud_probe.py"))
    namespace["renew_for_probe"].__globals__["ROOT"] = tmp_path
    async with create_web_client(Credentials(), httpx.MockTransport(respond)) as client:
        with pytest.raises(ValueError, match="会话续期未确认"):
            await namespace["renew_for_probe"](client, Credentials(), "/web/book/addBookmark", {})
    assert paths == ["/web/login/renewal"]
    report = json.loads((tmp_path / "context-preflight-report.json").read_text())
    assert report["renewal"]["error_code"] == -2012
