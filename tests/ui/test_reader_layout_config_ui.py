"""通过 Textual Pilot 与 FakeRenderWorker 验证本地整体配置、单书排版覆写与 Shift+R 一键还原。"""

import json
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from support.fake_render_worker import FakeRenderWorker
from support.ui_harness import (
    wait_for_library,
    wait_for_render_settled,
    wait_for_workers,
    wait_until,
)
from support.ui_harness import (
    wait_for_page as _wait_for_page,
)
from textual.pilot import Pilot
from textual.widgets import ListView
from textual_image.renderable.tgp import Image as TGPRenderable

from weread_cli.account.account import AccountService
from weread_cli.account.credentials import Credentials, CredentialStore
from weread_cli.core.config import AppConfig, ReaderConfig
from weread_cli.rendering.graphics_render import RenderError
from weread_cli.rendering.render_spec import DynamicLayout
from weread_cli.storage.progress import ProgressStore
from weread_cli.terminal import terminal
from weread_cli.ui.app import WereadApp
from weread_cli.ui.graphics_screen import GraphicsScreen
from weread_cli.ui.keybindings import build_help_sections
from weread_cli.ui.library import LibraryScreen
from weread_cli.weread.chapter_protocol import encode_id


@asynccontextmanager
async def _configured_app(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    config: AppConfig | None = None,
    store: ProgressStore | None = None,
    worker: FakeRenderWorker | None = None,
) -> AsyncIterator[tuple[WereadApp, Pilot[None], ProgressStore, FakeRenderWorker]]:
    """构造带两本书的隔离测试应用，使用确定性 FakeRenderWorker 观察渲染载荷与持久化结果。"""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(terminal, "Image", TGPRenderable)
    fixture = json.loads((Path(__file__).parents[1] / "fixtures/chapter.json").read_text())
    book_ids = {encode_id(book_id): book_id for book_id in ("1", "2")}
    uids = {encode_id(str(uid)): uid for uid in (2, 3, 4)}

    async def respond(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/userInfo":
            return httpx.Response(200, json={})
        if path.startswith("/web/reader/"):
            book_part, chapter_part = path.rsplit("/", 1)[1].split("k", 1)
            book_id = book_ids[book_part]
            uid = uids[chapter_part]
            return httpx.Response(
                200,
                text="window.__INITIAL_STATE__="
                + json.dumps(
                    {
                        "reader": {
                            "psvts": "state",
                            "bookInfo": {"bookId": book_id},
                            "currentChapter": {"chapterUid": uid},
                        }
                    }
                ),
            )
        if path.startswith("/web/book/chapter/"):
            name = path.rsplit("/", 1)[1]
            if name == "e_2":
                return httpx.Response(200, json={})
            return httpx.Response(200, text=fixture["parts"][("e_0", "e_1", "e_3").index(name)])
        payload = json.loads(request.content)
        api = payload["api_name"]
        if api == "/shelf/sync":
            return httpx.Response(
                200,
                json={
                    "books": [
                        {"bookId": "1", "title": "甲书"},
                        {"bookId": "2", "title": "乙书"},
                    ]
                },
            )
        if api == "/book/chapterinfo":
            return httpx.Response(
                200,
                json={
                    "chapters": [
                        {"chapterUid": 2, "title": "第一部分", "level": 1},
                        {"chapterUid": 3, "title": "第一章", "level": 2},
                    ]
                },
            )
        if api == "/book/getprogress":
            return httpx.Response(200, json={"bookId": payload.get("bookId", "1"), "book": {}})
        return httpx.Response(200, json={})

    credentials = CredentialStore()
    credentials.save(Credentials(vid="reader", skey="session", api_key="wrk-test"))
    progress_store = store or ProgressStore(tmp_path / "progress.sqlite3")
    active_worker = worker or FakeRenderWorker()
    app = WereadApp(
        AccountService(credentials, httpx.MockTransport(respond)),
        progress_store,
        render_worker_factory=lambda: active_worker,
        config=config,
    )
    async with app.run_test(size=(100, 40)) as pilot:
        await wait_until(
            pilot,
            lambda: (
                isinstance(app.screen, LibraryScreen)
                and not app.screen.loading_books
                and app.screen.query_one("#books", ListView).display
            ),
            timeout=10.0,
            description="两本书书架完成初始加载",
        )
        yield app, pilot, progress_store, active_worker


def test_help_sections_include_shift_r_reset_layout() -> None:
    """帮助弹窗的图形阅读分组自动收录 R 还原默认排版。"""
    sections = build_help_sections(current_module="graphics")
    graphics_section = next(section for section in sections if section.module_id == "graphics")
    assert any(
        entry.key == "R" and "还原默认排版" in entry.description
        for entry in graphics_section.entries
    )


async def test_config_precedence_and_static_layout_passthrough(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证单书排版覆写 > 本地整体配置 > 内置默认，且静态边距与字体透传至渲染载荷。"""
    store = ProgressStore(tmp_path / "progress.sqlite3")
    store.save_book_layout(
        "reader",
        "2",
        font_scale=1.5,
        line_height=2.0,
        letter_spacing_scale=0.4,
    )
    config = AppConfig(
        reader=ReaderConfig(
            font_scale=1.2,
            line_height=1.8,
            letter_spacing_scale=0.6,
            margin_y=36,
            margin_x=48,
            font_family="'PingFang SC', sans-serif",
        )
    )
    async with _configured_app(tmp_path, monkeypatch, config=config, store=store) as (
        app,
        pilot,
        _store,
        worker,
    ):
        # 打开甲书（无单书覆写）：应使用本地整体配置。
        await pilot.press("enter")
        screen_a = await _wait_for_page(app, pilot)
        assert (screen_a.font_scale, screen_a.line_height, screen_a.letter_spacing_scale) == (
            1.2,
            1.8,
            0.6,
        )
        assert screen_a.rendered_layout == DynamicLayout(1.2, 1.8, 0.6)
        paginate_a = next(job for job in reversed(worker.jobs) if job["action"] == "paginate")
        assert paginate_a["margin_y"] == 36
        assert paginate_a["margin_x"] == 48
        assert paginate_a["font_family"] == "'PingFang SC', sans-serif"

        # 退回书架，打开乙书（有单书覆写）：单书覆写优先于本地整体配置，静态边距/字体仍取整体配置。
        await pilot.press("escape")
        await wait_for_library(app, pilot, timeout=5.0)
        await pilot.press("j")
        await pilot.press("enter")
        screen_b = await _wait_for_page(app, pilot)
        assert (screen_b.font_scale, screen_b.line_height, screen_b.letter_spacing_scale) == (
            1.5,
            2.0,
            0.4,
        )
        assert screen_b.rendered_layout == DynamicLayout(1.5, 2.0, 0.4)
        paginate_b = next(job for job in reversed(worker.jobs) if job["action"] == "paginate")
        assert paginate_b["margin_y"] == 36
        assert paginate_b["margin_x"] == 48
        assert paginate_b["font_family"] == "'PingFang SC', sans-serif"


async def test_adjust_layout_persists_after_render_and_auto_clears_when_back_to_global(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """调整排版在重排成功渲染后写入单书覆写，跨离书保留；手动调回整体配置时自动删除记录。"""
    config = AppConfig(
        reader=ReaderConfig(font_scale=1.2, line_height=1.8, letter_spacing_scale=0.6)
    )
    async with _configured_app(tmp_path, monkeypatch, config=config) as (
        app,
        pilot,
        store,
        _worker,
    ):
        await pilot.press("enter")
        screen = await _wait_for_page(app, pilot)
        assert store.book_layout("reader", "1") is None

        await pilot.press("+")
        await wait_for_render_settled(screen, pilot)
        saved = store.book_layout("reader", "1")
        assert saved is not None
        assert (saved.font_scale, saved.line_height, saved.letter_spacing_scale) == (1.3, 1.8, 0.6)

        # 离书重进仍保留单书覆写。
        await pilot.press("escape")
        await wait_for_library(app, pilot, timeout=5.0)
        await pilot.press("enter")
        reopened = await _wait_for_page(app, pilot)
        assert (reopened.font_scale, reopened.line_height, reopened.letter_spacing_scale) == (
            1.3,
            1.8,
            0.6,
        )

        # 手动调回与本地整体配置一致：自动清除单书覆写行。
        await pilot.press("-")
        await wait_for_render_settled(reopened, pilot)
        assert (reopened.font_scale, reopened.line_height, reopened.letter_spacing_scale) == (
            1.2,
            1.8,
            0.6,
        )
        assert store.book_layout("reader", "1") is None


async def test_failed_reflow_rolls_back_without_persisting_book_layout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """重排失败时回滚至已渲染排版设置且不写入单书持久化记录。"""
    should_fail = False

    def fail_next(job: dict[str, Any]) -> None:
        if should_fail and job.get("action") == "paginate":
            raise RenderError("模拟排版失败")

    worker = FakeRenderWorker(on_request=fail_next)
    config = AppConfig(reader=ReaderConfig(font_scale=1.2, line_height=1.8))
    async with _configured_app(tmp_path, monkeypatch, config=config, worker=worker) as (
        app,
        pilot,
        store,
        _worker,
    ):
        await pilot.press("enter")
        screen = await _wait_for_page(app, pilot)
        should_fail = True

        await pilot.press("+")
        await wait_for_render_settled(screen, pilot)
        assert (screen.font_scale, screen.line_height, screen.letter_spacing_scale) == (
            1.2,
            1.8,
            1.0,
        )
        assert store.book_layout("reader", "1") is None


async def test_shift_r_resets_layout_clears_override_and_preserves_reading_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Shift+R 还原为本地整体配置、删除单书覆写、保持锚点且不改阅读更新时间；已默认时不重排。"""
    notices: list[str] = []
    config = AppConfig(
        reader=ReaderConfig(font_scale=1.2, line_height=1.8, letter_spacing_scale=0.6)
    )
    async with _configured_app(tmp_path, monkeypatch, config=config) as (
        app,
        pilot,
        store,
        worker,
    ):
        original_notify = app.notify

        def capture_notify(message: str, **kwargs: Any) -> None:
            notices.append(message)
            original_notify(message, **kwargs)

        monkeypatch.setattr(app, "notify", capture_notify)

        await pilot.press("enter")
        screen = await _wait_for_page(app, pilot)
        # 翻一页以形成明确的本地阅读记录，便于核对阅读更新时间不被还原改写。
        await pilot.press("l")
        screen = await _wait_for_page(app, pilot)
        progress_before = store.load("reader", "1")
        anchor_before = screen.reading_anchor

        await pilot.press("+")
        await pilot.press("shift+up")
        await wait_for_render_settled(screen, pilot)
        assert store.book_layout("reader", "1") is not None
        assert (screen.font_scale, screen.line_height) == (1.3, 2.0)

        notices.clear()
        await pilot.press("R")
        await wait_for_render_settled(screen, pilot)

        assert (screen.font_scale, screen.line_height, screen.letter_spacing_scale) == (
            1.2,
            1.8,
            0.6,
        )
        assert store.book_layout("reader", "1") is None
        assert screen.reading_anchor == anchor_before
        assert store.load("reader", "1") == progress_before
        assert any("已还原为默认排版配置" in msg for msg in notices)

        # 再次按 Shift+R：已与整体配置一致且无覆写，不触发多余 paginate 并给出提示。
        notices.clear()
        paginate_count_before = sum(1 for job in worker.jobs if job["action"] == "paginate")
        await pilot.press("R")
        await wait_until(
            pilot,
            lambda: any("当前已是默认排版配置" in msg for msg in notices),
            description="等待已默认排版提示通知",
        )
        await wait_for_workers(app, 5.0)
        assert not screen.rendering and not screen._pipeline_busy and screen.pending is None
        paginate_count_after = sum(1 for job in worker.jobs if job["action"] == "paginate")
        assert paginate_count_after == paginate_count_before
        assert any("当前已是默认排版配置" in msg for msg in notices)


async def test_sqlite_error_during_book_layout_save_degrades_without_interrupting_reading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """单书排版落盘遭遇 SQLite 锁冲突时仅提示并降级，不中断当前阅读。"""
    notices: list[str] = []
    async with _configured_app(tmp_path, monkeypatch) as (app, pilot, store, _worker):
        original_notify = app.notify

        def capture_notify(message: str, **kwargs: Any) -> None:
            notices.append(message)
            original_notify(message, **kwargs)

        monkeypatch.setattr(app, "notify", capture_notify)

        await pilot.press("enter")
        screen = await _wait_for_page(app, pilot)

        def fail_save(*_args: Any, **_kwargs: Any) -> Any:
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(store, "save_book_layout", fail_save)

        await pilot.press("+")
        await wait_for_render_settled(screen, pilot)

        assert screen.font_scale == 1.1
        assert screen.rendered_layout.font_scale == 1.1
        assert any("排版保存失败" in msg for msg in notices)


async def test_first_render_failure_keeps_initial_config_settings_instead_of_hardcoded_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """章节首帧渲染失败时应回滚到本书初始配置而非硬编码的 (1.0, 1.6, 1.0)。"""

    def always_fail(job: dict[str, Any]) -> None:
        if job.get("action") == "paginate":
            raise RenderError("首帧模拟失败")

    worker = FakeRenderWorker(on_request=always_fail)
    config = AppConfig(
        reader=ReaderConfig(font_scale=1.3, line_height=1.9, letter_spacing_scale=0.6)
    )
    async with _configured_app(tmp_path, monkeypatch, config=config, worker=worker) as (
        app,
        pilot,
        _store,
        _worker,
    ):
        await pilot.press("enter")
        await wait_until(
            pilot,
            lambda: isinstance(app.screen, GraphicsScreen) and not app.screen.rendering,
            timeout=10.0,
            description="首帧渲染失败后保持在图形阅读页并结束渲染",
        )
        assert isinstance(app.screen, GraphicsScreen)
        assert (
            app.screen.font_scale,
            app.screen.line_height,
            app.screen.letter_spacing_scale,
        ) == (1.3, 1.9, 0.6)
        assert app.screen.rendered_layout == DynamicLayout(1.3, 1.9, 0.6)


async def test_shift_r_does_not_reset_layout_during_annotation_select_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """处于 c 注释选取模式时按下 R 不应误触发排版还原或清除单书覆写。"""
    from textual.app import App

    from weread_cli.core.models import Book, Chapter, ChapterDocument
    from weread_cli.terminal.terminal import TerminalCapabilities
    from weread_cli.ui.graphics_screen import GraphicsSessionOptions
    from weread_cli.weread.provider import WereadProvider

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(terminal, "Image", TGPRenderable)

    def respond(request: httpx.Request) -> httpx.Response:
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
        return httpx.Response(200, json={})

    account = AccountService(CredentialStore(), transport=httpx.MockTransport(respond))
    provider = WereadProvider(
        Credentials(vid="reader", skey="session"), account.transport, tmp_path
    )
    store = ProgressStore(tmp_path / "progress.sqlite3")
    source = (
        '<p>正文内容。<a href="#endnote-1"><sup>[1]</sup></a>后续正文。</p>'
        '<p id="endnote-1" style="break-before: page;">第一条尾注正文。</p>'
    )
    document = ChapterDocument(
        Book("reader", "1", "注释测试书"), Chapter("2", "第一章"), source, "epub"
    )
    app = App[None]()
    async with app.run_test(size=(90, 26)) as pilot:
        screen = GraphicsScreen(
            provider,
            document,
            TerminalCapabilities(8, 16, True),
            session=GraphicsSessionOptions(
                progress=store,
                reader_config=ReaderConfig(font_scale=1.2, line_height=1.8),
            ),
        )
        await app.push_screen(screen)
        await wait_for_render_settled(screen, pilot)
        await pilot.press("+")
        await wait_for_render_settled(screen, pilot)
        assert store.book_layout("reader", "1") is not None
        assert screen.font_scale == 1.3

        await pilot.press("c")
        await wait_until(
            pilot,
            lambda: screen.annotations.hint_active,
            description="进入注释选取模式",
        )
        assert screen.annotations.hint_active is True

        await pilot.press("R")
        await wait_for_workers(cast(WereadApp, app), 5.0)
        await wait_for_render_settled(screen, pilot)

        assert screen.font_scale == 1.3
        assert store.book_layout("reader", "1") is not None
