"""纯单元测试验证 select_resume 与 load_resume 的全部云端/本地续读与回退分支。"""

import json
from pathlib import Path

import httpx
import pytest

from weread_cli.account.credentials import Credentials
from weread_cli.core.models import Book, Chapter, ChapterDocument
from weread_cli.reading.reading_resume import load_resume, select_resume
from weread_cli.reading.source_positions import prepare_document
from weread_cli.storage.progress import ProgressStore
from weread_cli.weread.chapter_protocol import encode_id
from weread_cli.weread.provider import WereadProvider


def _make_resume_provider(
    path: Path,
    mode: str,
    cloud_time: float | None,
) -> tuple[WereadProvider, Book, list[Chapter], str]:
    """构造仅使用只读端点的续读场景 Provider，覆盖全部回退与选择模式。"""
    fixtures = Path(__file__).parents[1] / "fixtures"
    fixture = json.loads((fixtures / "chapter.json").read_text())
    chapters = [Chapter(str(uid), f"第 {uid} 章") for uid in (2, 3)]
    encoded = {encode_id(chapter.uid): chapter.uid for chapter in chapters}
    book = Book("reader", "1", "书")

    def respond(request: httpx.Request) -> httpx.Response:
        """按 mode 返回合法云端位置或触发断网/403/越界/缺章回退。"""
        url_path = request.url.path
        if url_path.startswith("/web/reader/"):
            uid = encoded[url_path.rsplit("k", 1)[1]]
            if uid == "3" and mode == "forbidden":
                return httpx.Response(403)
            state = {
                "reader": {
                    "psvts": "state",
                    "bookInfo": {"bookId": "1"},
                    "currentChapter": {"chapterUid": uid},
                }
            }
            return httpx.Response(
                200, text=f"<script>window.__INITIAL_STATE__={json.dumps(state)};</script>"
            )
        if url_path.startswith("/web/book/chapter/"):
            endpoint = url_path.rsplit("/", 1)[1]
            if endpoint == "e_2":
                return httpx.Response(200, json={})
            return httpx.Response(200, text=fixture["parts"][("e_0", "e_1", "e_3").index(endpoint)])
        assert url_path == "/api/agent/gateway"
        api = json.loads(request.content)["api_name"]
        if api == "/book/getprogress":
            if mode == "cloud-offline":
                raise httpx.ConnectError("offline", request=request)
            offset = fixture["source"].index("微信")
            if mode == "bad-offset":
                offset = 10000
            cloud_uid = 9 if mode == "missing-chapter" else 3
            return httpx.Response(
                200,
                json={
                    "bookId": "1",
                    "timestamp": 9999999999,
                    "book": {
                        "chapterUid": cloud_uid,
                        "chapterOffset": offset,
                        "updateTime": cloud_time,
                    },
                },
            )
        return httpx.Response(200, json={})

    provider = WereadProvider(
        Credentials(vid="reader", skey="session", api_key="wrk-test"),
        httpx.MockTransport(respond),
        cache_root=path / "cache",
    )
    return provider, book, chapters, str(fixture["source"])


@pytest.mark.parametrize(
    ("mode", "local_time", "cloud_time", "chapter_uid", "expected_source", "expected_time"),
    [
        ("cloud-new", 100.0, 150.0, "3", "cloud", 150.0),
        ("local-new", 200.0, 150.0, "2", "local", 200.0),
        ("equal", 150.0, 150.0, "2", "local", 150.0),
        ("missing-time", 100.0, None, "2", "local", 100.0),
        ("cloud-offline", 100.0, 150.0, "2", "local", 100.0),
        ("bad-offset", 100.0, 150.0, "2", "local", 100.0),
        ("forbidden", 100.0, 150.0, "2", "local", 100.0),
        ("missing-chapter", 100.0, 150.0, "2", "local", 100.0),
        ("only-cloud", None, 150.0, "3", "cloud", 150.0),
        ("unknown-only-cloud", None, None, "3", "cloud", None),
    ],
)
async def test_select_and_load_resume_covers_all_selection_and_fallback_modes(
    tmp_path: Path,
    mode: str,
    local_time: float | None,
    cloud_time: float | None,
    chapter_uid: str,
    expected_source: str,
    expected_time: float | None,
) -> None:
    """在纯单测层全量覆盖云端胜出、本地胜出、时间缺失、断网、越界、403 与缺章回退。"""
    provider, book, chapters, source = _make_resume_provider(tmp_path, mode, cloud_time)
    store = ProgressStore(tmp_path / "progress.sqlite3")
    if local_time is not None:
        local_anchor = prepare_document(source).anchor_from_source(source.index("你好"))
        store.save(
            ChapterDocument(book, chapters[0], source, "epub"), local_anchor, updated_at=local_time
        )

    plan = await select_resume(provider, store, book)
    assert plan is not None
    document, point, final_plan = await load_resume(provider, book, chapters, plan)
    assert document.chapter.uid == chapter_uid
    assert point.source == expected_source
    assert point.updated_at == expected_time
    assert ("云端" if expected_source == "cloud" else "本地") in final_plan.notice
    await provider.aclose()


def test_resume_plan_local_fallback_triggers_at_most_once() -> None:
    """云端渲染定位失败（如隐藏标题不可见）回退至本地后，不再循环二次回退。"""
    from weread_cli.reading.reading_resume import ResumePlan
    from weread_cli.sync.models import CloudProgress, ReadingProgress

    source = json.loads((Path(__file__).parents[1] / "fixtures/chapter.json").read_text())["source"]
    anchor = prepare_document(source).anchor_from_source(source.index("你好"))
    local = ReadingProgress("reader", "1", "2", anchor, 100.0)
    cloud = CloudProgress("reader", "1", "3", 10, 150.0)
    plan = ResumePlan(cloud, local, "采用云端阅读位置。")

    fallback = plan.local_fallback("目标文本不可见。")
    assert fallback is not None
    assert fallback.position == local
    assert "目标文本不可见" in fallback.notice and "本地" in fallback.notice
    assert fallback.local_fallback("再次失败") is None
