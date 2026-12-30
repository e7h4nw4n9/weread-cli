"""在无头界面中验证真实图形页翻页与关闭清理。"""

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from textual import events
from textual._xterm_parser import XTermParser
from textual.app import App

from weread_cli.account.account import AccountService
from weread_cli.account.credentials import Credentials, CredentialStore
from weread_cli.core.models import Book, Chapter, ChapterDocument
from weread_cli.rendering.render_spec import DynamicLayout
from weread_cli.terminal.terminal import TerminalCapabilities
from weread_cli.ui.graphics_screen import GraphicsRenderOptions, GraphicsScreen
from weread_cli.weread.provider import WereadProvider


async def test_graphics_pages_can_turn_and_close(tmp_path: Path) -> None:
    """tmp_path 隔离缓存；使用真实 WeasyPrint/PDFium 子进程，不伪造书页。"""

    def respond(request: httpx.Request) -> httpx.Response:
        """原书无额外 CSS，request 只需获得当前章节状态。"""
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
        assert json.loads(request.content)["st"] == 1
        return httpx.Response(200, json={})

    account = AccountService(CredentialStore(), transport=httpx.MockTransport(respond))
    provider = WereadProvider(
        Credentials(vid="reader", skey="session"), account.transport, tmp_path
    )
    document = ChapterDocument(
        Book("reader", "1", "书"),
        Chapter("2", "章"),
        '<p>第一页 First</p><p style="break-before:page">第二页 Second</p>',
        "epub",
    )
    app = App[None]()
    async with app.run_test(size=(100, 40)) as pilot:
        screen = GraphicsScreen(provider, document, TerminalCapabilities(8, 16, True))
        await app.push_screen(screen)
        await pilot.pause()
        await asyncio.wait_for(app.workers.wait_for_complete(), timeout=15)
        assert screen.session.page_count == 2
        assert screen.picture.image is not None
        await pilot.press("l")
        await asyncio.wait_for(app.workers.wait_for_complete(), timeout=10)
        assert screen.current_page == 1
        directory = screen.session.directory
        await pilot.press("escape")
        assert screen.picture.image is None
        assert not directory.exists()


async def test_graphics_view_closes_during_in_flight_render(
    tmp_path: Path,
) -> None:
    """tmp_path 隔离会话；渲染在途按 Esc 关闭图形页须主动取消在途任务、关闭执行器并清理临时目录。"""
    from support.fake_render_worker import FakeRenderWorker

    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def slow_request(job: dict[str, Any]) -> None:
        """挂起首次分页任务，直到关闭书页触发在途取消。"""
        started.set()
        try:
            await asyncio.Future[None]()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    def respond(request: httpx.Request) -> httpx.Response:
        """原书无额外 CSS，request 返回最小章节状态。"""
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
    document = ChapterDocument(Book("reader", "1", "书"), Chapter("2", "章"), "<p>中文</p>", "epub")
    worker = FakeRenderWorker(on_request=slow_request)
    app = App[None]()
    async with app.run_test(size=(100, 40)) as pilot:
        screen = GraphicsScreen(
            provider,
            document,
            TerminalCapabilities(8, 16, True),
            render=GraphicsRenderOptions(worker_factory=lambda: worker),
        )
        await app.push_screen(screen)
        await asyncio.wait_for(started.wait(), timeout=5)
        await pilot.press("escape")
        await asyncio.wait_for(cancelled.wait(), timeout=5)
        await pilot.pause()
        await asyncio.wait_for(app.workers.wait_for_complete(), timeout=5)
        assert cancelled.is_set()
        assert worker.pid is None
        assert worker.close_count >= 1
        assert not screen.session.directory.exists()


async def test_font_and_spacing_keep_current_character(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """tmp_path 隔离资源；monkeypatch 在成功重排后模拟外部渲染失败。"""
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={}))
    provider = WereadProvider(Credentials(vid="reader", skey="session"), transport, tmp_path)
    document = ChapterDocument(
        Book("reader", "1", "书"),
        Chapter("2", "长段"),
        "重复句 English 中文 😀 e\u0301。" * 300,
        "txt",
    )
    app = App[None]()
    async with app.run_test(size=(80, 30)) as pilot:
        screen = GraphicsScreen(provider, document, TerminalCapabilities(8, 16, True))
        await app.push_screen(screen)
        await pilot.pause()
        await asyncio.wait_for(app.workers.wait_for_complete(), timeout=15)
        await pilot.press("l", "l")
        await asyncio.wait_for(app.workers.wait_for_complete(), timeout=15)
        assert screen.current_page == 2
        assert screen.session.page_map is not None
        anchor = screen.session.page_map.first_anchor(screen.current_page)
        assert anchor is not None
        # 单独等待缩小完成，避免后续放大取消了缩小任务而漏测。
        await pilot.press("minus")
        await asyncio.wait_for(app.workers.wait_for_complete(), timeout=15)
        assert screen.rendered_layout == DynamicLayout(0.9, 1.6, 1.0)
        assert screen.session.page_map is not None
        assert screen.session.page_map.locate(anchor) == screen.current_page
        await pilot.press("plus")
        await asyncio.wait_for(app.workers.wait_for_complete(), timeout=15)
        assert screen.rendered_layout == DynamicLayout(1.0, 1.6, 1.0)
        assert screen.session.page_map is not None
        assert screen.session.page_map.locate(anchor) == screen.current_page
        old_directory = screen.session.directory
        # 输入真实终端字符及 CSI 序列，避免测试只覆盖理想化的按键名。
        parser = XTermParser(False)
        keys = [
            event.key
            for sequence in ("+", "\x1b[43;2u", "-", "=")
            for event in parser.feed(sequence)
            if isinstance(event, events.Key)
        ]
        await pilot.press(*keys)
        await asyncio.wait_for(app.workers.wait_for_complete(), timeout=15)
        assert screen.font_scale == 1.2
        assert screen.rendered_layout == DynamicLayout(1.2, 1.6, 1.0)
        assert screen.session.page_map is not None
        assert screen.session.page_map.locate(anchor) == screen.current_page
        assert not old_directory.exists()
        await pilot.press("ctrl+up")
        assert screen.line_height == 1.6
        keys = [event.key for event in parser.feed("\x1b[1;2A") if isinstance(event, events.Key)]
        await pilot.press(*keys)
        await asyncio.wait_for(app.workers.wait_for_complete(), timeout=15)
        assert screen.line_height == 1.8
        assert screen.session.page_map is not None
        assert screen.session.page_map.locate(anchor) == screen.current_page
        keys = [event.key for event in parser.feed("\x1b[1;2B") if isinstance(event, events.Key)]
        await pilot.press(*keys)
        await asyncio.wait_for(app.workers.wait_for_complete(), timeout=15)
        assert screen.rendered_layout == DynamicLayout(1.2, 1.6, 1.0)
        assert screen.session.page_map is not None
        assert screen.session.page_map.locate(anchor) == screen.current_page
        # 使用真实终端 CSI 序列测试 Shift+→ / Shift+← 调节阅读字间距倍率及归零边界。
        keys = [event.key for event in parser.feed("\x1b[1;2C") if isinstance(event, events.Key)]
        await pilot.press(*keys)
        await asyncio.wait_for(app.workers.wait_for_complete(), timeout=15)
        assert screen.letter_spacing_scale == 1.2
        assert screen.rendered_layout == DynamicLayout(1.2, 1.6, 1.2)
        assert screen.session.page_map is not None
        assert screen.session.page_map.locate(anchor) == screen.current_page
        keys = [event.key for event in parser.feed("\x1b[1;2D") if isinstance(event, events.Key)]
        await pilot.press(*keys)
        await asyncio.wait_for(app.workers.wait_for_complete(), timeout=15)
        assert screen.rendered_layout == DynamicLayout(1.2, 1.6, 1.0)
        for _ in range(5):
            await pilot.press("shift+left")
        await asyncio.wait_for(app.workers.wait_for_complete(), timeout=15)
        assert screen.letter_spacing_scale == 0.0
        assert screen.rendered_layout == DynamicLayout(1.2, 1.6, 0.0)
        notices: list[str] = []
        original_notify = screen.notify

        def capture_notify(message: str, *args: Any, **kwargs: Any) -> None:
            """记录提示消息并沿用原通知流程。"""
            notices.append(str(message))
            original_notify(message, *args, **kwargs)

        screen.notify = capture_notify  # type: ignore[method-assign]
        await pilot.press("shift+left")
        await pilot.pause()
        assert screen.letter_spacing_scale == 0.0
        assert "字间距倍率不能小于零。" in notices
        screen.notify = original_notify  # type: ignore[method-assign]
        await pilot.press("shift+right")
        await asyncio.wait_for(app.workers.wait_for_complete(), timeout=15)
        assert screen.rendered_layout == DynamicLayout(1.2, 1.6, 0.2)
        await pilot.press("shift+equals_sign")
        await asyncio.wait_for(app.workers.wait_for_complete(), timeout=15)
        assert screen.rendered_layout == DynamicLayout(1.3, 1.6, 0.2)
        previous = screen.session
        previous_page = screen.current_page
        from support.fake_render_worker import FakeRenderWorker

        from weread_cli.rendering.graphics_render import RenderError

        assert isinstance(screen.render_worker, FakeRenderWorker)

        def failed_render(job: dict[str, Any]) -> None:
            """在渲染接缝处模拟排版失败。"""
            raise RenderError("测试排版失败")

        screen.render_worker.on_request = failed_render
        await pilot.press("plus")
        await asyncio.wait_for(app.workers.wait_for_complete(), timeout=15)
        assert screen.session is previous
        assert screen.current_page == previous_page
        assert screen.font_scale == 1.3
        assert screen.letter_spacing_scale == 0.2
        await pilot.press("shift+right")
        await asyncio.wait_for(app.workers.wait_for_complete(), timeout=15)
        assert screen.letter_spacing_scale == 0.2
        assert screen.picture.image is not None
        assert screen.pending is None
        await pilot.press("escape")


async def test_graphics_page_turn_keys_exclude_b_and_keep_h_pageup_pagedown_and_shift_space(
    tmp_path: Path,
) -> None:
    """tmp_path 隔离缓存；验证 Space/PageDown 翻下一页后，普通态按 b 不再翻页，h/PageUp 与 CSI u Shift+Space 正常翻回上一页。"""
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={}))
    provider = WereadProvider(Credentials(vid="reader", skey="session"), transport, tmp_path)
    document = ChapterDocument(
        Book("reader", "1", "书"),
        Chapter("2", "章"),
        '<p>第一页 First</p><p style="break-before:page">第二页 Second</p>',
        "epub",
    )
    app = App[None]()
    async with app.run_test(size=(100, 40)) as pilot:
        screen = GraphicsScreen(provider, document, TerminalCapabilities(8, 16, True))
        await app.push_screen(screen)
        await pilot.pause()
        await asyncio.wait_for(app.workers.wait_for_complete(), timeout=15)
        assert screen.session.page_count == 2
        assert screen.current_page == 0

        # Space 翻下一页后，普通阅读态按 b 不再翻页，h 翻回上一页。
        await pilot.press("space")
        await asyncio.wait_for(app.workers.wait_for_complete(), timeout=10)
        assert screen.current_page == 1
        await pilot.press("b")
        await pilot.pause()
        assert screen.current_page == 1
        await pilot.press("h")
        await asyncio.wait_for(app.workers.wait_for_complete(), timeout=10)
        assert screen.current_page == 0

        # PageDown 翻下一页，PageUp 翻回上一页。
        await pilot.press("pagedown")
        await asyncio.wait_for(app.workers.wait_for_complete(), timeout=10)
        assert screen.current_page == 1
        await pilot.press("pageup")
        await asyncio.wait_for(app.workers.wait_for_complete(), timeout=10)
        assert screen.current_page == 0

        # 已配置 CSI u 映射的终端下，Shift+Space 仍兼容翻回上一页。
        await pilot.press("space")
        await asyncio.wait_for(app.workers.wait_for_complete(), timeout=10)
        assert screen.current_page == 1
        parser = XTermParser()
        keys = [event.key for event in parser.feed("\x1b[32;2u") if isinstance(event, events.Key)]
        assert keys == ["shift+space"]
        await pilot.press(*keys)
        await asyncio.wait_for(app.workers.wait_for_complete(), timeout=10)
        assert screen.current_page == 0
        await pilot.press("escape")
