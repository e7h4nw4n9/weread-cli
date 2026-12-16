"""图形书页下的注释端到端冒烟、跳转进度不变量接线与 Ghostty 图像释放测试。"""

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image, ImageChops, ImageFont
from textual.app import App
from textual.pilot import Pilot
from textual.widgets import Static

from weread_cli.account.account import AccountService
from weread_cli.account.credentials import Credentials, CredentialStore
from weread_cli.core.models import Book, Chapter, ChapterDocument
from weread_cli.reading.reading_clock import ReadingClock
from weread_cli.storage.progress import ProgressStore
from weread_cli.sync.position_sync import PositionSync
from weread_cli.terminal.terminal import TerminalCapabilities
from weread_cli.ui.annotation_modal import AnnotationModal
from weread_cli.ui.graphics_screen import GraphicsScreen, GraphicsSessionOptions
from weread_cli.ui.navigation import VimScroll
from weread_cli.weread.provider import WereadProvider


def _make_provider(tmp_path: Path) -> WereadProvider:
    """构建仅响应原书样式为空的隔离 WereadProvider，不访问真实网络。"""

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
    return WereadProvider(Credentials(vid="reader", skey="session"), account.transport, tmp_path)


async def _wait_for_ready(screen: GraphicsScreen, pilot: Pilot[None]) -> None:
    """等待图形书页完成排版并显示当前帧。"""

    async def ready() -> None:
        while screen.rendering or screen.picture.image is None or screen.displayed_frame is None:
            await pilot.pause(0.02)

    await asyncio.wait_for(ready(), timeout=15)


async def _wait_for_page_index(
    screen: GraphicsScreen, pilot: Pilot[None], expected_page: int
) -> None:
    """等待图形书页完成异步视口更新并落到 expected_page。"""

    async def reached() -> None:
        while (
            screen.rendering
            or screen.current_page != expected_page
            or screen.displayed_frame is None
        ):
            await pilot.pause(0.02)

    await asyncio.wait_for(reached(), timeout=15)


@pytest.mark.macos_native
async def test_c_key_hint_mode_escape_cancels_and_opens_scrollable_popup_modal(
    tmp_path: Path,
) -> None:
    """按 c 显示真实排版角标，拦截误按键，Esc 仅取消选取；输入角标可打开居中可滚动注释弹窗。"""
    provider = _make_provider(tmp_path)
    long_note = "\n".join(
        f"第 {index} 行详细注释内容，用于验证弹窗滚动。" for index in range(1, 45)
    )
    source = (
        f'<p>正文一<img alt="{long_note}" class="qqreader-footnote" src="../Images/note.png"/>'
        '正文二<a href="#hidden-note"><sup>[2]</sup></a>'
        '<a href="#missing"><sup>[3]</sup></a></p>'
        '<aside id="hidden-note" style="display: none;">隐藏的 EPUB3 注释正文 [含方括号]</aside>'
    )
    document = ChapterDocument(
        Book("reader", "1", "测试书"), Chapter("2", "第一章"), source, "epub"
    )
    app = App[None]()
    async with app.run_test(size=(90, 26)) as pilot:
        screen = GraphicsScreen(
            provider,
            document,
            TerminalCapabilities(8, 16, True),
            session=GraphicsSessionOptions(reading_clock=ReadingClock()),
        )
        await app.push_screen(screen)
        await _wait_for_ready(screen, pilot)

        await pilot.press("c")
        await pilot.pause()
        assert screen.hint_active is True
        assert list(screen.hint_targets) == ["1", "2"]
        assert screen.pages.hint_overlay.active
        page_widget = screen.pages.images[0]
        hint_widget = screen.pages.hint_overlay.slots[0]
        top_widget, _ = screen.get_widget_at(page_widget.region.x + 2, page_widget.region.y + 2)
        assert top_widget is hint_widget
        status_text = str(screen.query_one("#graphics-status", Static).render())
        assert "选取注释" in status_text

        # 选取模式下按未分配字母 q 不应关闭阅读页，仍保持选取模式。
        await pilot.press("q")
        await pilot.pause()
        assert app.screen is screen
        assert screen.hint_active is True

        # Esc 仅退出选取模式，不退出阅读页。
        await pilot.press("escape")
        await pilot.pause()
        assert app.screen is screen
        assert screen.hint_active is False
        assert not screen.pages.hint_overlay.active

        # 再次按 c 并按 1 打开长注释弹窗，支持 VimScroll 滚动、刷新阅读活动时间并按 q 关闭。
        clock = screen.reading_clock
        assert clock is not None
        await pilot.press("c")
        await pilot.pause()
        await pilot.press("1")
        await pilot.pause()
        assert screen.hint_active is False
        assert isinstance(app.screen, AnnotationModal)
        modal = app.screen
        body = modal.query_one("#annotation-body", VimScroll)
        assert "第 1 行详细注释内容" in str(modal.query_one("#annotation-content", Static).render())
        assert body.scroll_offset.y == 0
        before_activity = clock.active_at
        await pilot.pause(0.02)
        await pilot.press("j")
        await pilot.pause()
        assert body.scroll_offset.y > 0
        assert clock.active_at > before_activity

        await pilot.press("q")
        await pilot.pause()
        assert app.screen is screen

        # 按 c 并按 2 打开隐藏 EPUB3 脚注弹窗（含方括号纯文本安全渲染），Enter 也可关闭。
        await pilot.press("c")
        await pilot.pause()
        await pilot.press("2")
        await pilot.pause()
        assert isinstance(app.screen, AnnotationModal)
        assert "[含方括号]" in str(app.screen.query_one("#annotation-content", Static).render())
        await pilot.press("enter")
        await pilot.pause()
        assert app.screen is screen


async def test_jump_annotation_wiring_preserves_progress_and_returns_to_origin(
    tmp_path: Path,
) -> None:
    """图形书页委托注释跳转与 Ctrl+o 返回时，不覆写本地阅读记录或待同步位置且返回后清空栈。"""
    provider = _make_provider(tmp_path)
    book = Book("reader", "1", "测试书")
    chapter = Chapter("2", "第一章")
    source = (
        '<p>原始阅读正文起点。<a href="#endnote-1"><sup>[1]</sup></a>后续正文。</p>'
        '<p style="break-before: page;">中间过渡页面内容。</p>'
        '<p id="endnote-1" style="break-before: page;">第一条尾注正文。</p>'
    )
    document = ChapterDocument(book, chapter, source, "epub")
    store = ProgressStore(tmp_path / "progress.sqlite3")
    sync = PositionSync(provider, store, book)
    app = App[None]()
    async with app.run_test(size=(90, 26)) as pilot:
        screen = GraphicsScreen(
            provider,
            document,
            TerminalCapabilities(8, 16, True),
            session=GraphicsSessionOptions(
                progress=store,
                sync=sync,
                record_start=True,
                reading_clock=ReadingClock(),
            ),
        )
        await app.push_screen(screen)
        await _wait_for_ready(screen, pilot)
        assert screen.current_page == 0
        initial_saved = store.load("reader", "1", "2")
        initial_pending = store.pending_position("reader", "1")
        assert initial_saved is not None

        # 跳转到尾注页后状态栏提示返回，且持久进度与待同步位置保持不变。
        await pilot.press("c")
        await pilot.pause()
        await pilot.press("1")
        await _wait_for_page_index(screen, pilot, 2)
        assert "可按 Ctrl+o 返回" in str(screen.query_one("#graphics-status", Static).render())
        assert store.load("reader", "1", "2") == initial_saved
        assert store.pending_position("reader", "1") == initial_pending

        # Ctrl+o 返回原始阅读页后清空栈，且持久进度未被尾注污染。
        await pilot.press("ctrl+o")
        await _wait_for_page_index(screen, pilot, 0)
        assert screen.jump_stack == ()
        assert "可按 Ctrl+o 返回" not in str(screen.query_one("#graphics-status", Static).render())
        assert store.load("reader", "1", "2") == initial_saved
        assert store.pending_position("reader", "1") == initial_pending


async def test_repeated_annotation_popups_do_not_leak_kitty_storage_or_evict_book_page(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """按 Ghostty graphics_command.zig 语义模拟有界图像存储；反复开关双字母弹窗不得泄漏或淘汰当前书页。"""
    from textual_image.renderable import tgp as tgp_mod
    from textual_image.widget import TGPImage

    from weread_cli.ui import annotation_overlay as ao_mod
    from weread_cli.ui import continuous_pages as cp_mod
    from weread_cli.ui import selection_overlay as so_mod

    monkeypatch.setattr(cp_mod, "Image", TGPImage)
    monkeypatch.setattr(ao_mod, "Image", TGPImage)
    monkeypatch.setattr(so_mod, "Image", TGPImage)

    # 严格复现 Ghostty 解析逻辑：仅 d='I' 且携带小写 i=<image_id> 才释放图像存储；超限按 FIFO 淘汰最老图像。
    storage_limit = 6
    live_store: dict[int, bool] = {}

    def ghostty_receive(*, payload: str | None = None, **kwargs: Any) -> None:
        action = kwargs.get("a")
        if action == "d":
            what = kwargs.get("d", "a")
            if what == "I" and "i" in kwargs:
                live_store.pop(int(kwargs["i"]), None)
            return
        if "i" in kwargs and kwargs.get("m", 0) == 0 and action is None:
            image_id = int(kwargs["i"])
            live_store[image_id] = True
            while len(live_store) > storage_limit:
                oldest = next(iter(live_store))
                live_store.pop(oldest)

    monkeypatch.setattr(tgp_mod, "_send_tgp_message", ghostty_receive)

    provider = _make_provider(tmp_path)
    markers = "".join(
        f'字<img alt="弹窗-{index}" class="qqreader-footnote" src="../Images/note.png"/>'
        for index in range(1, 49)
    )
    document = ChapterDocument(
        Book("reader", "1", "测试书"), Chapter("2", "第一章"), f"<p>{markers}</p>", "epub"
    )
    app = App[None]()
    async with app.run_test(size=(120, 42)) as pilot:
        screen = GraphicsScreen(
            provider, document, TerminalCapabilities(8, 16, True, "#ffffff", "#1e1e2e")
        )
        await app.push_screen(screen)
        await _wait_for_ready(screen, pilot)

        page_widget = screen.pages.images[0]
        page_image_id = getattr(
            getattr(page_widget, "_renderable", None), "terminal_image_id", None
        )
        assert isinstance(page_image_id, int)
        assert page_image_id in live_store

        orig_receive = ghostty_receive
        for cycle in range(1, 8):
            second = chr(ord("a") + (cycle - 1))
            await pilot.press("c")
            await pilot.pause(0.03)
            # 核实双字母模式按第 1 键 a 不触发删图或整页重传（零闪烁）。
            tgp_during_prefix: list[dict[str, Any]] = []

            def spy_prefix(
                *,
                payload: str | None = None,
                captured: list[dict[str, Any]] = tgp_during_prefix,
                **kwargs: Any,
            ) -> None:
                if kwargs.get("m") != 1:
                    captured.append(dict(kwargs))
                orig_receive(payload=payload, **kwargs)

            monkeypatch.setattr(tgp_mod, "_send_tgp_message", spy_prefix)
            await pilot.press("a")
            await pilot.pause(0.03)
            monkeypatch.setattr(tgp_mod, "_send_tgp_message", orig_receive)
            assert tgp_during_prefix == [], (
                f"第 {cycle} 轮双字母首按触发了图像删改/重传：{tgp_during_prefix}"
            )
            await pilot.press(second)
            await pilot.pause(0.03)
            assert isinstance(app.screen, AnnotationModal)
            await pilot.press("escape")
            await pilot.pause(0.03)
            assert app.screen_stack[-1] is screen
            assert page_image_id in live_store, (
                f"第 {cycle} 轮关闭弹窗后当前书页图像 {page_image_id} 被终端缓存淘汰"
            )
            assert len(live_store) <= 3, f"第 {cycle} 轮存在未释放的角标图像泄漏：{live_store}"


def _badge_bbox(page_path: Path, overlay_bitmap: Image.Image) -> tuple[int, int, int, int]:
    """比较原书页 PNG 与角标覆盖层位图，返回实际绘制的角标像素边界框。"""
    with Image.open(page_path) as base_image:
        diff = ImageChops.difference(base_image.convert("RGBA"), overlay_bitmap.convert("RGBA"))
    bbox = diff.getbbox()
    assert bbox is not None
    return bbox


async def test_hint_badge_size_matches_body_font_size_and_scales_with_zoom(
    tmp_path: Path,
) -> None:
    """高分屏与字号缩放下，注释选取角标突破旧 20px 上限、与正文显示字号 1:1 匹配并同步缩放。"""
    provider = _make_provider(tmp_path)
    source = '<p>正文一<img alt="详细注释说明" class="qqreader-footnote" src="../Images/note.png"/>后续内容。</p>'
    document = ChapterDocument(
        Book("reader", "1", "测试书"), Chapter("2", "第一章"), source, "epub"
    )
    app = App[None]()
    async with app.run_test(size=(90, 26)) as pilot:
        # 模拟高分屏终端单元格（16x32）：默认 1.0 倍正文字号为 28.8px，高于旧 20px 上限。
        screen = GraphicsScreen(
            provider,
            document,
            TerminalCapabilities(16, 32, True, "#ffffff", "#1e1e2e"),
            session=GraphicsSessionOptions(reading_clock=ReadingClock()),
        )
        await app.push_screen(screen)
        await _wait_for_ready(screen, pilot)

        page_path = screen.session.directory / "page-0.png"
        base_font_px = round(screen.font_size)
        assert base_font_px == 29

        await pilot.press("c")
        await pilot.pause()
        assert screen.pages.hint_overlay.active
        base_bitmap = screen.pages.hint_overlay.bitmaps[0]
        base_left, base_top, base_right, base_bottom = _badge_bbox(page_path, base_bitmap)
        base_width = base_right - base_left
        base_height = base_bottom - base_top
        # 与 29px 正文字体高度 1:1 匹配（明显突破旧 20px 上限），且完全位于页面边界内。
        expected_font = ImageFont.load_default(size=base_font_px)
        expected_box = expected_font.getbbox("1")
        expected_height = (expected_box[3] - expected_box[1]) + (base_font_px // 6) * 2
        assert base_height == pytest.approx(expected_height, abs=2)
        assert base_height > 24
        assert 0 <= base_left < base_right <= base_bitmap.width
        assert 0 <= base_top < base_bottom <= base_bitmap.height

        await pilot.press("escape")
        await pilot.pause()
        assert not screen.pages.hint_overlay.active
        assert screen.pages.hint_overlay.bitmaps == []

        # 通过 + 放大阅读字号倍率（1.0 -> 1.4），角标尺寸应随之同步放大。
        for _ in range(4):
            await pilot.press("plus")
            await _wait_for_ready(screen, pilot)
        zoomed_in_font_px = round(screen.font_size)
        assert zoomed_in_font_px > base_font_px

        await pilot.press("c")
        await pilot.pause()
        zoomed_in_bitmap = screen.pages.hint_overlay.bitmaps[0]
        in_left, in_top, in_right, in_bottom = _badge_bbox(
            screen.session.directory / "page-0.png", zoomed_in_bitmap
        )
        assert (in_bottom - in_top) > base_height
        assert (in_right - in_left) > base_width
        assert 0 <= in_left < in_right <= zoomed_in_bitmap.width
        assert 0 <= in_top < in_bottom <= zoomed_in_bitmap.height

        await pilot.press("escape")
        await pilot.pause()

        # 通过 - 缩小阅读字号倍率（1.4 -> 0.8），角标尺寸应随之缩小至小于初始 1.0 倍尺寸。
        for _ in range(6):
            await pilot.press("minus")
            await _wait_for_ready(screen, pilot)
        assert round(screen.font_size) < base_font_px

        await pilot.press("c")
        await pilot.pause()
        zoomed_out_bitmap = screen.pages.hint_overlay.bitmaps[0]
        out_left, out_top, out_right, out_bottom = _badge_bbox(
            screen.session.directory / "page-0.png", zoomed_out_bitmap
        )
        assert (out_bottom - out_top) < base_height
        assert (out_right - out_left) < base_width
