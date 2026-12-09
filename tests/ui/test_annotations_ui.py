"""真实图形排版与 Textual Pilot 下的注释选取、弹窗查看、章内跳转与返回原位置测试。"""

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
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
from weread_cli.ui.graphics_screen import GraphicsScreen
from weread_cli.ui.navigation import VimScroll, build_help_sections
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


async def test_no_annotations_shows_notice_without_entering_hint_mode(tmp_path: Path) -> None:
    """当前视口仅有不可交互标记（情况 3）时按 c 不进入选取模式并停留在阅读页。"""
    provider = _make_provider(tmp_path)
    source = (
        "<p>普通正文<sup>[1]</sup>"
        '<img alt="  " class="qqreader-footnote" src="../Images/note.png"/>'
        '<a href="#missing"><sup>[2]</sup></a>'
        '<a href="https://example.invalid">外链</a></p>'
    )
    document = ChapterDocument(
        Book("reader", "1", "测试书"), Chapter("2", "第一章"), source, "epub"
    )
    app = App[None]()
    async with app.run_test(size=(100, 32)) as pilot:
        screen = GraphicsScreen(provider, document, TerminalCapabilities(8, 16, True))
        await app.push_screen(screen)
        await _wait_for_ready(screen, pilot)

        await pilot.press("c")
        await pilot.pause()
        assert screen.hint_active is False
        assert not screen.pages.hint_overlay.active
        assert app.screen is screen


async def test_cross_chapter_only_page_notifies_explicit_reason(tmp_path: Path) -> None:
    """当前页仅含跨章 .xhtml#id 链接时，按 c 不进入选取模式并给出明确跨章提示。"""
    provider = _make_provider(tmp_path)
    source = '<p>正文<a href="../Text/page_1_split_7.xhtml#c31077"><sup>[1]</sup></a></p>'
    document = ChapterDocument(
        Book("reader", "1", "测试书"), Chapter("2", "第一章"), source, "epub"
    )
    notices: list[str] = []
    app = App[None]()
    async with app.run_test(size=(100, 32)) as pilot:
        screen = GraphicsScreen(provider, document, TerminalCapabilities(8, 16, True))
        screen.notify = lambda message, **_kwargs: notices.append(str(message))  # type: ignore[method-assign]
        await app.push_screen(screen)
        await _wait_for_ready(screen, pilot)

        await pilot.press("c")
        await pilot.pause()
        assert screen.hint_active is False
        assert notices == ["当前页注释为跨章链接，暂不支持跨章跳转。"]


@pytest.mark.macos_native
async def test_c_key_hint_mode_escape_cancels_and_opens_scrollable_popup_modal(
    tmp_path: Path,
) -> None:
    """按 c 显示角标，拦截误按键，Esc 仅取消选取；输入角标可打开居中可滚动注释弹窗。"""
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
            provider, document, TerminalCapabilities(8, 16, True), reading_clock=ReadingClock()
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


async def test_jump_annotation_preserves_progress_supports_nested_stack_and_returns_across_reflow(
    tmp_path: Path,
) -> None:
    """情况 2 跳转不覆写本地/云端进度，支持嵌套跳转与字号重排后通过 Backspace/Ctrl+o 逐级精确返回。"""
    provider = _make_provider(tmp_path)
    book = Book("reader", "1", "测试书")
    chapter = Chapter("2", "第一章")
    source = (
        '<p>原始阅读正文起点。<a href="#endnote-1"><sup>[1]</sup></a>后续正文。</p>'
        '<p style="break-before: page;">中间过渡页面内容。</p>'
        '<p id="endnote-1" style="break-before: page;">第一条尾注正文，参见<a href="#endnote-2"><sup>[2]</sup></a>。</p>'
        '<p id="endnote-2" style="break-before: page;">第二条嵌套尾注正文。</p>'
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
            progress=store,
            sync=sync,
            record_start=True,
            reading_clock=ReadingClock(),
        )
        await app.push_screen(screen)
        await _wait_for_ready(screen, pilot)
        assert screen.current_page == 0
        initial_saved = store.load("reader", "1", "2")
        initial_pending = store.pending_position("reader", "1")
        assert initial_saved is not None

        # 第 1 次跳转：正文页 -> 尾注 1（第 2 页）。
        await pilot.press("c")
        await pilot.pause()
        await pilot.press("1")
        await _wait_for_page_index(screen, pilot, 2)
        assert "可按 Ctrl+o 返回" in str(screen.query_one("#graphics-status", Static).render())
        assert store.load("reader", "1", "2") == initial_saved
        assert store.pending_position("reader", "1") == initial_pending

        # 第 2 次嵌套跳转：尾注 1 -> 尾注 2（第 3 页）。
        await pilot.press("c")
        await pilot.pause()
        await pilot.press("1")
        await _wait_for_page_index(screen, pilot, 3)
        assert "可按 Ctrl+o 返回(2)" in str(screen.query_one("#graphics-status", Static).render())
        assert store.load("reader", "1", "2") == initial_saved

        # 在尾注 2 处放大字号触发整章重排，确认停留在尾注 2 且旧栈可跨重排定位。
        old_generation = screen.pages.generation
        await pilot.press("plus")

        async def reflowed() -> None:
            while (
                screen.rendering
                or screen.pages.generation == old_generation
                or screen.displayed_frame is None
            ):
                await pilot.pause(0.02)

        await asyncio.wait_for(reflowed(), timeout=15)
        assert screen.session.page_map is not None
        endnote1_anchor = screen.prepared.anchor_from_source(source.index("第一条尾注正文"))
        endnote2_anchor = screen.prepared.anchor_from_source(source.index("第二条嵌套尾注正文"))
        origin_anchor = screen.prepared.anchor_from_source(source.index("原始阅读正文起点"))
        assert screen.current_page == screen.session.page_map.locate(endnote2_anchor)

        # Backspace 返回上一层（尾注 1）。
        await pilot.press("backspace")
        await _wait_for_page_index(screen, pilot, screen.session.page_map.locate(endnote1_anchor))
        status_after_first_back = str(screen.query_one("#graphics-status", Static).render())
        assert "可按 Ctrl+o 返回" in status_after_first_back
        assert "(2)" not in status_after_first_back

        # Ctrl+o 返回最原始阅读页（第 0 页），栈清空且持久进度未被尾注污染。
        await pilot.press("ctrl+o")
        await _wait_for_page_index(screen, pilot, screen.session.page_map.locate(origin_anchor))
        assert screen.jump_stack == []
        assert "可按 Ctrl+o 返回" not in str(screen.query_one("#graphics-status", Static).render())
        assert store.load("reader", "1", "2") == initial_saved
        assert store.pending_position("reader", "1") == initial_pending

        # 再次跳转至尾注 1 后手动翻页浏览，仍可通过 Ctrl+o 准确回到原始阅读页。
        await pilot.press("c")
        await pilot.pause()
        await pilot.press("1")
        await _wait_for_page_index(screen, pilot, screen.session.page_map.locate(endnote1_anchor))
        await pilot.press("l")
        await _wait_for_page_index(screen, pilot, screen.session.page_map.locate(endnote2_anchor))
        await pilot.press("ctrl+o")
        await _wait_for_page_index(screen, pilot, screen.session.page_map.locate(origin_anchor))
        assert screen.jump_stack == []


async def test_double_char_hint_prefix_backspace_and_c_as_hint_key(tmp_path: Path) -> None:
    """超过 35 个注释时自动切换双字母编码，支持前缀回显、Backspace 退格及选取态下输入 c 选中角标。"""
    provider = _make_provider(tmp_path)
    markers = "".join(
        f'字<img alt="批量注释-{index}" class="qqreader-footnote" src="../Images/note.png"/>'
        for index in range(1, 37)
    )
    document = ChapterDocument(
        Book("reader", "1", "测试书"), Chapter("2", "第一章"), f"<p>{markers}</p>", "epub"
    )
    app = App[None]()
    async with app.run_test(size=(120, 40)) as pilot:
        screen = GraphicsScreen(provider, document, TerminalCapabilities(8, 16, True))
        await app.push_screen(screen)
        await _wait_for_ready(screen, pilot)

        await pilot.press("c")
        await pilot.pause()
        assert screen.hint_active is True
        assert len(screen.hint_targets) == 36
        assert all(len(key) == 2 for key in screen.hint_targets)

        await pilot.press("a")
        await pilot.pause()
        assert screen.hint_buffer == "a"
        assert "[a]" in str(screen.query_one("#graphics-status", Static).render())

        await pilot.press("backspace")
        await pilot.pause()
        assert screen.hint_buffer == ""

        # 依次输入 a、c 选中第 3 条注释（编码 ac），验证 c 在选取态下不会被重复当作入口键。
        await pilot.press("a")
        await pilot.pause()
        await pilot.press("c")
        await pilot.pause()
        assert screen.hint_active is False
        assert isinstance(app.screen, AnnotationModal)
        assert "批量注释-3" in str(app.screen.query_one("#annotation-content", Static).render())


def test_help_sections_include_annotation_select_and_jump_back() -> None:
    """快捷键帮助的图形阅读分组自动收录 c 选取注释与 Ctrl+o/Backspace 返回原位置。"""
    graphics = build_help_sections("graphics")[0]
    entries = {(entry.key, entry.description) for entry in graphics.entries}
    assert ("c", "选取注释") in entries
    assert ("Ctrl+o/Backspace", "返回原位置") in entries


async def test_repeated_annotation_popups_do_not_leak_kitty_storage_or_evict_book_page(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """按 Ghostty graphics_command.zig 语义模拟有界图像存储；反复开关双字母弹窗不得泄漏或淘汰当前书页。"""
    from textual_image._terminal import CellSize, get_cell_size
    from textual_image.renderable import tgp as tgp_mod
    from textual_image.widget import TGPImage

    from weread_cli.ui import annotation_overlay as ao_mod
    from weread_cli.ui import continuous_pages as cp_mod
    from weread_cli.ui import cursor_overlay as co_mod

    monkeypatch.setattr(cp_mod, "Image", TGPImage)
    monkeypatch.setattr(ao_mod, "Image", TGPImage)
    monkeypatch.setattr(co_mod, "Image", TGPImage)
    monkeypatch.setattr(get_cell_size, "_result", CellSize(8, 16), raising=False)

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
