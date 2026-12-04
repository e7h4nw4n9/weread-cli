"""在 HTTP、文件、终端及 Keychain 边界验证阅读实验的跨章恢复和保留流程。"""

import builtins
import json
import runpy
from pathlib import Path
from typing import Any

import httpx
import pytest
from keyring.backends.macOS import Keyring

from weread_cli.account.credentials import Credentials
from weread_cli.core.models import Book, Chapter, ChapterDocument
from weread_cli.weread.chapter_protocol import encode_id
from weread_cli.weread.client import create_web_client
from weread_cli.weread.write_client import WriteClient
from weread_cli.weread.write_protocol import WriteContext


def probe_namespace(monkeypatch: pytest.MonkeyPatch, directory: Path) -> dict[str, Any]:
    """加载公开验证入口，monkeypatch/directory 只隔离脚本导入路径及诊断目录。"""
    scripts = Path(__file__).parents[2] / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    namespace = runpy.run_path(str(scripts / "verify_cloud_reading.py"))
    monkeypatch.setitem(namespace["verify"].__globals__, "ROOT", directory)
    monkeypatch.setitem(namespace["save_report"].__globals__, "ROOT", directory)
    return namespace


@pytest.mark.parametrize(
    "change_stage", ["none", "before_restore", "before_observe", "historical_target", "unconfirmed"]
)
async def test_cross_chapter_restore_uses_original_page_context_and_respects_new_progress(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    change_stage: str,
) -> None:
    """change_stage 指定外部变化时机；系统参数隔离诊断，HTTP 只接受准确的原章恢复。"""
    monkeypatch.setattr("time.time", lambda: 1700000000.75)
    namespace = probe_namespace(monkeypatch, tmp_path)
    original = {"chapterUid": 2, "chapterOffset": 12, "progress": 3}
    expected = {"chapterUid": 3, "chapterOffset": 40, "progress": 3, "updateTime": 101}
    current = expected.copy()
    if change_stage in ("before_restore", "before_observe"):
        current.update(chapterUid=4, updateTime=102)
    elif change_stage == "historical_target":
        current.update(chapterOffset=30, updateTime=102)
    writes: list[dict[str, object]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """只允许读进度/统计、读取原章上下文，以及一次精确的无时长恢复。"""
        if request.url.path == "/api/agent/gateway":
            api = json.loads(request.content)["api_name"]
            if api == "/book/getprogress":
                return httpx.Response(200, json={"bookId": "1", "book": current})
            assert api == "/readdata/detail"
            return httpx.Response(200, json={"totalReadTime": 60})
        if request.method == "GET":
            assert request.url.path.endswith("k" + encode_id("2"))
            state = {
                "reader": {
                    "bookInfo": {"bookId": "1", "version": 7},
                    "currentChapter": {"chapterUid": 2, "chapterIdx": 1},
                    "psvts": "fresh-original-ps",
                    "pclts": 0,
                    "token": "",
                }
            }
            return httpx.Response(200, text="window.__INITIAL_STATE__=" + json.dumps(state))
        assert request.url.path == "/web/book/read"
        body = json.loads(request.content)
        assert body["c"] == encode_id("2") and body["ci"] == 1 and body["co"] == 12
        assert (
            body["ps"] == "fresh-original-ps"
            and body["pc"] == encode_id("1700000000")
            and "rt" not in body
        )
        writes.append(body)
        current.update(original, updateTime=200)
        return httpx.Response(200, json={"succ": 1})

    original_client = httpx.AsyncClient

    def client(**kwargs: Any) -> httpx.AsyncClient:
        """只替换外部 HTTP 的 transport，保持项目所有协议函数与协作者真实运行。"""
        kwargs["transport"] = httpx.MockTransport(respond)
        return original_client(**kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client)
    credentials = Credentials(vid="reader", api_key="test-key")
    context = WriteContext("1", "3", 2, 7, "test-ps", 0, "test-token")
    document = ChapterDocument(Book("reader", "1", "测试书"), Chapter("3", "正文"), "正文", "txt")
    book = namespace["ProbeBook"](credentials, context, document, original, httpx.Cookies())
    session: dict[str, Any] = {
        "account_id": "reader",
        "book_id": "1",
        "original": original,
        "last_position": expected,
        "restore_allowed": True,
    }
    if change_stage == "unconfirmed":
        session.pop("restore_allowed")
    report: dict[str, object] = {}
    async with create_web_client(credentials) as web:
        writer = WriteClient(web, context)
        if change_stage in ("before_restore", "before_observe", "unconfirmed"):
            if change_stage == "before_observe":
                await namespace["observe"](book, 40, session)
            with pytest.raises(ValueError, match=r"发生变化|读回"):
                await namespace["restore"](book, writer, session, report)
            assert not writes
        else:
            if change_stage == "historical_target":
                observed = await namespace["observe"](book, 40, session, allowed_offsets=(30,))
                assert observed["offset_matches"] is False and observed["restore_allowed"] is True
            await namespace["restore"](book, writer, session, report)
            assert len(writes) == 1 and session["restored"] is True


@pytest.mark.parametrize("answer", ["KEEP", ""])
async def test_old_attempt_is_archived_only_after_explicit_keep_without_cloud_requests(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    answer: str,
) -> None:
    """answer 为用户的保留决定；隔离系统边界，后续缺凭据停止，不得产生云端请求。"""
    namespace = probe_namespace(monkeypatch, tmp_path)
    session = {
        "account_id": "reader",
        "book_id": "1",
        "original": {"chapterUid": 2, "chapterOffset": 12},
        "last_position": {"chapterUid": 3, "chapterOffset": 40},
        "restored": False,
    }
    (tmp_path / "reading-probe-session.json").write_text(json.dumps(session))
    (tmp_path / "reading-probe-report.json").write_text(
        json.dumps({"position_only_write": {"status": "unknown"}})
    )
    monkeypatch.setattr(builtins, "input", lambda _: answer)
    monkeypatch.setattr(Keyring, "get_password", lambda *args: None)
    if answer:
        with pytest.raises(ValueError, match="请先运行 weread"):
            await namespace["verify"](False)
        archives = list(tmp_path.glob("reading-probe-archive-*.json"))
        assert len(archives) == 1
        archived = json.loads(archives[0].read_text())
        assert archived["session"] == session
        active = json.loads((tmp_path / "reading-probe-session.json").read_text())
        assert active["closed_without_restore"] is True and active["restored"] is False
    else:
        await namespace["verify"](False)
        assert not list(tmp_path.glob("reading-probe-archive-*.json"))
        assert json.loads((tmp_path / "reading-probe-session.json").read_text()) == session
