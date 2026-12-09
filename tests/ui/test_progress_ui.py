"""用真实界面、SQLite 和原生书页验证重启恢复。"""

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from textual.app import App
from textual.pilot import Pilot
from textual_image.renderable.tgp import Image as TGPRenderable

from weread_cli.account.account import AccountService
from weread_cli.account.credentials import Credentials, CredentialStore
from weread_cli.core.models import Book, Chapter, ChapterDocument
from weread_cli.reading.source_positions import prepare_document
from weread_cli.storage.progress import ProgressStore
from weread_cli.terminal import terminal
from weread_cli.terminal.terminal import TerminalCapabilities
from weread_cli.ui.app import WereadApp
from weread_cli.ui.graphics_screen import GraphicsScreen, GraphicsSessionOptions
from weread_cli.weread.chapter_protocol import encode_id
from weread_cli.weread.provider import WereadProvider


def sample_document(account_id: str = "reader", source: str | None = None) -> ChapterDocument:
    """account_id 区分用户，source 可替换以验证正文版本变化。"""
    return ChapterDocument(
        Book(account_id, "1", "书"),
        Chapter("2", "章"),
        source if source is not None else "重复句中文 English 😀。" * 400,
        "txt",
    )


@asynccontextmanager
async def graphic_view(
    path: Path, document: ChapterDocument, store: ProgressStore, size: tuple[int, int] = (80, 30)
) -> AsyncIterator[tuple[App[None], Pilot[None], GraphicsScreen]]:
    """path 隔离缓存；document/store 为真实阅读输入，size 指定重启后的窗口。"""
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={}))
    provider = WereadProvider(
        Credentials(vid=document.book.account_id, skey="session"), transport, path / "resources"
    )
    app = App[None]()
    async with app.run_test(size=size) as pilot:
        screen = GraphicsScreen(
            provider,
            document,
            TerminalCapabilities(8, 16, True),
            session=GraphicsSessionOptions(progress=store),
        )
        await app.push_screen(screen)
        await pilot.pause()
        await asyncio.wait_for(app.workers.wait_for_complete(), 15)
        yield app, pilot, screen


async def test_restart_restores_character_with_new_layout_without_changing_read_time(
    tmp_path: Path,
) -> None:
    """tmp_path 保存数据库；退出前提交的字符在不同窗口重启后仍在显示页内。"""
    path = tmp_path / "progress.sqlite3"
    store = ProgressStore(path)
    document = sample_document()
    async with graphic_view(tmp_path, document, store) as (app, pilot, screen):
        await pilot.press("l", "l")
        await asyncio.wait_for(app.workers.wait_for_complete(), 15)
        saved = store.load("reader", "1")
        assert saved is not None
        assert saved.anchor == screen.reading_anchor
        await pilot.press("plus", "shift+up")
        await asyncio.wait_for(app.workers.wait_for_complete(), 15)
        assert store.load("reader", "1") == saved
        await pilot.press("escape")
    reopened = ProgressStore(path)
    async with graphic_view(tmp_path, document, reopened, (100, 40)) as (_, _, screen):
        assert screen.reading_anchor == saved.anchor
        assert screen.session.page_map is not None
        assert screen.session.page_map.locate(saved.anchor) == screen.current_page
        assert reopened.load("reader", "1") == saved


async def test_changed_content_keeps_old_record_until_user_reads_new_version(
    tmp_path: Path,
) -> None:
    """tmp_path 隔离真实数据库；版本失效时明确提示，不以章首覆盖旧位置。"""
    store = ProgressStore(tmp_path / "progress.sqlite3")
    old_document = sample_document()
    async with graphic_view(tmp_path, old_document, store) as (app, pilot, _):
        await pilot.press("l")
        await asyncio.wait_for(app.workers.wait_for_complete(), 15)
    old = store.load("reader", "1")
    assert old is not None
    changed = sample_document(source="新的正文变化。" * 500)
    async with graphic_view(tmp_path, changed, store) as (app, pilot, screen):
        assert "无法准确恢复" in screen.position_notice
        assert "旧记录已保留" in screen.position_notice
        assert screen.current_page == 0
        assert store.load("reader", "1") == old
        await pilot.press("plus")
        await asyncio.wait_for(app.workers.wait_for_complete(), 15)
        assert store.load("reader", "1") == old
        await pilot.press("l")
        await asyncio.wait_for(app.workers.wait_for_complete(), 15)
        latest = store.load("reader", "1")
        assert latest is not None and latest.anchor.revision == changed.revision
        assert store.load("reader", "1", "2", old_document.revision) == old


async def test_graphic_progress_is_isolated_between_accounts(tmp_path: Path) -> None:
    """tmp_path 共用数据库；同一本书的不同账号互不恢复或覆盖位置。"""
    store = ProgressStore(tmp_path / "progress.sqlite3")
    async with graphic_view(tmp_path, sample_document("alice"), store) as (app, pilot, _):
        await pilot.press("l", "l")
        await asyncio.wait_for(app.workers.wait_for_complete(), 15)
    alice = store.load("alice", "1")
    assert alice is not None and alice.anchor.text_offset > 0
    async with graphic_view(tmp_path, sample_document("bob"), store) as (_, _, screen):
        assert screen.current_page == 0
        assert store.load("alice", "1") == alice
        bob = store.load("bob", "1")
        assert bob is not None and bob.anchor.text_offset == 0


async def test_progress_is_committed_before_neighbour_render_finishes(
    tmp_path: Path,
) -> None:
    """tmp_path 隔离数据库；在渲染接缝延迟邻页预加载时，已显示位置仍须立即提交。"""
    from support.fake_render_worker import FakeRenderWorker

    path = tmp_path / "progress.sqlite3"
    store = ProgressStore(path)
    async with graphic_view(tmp_path, sample_document(), store) as (app, pilot, screen):
        assert isinstance(screen.render_worker, FakeRenderWorker)
        started = asyncio.Event()
        cancelled = asyncio.Event()

        async def slow_neighbour(job: dict[str, Any]) -> None:
            """仅暂停邻页栅格化预加载，验证已显示位置无需等待邻页即已提交。"""
            if job.get("action") == "rasterize":
                started.set()
                try:
                    await asyncio.Future[None]()
                except asyncio.CancelledError:
                    cancelled.set()
                    raise

        screen.render_worker.on_request = slow_neighbour
        app.simulate_key("l")
        await asyncio.wait_for(started.wait(), 2)
        assert screen.current_page == 1
        saved = ProgressStore(path).load("reader", "1")
        assert saved is not None and saved.anchor == screen.reading_anchor
        assert saved.anchor.text_offset > 0
        await pilot.press("escape")
        await pilot.pause()
        await asyncio.wait_for(app.workers.wait_for_complete(), 5)
        assert cancelled.is_set()
        assert screen.render_worker.pid is None
    assert ProgressStore(path).load("reader", "1") == saved


async def test_unmapped_character_reports_failure_and_preserves_saved_record(
    tmp_path: Path,
) -> None:
    """tmp_path 隔离数据库；同版正文的隐藏字符不应被当成准确恢复。"""
    source = '<p style="display:none">隐藏位置</p><p>可见的正文。</p>'
    document = ChapterDocument(Book("reader", "1", "书"), Chapter("2", "章"), source, "epub")
    anchor = prepare_document(source).anchor_from_source(source.index("隐藏"))
    store = ProgressStore(tmp_path / "progress.sqlite3")
    saved = store.save(document, anchor, updated_at=123)
    async with graphic_view(tmp_path, document, store) as (_, _, screen):
        assert "无法准确恢复" in screen.position_notice
        assert "旧记录已保留" in screen.position_notice
        assert store.load("reader", "1") == saved


async def test_selecting_book_resumes_saved_chapter_and_chapter_change_is_committed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """tmp_path 隔离数据库和缓存；monkeypatch 仅替换终端能力及用户数据根目录。"""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(terminal, "Image", TGPRenderable)
    fixture = json.loads((Path(__file__).parents[1] / "fixtures/chapter.json").read_text())
    chapters = [Chapter(str(uid), f"第 {uid} 章") for uid in (2, 3, 4)]
    encoded = {encode_id(chapter.uid): chapter.uid for chapter in chapters}

    def respond(request: httpx.Request) -> httpx.Response:
        """request 经过正式书架、正文校验和样式读取路径，数据均来自自造样本。"""
        if request.url.path.startswith("/web/reader/"):
            uid = encoded[request.url.path.rsplit("k", 1)[1]]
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
        if request.url.path == "/api/userInfo":
            return httpx.Response(200, json={"name": "读者"})
        if request.url.path.startswith("/web/book/chapter/"):
            endpoint = request.url.path.rsplit("/", 1)[1]
            if endpoint == "e_2":
                return httpx.Response(200, json={})
            return httpx.Response(200, text=fixture["parts"][("e_0", "e_1", "e_3").index(endpoint)])
        data = json.loads(request.content)
        if data["api_name"] == "/shelf/sync":
            return httpx.Response(200, json={"books": [{"bookId": "1", "title": "书"}]})
        if data["api_name"] == "/book/chapterinfo":
            return httpx.Response(
                200,
                json={
                    "chapters": [
                        {"chapterUid": chapter.uid, "title": chapter.title} for chapter in chapters
                    ]
                },
            )
        if data["api_name"] == "/book/getprogress":
            return httpx.Response(200, json={"bookId": "1", "book": {}})
        assert data["api_name"] == "/_list"
        return httpx.Response(200, json={})

    path = tmp_path / "progress.sqlite3"
    store = ProgressStore(path)
    document = ChapterDocument(Book("reader", "1", "书"), chapters[1], fixture["source"], "epub")
    anchor = prepare_document(document.source).anchor_from_source(document.source.index("微信"))
    saved = store.save(document, anchor, updated_at=123)
    credentials = CredentialStore()
    credentials.save(Credentials(vid="reader", skey="session", api_key="wrk-test"))
    account = AccountService(credentials, transport=httpx.MockTransport(respond))
    app = WereadApp(account=account, progress=store)
    async with app.run_test(size=(100, 40)) as pilot:
        await asyncio.wait_for(app.workers.wait_for_complete(), 5)
        await pilot.pause()
        await pilot.click("#books ListItem")

        async def wait_for_restored_page() -> GraphicsScreen:
            """从公开可见的书页判断自动恢复已经完成。"""
            while True:
                screen = app.screen
                if (
                    isinstance(screen, GraphicsScreen)
                    and screen.picture.image is not None
                    and not screen.rendering
                ):
                    return screen
                await pilot.pause(0.02)

        screen = await asyncio.wait_for(wait_for_restored_page(), 15)
        assert screen.document.chapter.uid == "3"
        assert screen.reading_anchor == anchor
        assert store.load("reader", "1") == saved
        await pilot.press("]")
        await asyncio.wait_for(app.workers.wait_for_complete(), 5)
        changed = store.load("reader", "1")
        assert changed is not None and changed.chapter_uid == "4"
        await pilot.press("g")
        await asyncio.wait_for(app.workers.wait_for_complete(), 5)
        assert store.load("reader", "1") == changed
    assert ProgressStore(path).load("reader", "1") == changed


async def test_legacy_raw_hash_progress_resumes_without_warning_and_rejects_out_of_bounds(
    tmp_path: Path,
) -> None:
    """升级后首次打开旧版原始字节哈希本地记录可无缝定位并规范化；片段越界仍明确提示并保留旧记录。"""
    from weread_cli.core.positions import ContentAnchor

    body = "".join(f"<p>第{index}段旧版锚点续读正文甲乙丙丁戊己庚辛。</p>" for index in range(120))
    source = (
        "<html><body>"
        '<img src="https://res.weread.qq.com/wrepub/CB_legacy_1.jpg" width="400"/>'
        f"{body}</body></html>"
    )
    document = ChapterDocument(Book("reader", "1", "书"), Chapter("2", "章"), source, "epub")
    prepared = prepare_document(source, "epub")
    assert prepared.legacy_revision != document.revision

    # 1. 合法旧版原始字节哈希锚点：无报错恢复至目标页并规范化 reading_anchor 与内存 saved_progress。
    target = prepared.anchor_from_source(source.index("第80段"))
    legacy_anchor = ContentAnchor(target.run_id, target.text_offset, prepared.legacy_revision)
    store = ProgressStore(tmp_path / "legacy-valid.sqlite3")
    saved = store.save(document, legacy_anchor, updated_at=500.0)

    async with graphic_view(tmp_path / "valid", document, store) as (_, _, screen):
        assert "无法准确恢复" not in screen.position_notice
        assert screen.reading_anchor == target
        assert screen.saved_progress is not None and screen.saved_progress.anchor == target
        assert screen.session.page_map is not None
        assert screen.session.page_map.locate(target) == screen.current_page
        assert screen.current_page > 0
        # 触发视口回退时，reading_anchor 仍保持规范化版本，不会退回未规范化旧锚点导致 PositionError。
        from weread_cli.ui.continuous_pages import ContinuousPages

        screen.on_continuous_pages_frame_changed(
            ContinuousPages.FrameChanged(
                screen.pages.requested_generation,
                screen.pages.view_version,
                screen.current_page,
                screen.pages.displayed_row,
                [],
                False,
                rolled_back=True,
            )
        )
        assert screen.reading_anchor == target
        assert screen.session.page_map.locate(screen.reading_anchor) == screen.current_page
        assert store.load("reader", "1") == saved

    # 2. 旧版哈希匹配但片段越界：明确提示无法准确恢复，退回章首并保留旧记录。
    oob_store = ProgressStore(tmp_path / "legacy-oob.sqlite3")
    oob_anchor = ContentAnchor(target.run_id, 99999, prepared.legacy_revision)
    oob_saved = oob_store.save(document, oob_anchor, updated_at=600.0)

    async with graphic_view(tmp_path / "oob", document, oob_store) as (_, _, screen):
        assert "无法准确恢复" in screen.position_notice
        assert "旧记录已保留" in screen.position_notice
        assert screen.current_page == 0
        assert oob_store.load("reader", "1") == oob_saved


async def test_force_refresh_preserves_position_with_rotated_image_and_legacy_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """强刷遇动态图片地址轮换以及恢复点携带旧版哈希时，均能准确留位且不误报正文变化。"""
    from weread_cli.core.positions import ContentAnchor
    from weread_cli.reading.reading_resume import ResumePoint
    from weread_cli.ui.reader import ReaderScreen

    monkeypatch.setattr(terminal, "Image", TGPRenderable)
    body = "".join(f"<p>第{index}段强刷定位测试甲乙丙丁戊己庚辛。</p>" for index in range(120))
    first_source = (
        "<html><body>"
        '<img src="https://res.weread.qq.com/wrepub/CB_refresh_old.jpg" width="600"/>'
        f"{body}</body></html>"
    )
    rotated_source = (
        "<html><body>"
        '<img src="https://res.weread.qq.com/wrepub/CB_refresh_rotated_new.jpg" data-ratio="1.5"/>'
        f"{body}</body></html>"
    )
    book = Book("reader", "1", "书")
    chapter = Chapter("2", "章")
    first_doc = ChapterDocument(book, chapter, first_source, "epub")
    rotated_doc = ChapterDocument(book, chapter, rotated_source, "epub")
    assert first_doc.revision == rotated_doc.revision

    loads = 0

    class RefreshStubProvider(WereadProvider):
        """首次返回旧图片地址正文，强刷返回图片地址已轮换的新正文。"""

        async def get_chapter(
            self,
            target_book: Book,
            target_chapter: Chapter,
            *,
            prefer_cache: bool = False,
        ) -> ChapterDocument:
            """按调用次数切换图片地址，模拟微信读书服务端动态图片轮换。"""
            nonlocal loads
            loads += 1
            return first_doc if loads == 1 else rotated_doc

        async def get_stylesheet(
            self, document: ChapterDocument, *, prefer_cache: bool = False
        ) -> str:
            """测试免去外网样式请求。"""
            return ""

    transport = httpx.MockTransport(lambda _: httpx.Response(200, json={}))
    account = AccountService(CredentialStore(), transport=transport)
    provider = RefreshStubProvider(
        Credentials(vid="reader", skey="session"), transport, tmp_path / "resources"
    )
    store = ProgressStore(tmp_path / "refresh.sqlite3")
    first_prepared = prepare_document(first_source, "epub")
    target = first_prepared.anchor_from_source(first_source.index("第70段"))
    legacy_recovery = ContentAnchor(
        target.run_id, target.text_offset, first_prepared.legacy_revision
    )

    app = App[None]()
    async with app.run_test(size=(80, 30)) as pilot:
        reader = ReaderScreen(provider, account, book, chapter, [chapter], progress=store)
        reader.recovery_point = ResumePoint(legacy_recovery, 700.0, "local", "")
        await app.push_screen(reader)

        async def wait_ready(expected_loads: int) -> GraphicsScreen:
            """等待目标次数的图形书页渲染稳定。"""
            while True:
                screen = app.screen
                if (
                    loads >= expected_loads
                    and isinstance(screen, GraphicsScreen)
                    and screen.picture.image is not None
                    and not screen.rendering
                ):
                    return screen
                await pilot.pause(0.02)

        first_screen = await asyncio.wait_for(wait_ready(1), 15)
        assert first_screen.reading_anchor == target
        assert first_screen.current_page > 0
        assert "无法准确恢复" not in first_screen.position_notice

        # 按 r 触发强刷，服务端返回轮换后的动态图片地址，书页应仍停留在原位置且使用新正文。
        first_screen.action_refresh_chapter()
        refreshed_screen = await asyncio.wait_for(wait_ready(2), 15)
        assert "CB_refresh_rotated_new.jpg" in refreshed_screen.document.source
        assert refreshed_screen.current_page == first_screen.current_page
        assert "无法准确恢复" not in refreshed_screen.position_notice
        await pilot.press("escape")
        await pilot.pause()
