"""通过 Textual Pilot 与 FakeRenderWorker 验证本地整体配置、单书覆写与 Shift+R 端到端冒烟。"""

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
from textual.app import App
from textual.pilot import Pilot
from textual.widgets import ListView, Static
from textual_image.renderable.tgp import Image as TGPRenderable

from weread_cli.account.account import AccountService
from weread_cli.account.credentials import Credentials, CredentialStore
from weread_cli.core.config import DEFAULT_FONT_FAMILY, AppConfig, ReaderConfig
from weread_cli.core.models import Book, Chapter, ChapterDocument
from weread_cli.rendering.render_spec import DynamicLayout
from weread_cli.storage.progress import ProgressStore
from weread_cli.terminal import terminal
from weread_cli.terminal.terminal import TerminalCapabilities
from weread_cli.ui.annotation_modal import AnnotationModal
from weread_cli.ui.app import WereadApp
from weread_cli.ui.graphics_screen import (
    GraphicsRenderOptions,
    GraphicsScreen,
    GraphicsSessionOptions,
)
from weread_cli.ui.keybindings import build_help_sections
from weread_cli.ui.library import LibraryScreen
from weread_cli.weread.chapter_protocol import encode_id
from weread_cli.weread.provider import WereadProvider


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
    """端到端验证单书覆写优先于本地整体配置，且静态边距与正文字体透传至分页载荷。"""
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
            font_family=DEFAULT_FONT_FAMILY,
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
        assert screen_a.rendered_layout == DynamicLayout(1.2, 1.8, 0.6)
        paginate_a = next(job for job in reversed(worker.jobs) if job["action"] == "paginate")
        assert paginate_a["margin_y"] == 36
        assert paginate_a["margin_x"] == 48
        assert paginate_a["font_family"] == DEFAULT_FONT_FAMILY

        # 退回书架，打开乙书（有单书覆写）：单书覆写优先于本地整体配置，静态边距/字体仍取整体配置。
        await pilot.press("escape")
        await wait_for_library(app, pilot, timeout=5.0)
        await pilot.press("j")
        await pilot.press("enter")
        screen_b = await _wait_for_page(app, pilot)
        assert screen_b.rendered_layout == DynamicLayout(1.5, 2.0, 0.4)
        paginate_b = next(job for job in reversed(worker.jobs) if job["action"] == "paginate")
        assert paginate_b["margin_y"] == 36
        assert paginate_b["margin_x"] == 48
        assert paginate_b["font_family"] == DEFAULT_FONT_FAMILY


async def test_shortcut_adjust_debounced_persist_reopen_and_shift_r_reset_smoke(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """端到端冒烟：快捷键防抖重排落盘、离书重进保留、Shift+R 还原保位且不改阅读时间。"""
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
        assert store.book_layout("reader", "1") is None

        # 翻一页形成本地阅读记录，后续核对 Shift+R 还原不改写阅读更新时间与阅读锚点。
        await pilot.press("l")
        screen = await _wait_for_page(app, pilot)
        progress_before = store.load("reader", "1")
        anchor_before = screen.reading_anchor

        # 连续快捷键调节经防抖重排成功后写入单书覆写。
        await pilot.press("+")
        await pilot.press("shift+up")
        await wait_for_render_settled(screen, pilot)
        saved = store.book_layout("reader", "1")
        assert saved is not None
        assert (saved.font_scale, saved.line_height, saved.letter_spacing_scale) == (1.3, 2.0, 0.6)

        # 离书重进仍保留单书排版覆写。
        await pilot.press("escape")
        await wait_for_library(app, pilot, timeout=5.0)
        await pilot.press("enter")
        reopened = await _wait_for_page(app, pilot)
        assert reopened.rendered_layout == DynamicLayout(1.3, 2.0, 0.6)
        assert reopened.reading_anchor == anchor_before

        # Shift+R 还原为本地整体配置、删除覆写行、保持阅读锚点且不改写阅读更新时间。
        notices.clear()
        await pilot.press("R")
        await wait_for_render_settled(reopened, pilot)
        assert reopened.rendered_layout == DynamicLayout(1.2, 1.8, 0.6)
        assert store.book_layout("reader", "1") is None
        assert reopened.reading_anchor == anchor_before
        assert store.load("reader", "1") == progress_before
        assert any("已还原为默认排版配置" in msg for msg in notices)

        # 已默认时再按 Shift+R：不触发多余 paginate 并提示当前已是默认配置。
        notices.clear()
        paginate_count_before = sum(1 for job in worker.jobs if job["action"] == "paginate")
        await pilot.press("R")
        await wait_until(
            pilot,
            lambda: any("当前已是默认排版配置" in msg for msg in notices),
            description="等待已默认排版提示通知",
        )
        await wait_for_workers(app, 5.0)
        assert not reopened.rendering and not reopened._pipeline_busy and reopened.pending is None
        paginate_count_after = sum(1 for job in worker.jobs if job["action"] == "paginate")
        assert paginate_count_after == paginate_count_before


async def test_annotation_mode_blocks_shift_r_and_popup_modal_renders_raw_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """注释选取模式下 R 不误触发排版还原，且可交互注释弹窗原样渲染注释文本。"""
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
    note_text = "原始注释正文 [含方括号]"
    source = (
        f'<p>正文内容。<a href="#hidden-note"><sup>[1]</sup></a>后续正文。</p>'
        f'<aside id="hidden-note" style="display: none;">{note_text}</aside>'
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
            render=GraphicsRenderOptions(worker=FakeRenderWorker()),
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
        await pilot.press("R")
        await wait_for_workers(cast(WereadApp, app), 5.0)
        await wait_for_render_settled(screen, pilot)
        assert screen.font_scale == 1.3
        assert store.book_layout("reader", "1") is not None

        # 选中弹窗注释：弹窗原样呈现原始注释文本，不受阅读排版状态机影响。
        await pilot.press("1")
        await wait_until(
            pilot,
            lambda: isinstance(app.screen, AnnotationModal),
            description="打开可交互注释弹窗",
        )
        assert isinstance(app.screen, AnnotationModal)
        modal_text = str(app.screen.query_one("#annotation-content", Static).render())
        assert note_text in modal_text


async def test_book_layout_load_error_notice_shows_once_for_standalone_and_reader_hosted_screens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """读取单书覆写遇存储异常时，独立 GraphicsScreen 与 ReaderScreen 宿主链路均只展示一次降级告警。"""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(terminal, "Image", TGPRenderable)

    def fail_load(*_args: object, **_kwargs: object) -> object:
        raise sqlite3.OperationalError("database is locked")

    # 场景一：独立构造 GraphicsScreen（无 ReaderScreen 宿主）挂载时展示一次降级告警。
    account = AccountService(
        CredentialStore(), transport=httpx.MockTransport(lambda _req: httpx.Response(200, json={}))
    )
    provider = WereadProvider(
        Credentials(vid="reader", skey="session"), account.transport, tmp_path / "standalone"
    )
    standalone_store = ProgressStore(tmp_path / "standalone.sqlite3")
    monkeypatch.setattr(standalone_store, "book_layout", fail_load)
    document = ChapterDocument(
        Book("reader", "1", "独立书"), Chapter("2", "第一章"), "<p>独立阅读正文。</p>", "epub"
    )
    standalone_notices: list[tuple[str, str]] = []
    app = App[None]()
    original_notify = app.notify

    def capture_standalone(message: str, **kwargs: Any) -> None:
        standalone_notices.append((message, str(kwargs.get("severity", "information"))))
        original_notify(message, **kwargs)

    monkeypatch.setattr(app, "notify", capture_standalone)
    async with app.run_test(size=(90, 26)) as pilot:
        screen = GraphicsScreen(
            provider,
            document,
            TerminalCapabilities(8, 16, True),
            session=GraphicsSessionOptions(
                progress=standalone_store,
                reader_config=ReaderConfig(font_scale=1.2, line_height=1.8),
            ),
            render=GraphicsRenderOptions(worker=FakeRenderWorker()),
        )
        await app.push_screen(screen)
        await wait_for_render_settled(screen, pilot)
        assert screen.rendered_layout == DynamicLayout(1.2, 1.8)
        load_warnings = [
            item for item in standalone_notices if "读取失败" in item[0] and item[1] == "warning"
        ]
        assert len(load_warnings) == 1

    # 场景二：ReaderScreen 宿主链路打开 GraphicsScreen，同一降级告警只展示一次不重复弹出。
    hosted_store = ProgressStore(tmp_path / "hosted.sqlite3")
    monkeypatch.setattr(hosted_store, "book_layout", fail_load)
    hosted_notices: list[tuple[str, str]] = []
    async with _configured_app(
        tmp_path / "hosted_home",
        monkeypatch,
        config=AppConfig(reader=ReaderConfig(font_scale=1.2, line_height=1.8)),
        store=hosted_store,
    ) as (hosted_app, pilot, _store, _worker):
        original_hosted_notify = hosted_app.notify

        def capture_hosted(message: str, **kwargs: Any) -> None:
            hosted_notices.append((message, str(kwargs.get("severity", "information"))))
            original_hosted_notify(message, **kwargs)

        monkeypatch.setattr(hosted_app, "notify", capture_hosted)
        await pilot.press("enter")
        screen = await _wait_for_page(hosted_app, pilot)
        assert screen.rendered_layout == DynamicLayout(1.2, 1.8)
        hosted_warnings = [
            item for item in hosted_notices if "读取失败" in item[0] and item[1] == "warning"
        ]
        assert len(hosted_warnings) == 1
