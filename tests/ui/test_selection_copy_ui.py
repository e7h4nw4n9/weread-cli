"""验证图形阅读页单页光标定位、流式可视选区、剪贴板复制与状态流转闭环。"""

import asyncio
import json
from pathlib import Path

import httpx
import pytest
from support.fake_render_worker import FakeRenderWorker
from support.fake_timer import ManualTimerController
from support.ui_harness import wait_for_render_settled, wait_until
from textual.app import App
from textual.notifications import SeverityLevel
from textual.widgets import Static

from weread_cli.account.account import AccountService
from weread_cli.account.credentials import Credentials, CredentialStore
from weread_cli.core.config import ReaderConfig
from weread_cli.core.models import Book, Chapter, ChapterDocument
from weread_cli.terminal.clipboard import ClipboardResult
from weread_cli.terminal.terminal import TerminalCapabilities
from weread_cli.ui.command_hint import CommandHint
from weread_cli.ui.graphics_screen import (
    YANK_FLASH_DURATION_SECONDS,
    GraphicsCallbacks,
    GraphicsRenderOptions,
    GraphicsScreen,
    GraphicsSessionOptions,
)
from weread_cli.weread.provider import WereadProvider


class _RecordingApp(App[None]):
    """记录界面通知文案与级别，用于端到端断言提示信息而不依赖超时计时。"""

    def __init__(self, *, debug_mode: bool = False) -> None:
        """初始化空通知记录列表及可选调试模式标记。"""
        super().__init__()
        self.debug_mode = debug_mode
        self.notices: list[tuple[str, SeverityLevel]] = []

    def notify(
        self,
        message: str,
        *,
        title: str = "",
        severity: SeverityLevel = "information",
        timeout: float | None = None,
        markup: bool = True,
    ) -> None:
        """记录通知文本并继续沿用默认派发。"""
        self.notices.append((message, severity))
        super().notify(message, title=title, severity=severity, timeout=timeout, markup=markup)


def _make_provider(tmp_path: Path) -> WereadProvider:
    """构建隔离的本地 WereadProvider，不发起真实网络请求。"""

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


def _status_text(screen: GraphicsScreen) -> str:
    """读取底部模式状态栏纯文本内容。"""
    return str(screen.query_one("#graphics-mode-status", Static).render())


async def test_single_page_normal_mode_guards_and_cursor_navigation(tmp_path: Path) -> None:
    """验证普通态翻页不变、j/k 静默、未就绪/纯图提示、光标移动与 curswant、边界钳制及未绑定键拦截。"""
    provider = _make_provider(tmp_path)
    # 1. 纯图片页按 v / Ctrl+v 提示无正文并停留在普通阅读态。
    img_doc = ChapterDocument(
        Book("reader", "1", "图集"),
        Chapter("1", "封面"),
        '<p><img src="cover.jpg"/></p>',
        "epub",
    )
    app = _RecordingApp()
    async with app.run_test(size=(80, 26)) as pilot:
        img_screen = GraphicsScreen(
            provider, img_doc, TerminalCapabilities(8, 16, True, "#ffffff", "#1e1e2e")
        )
        await app.push_screen(img_screen)
        await wait_for_render_settled(img_screen, pilot, timeout=10.0, require_frame=True)

        await pilot.press("v")
        await pilot.pause()
        assert not img_screen.selection_active
        assert not img_screen.pages.selection_overlay.active
        assert any(msg == "当前页面没有可复制的正文。" for msg, _ in app.notices)

        app.notices.clear()
        await pilot.press("ctrl+v")
        await pilot.pause()
        assert not img_screen.selection_active
        assert any(msg == "当前页面没有可复制的正文。" for msg, _ in app.notices)

    # 2. 排版未就绪时按 v / Ctrl+v 提示「正在加载书页，请稍候。」。
    paginate_started = asyncio.Event()
    gate = asyncio.Event()

    async def hold_paginate(job: dict[str, object]) -> None:
        if job.get("action") == "paginate":
            paginate_started.set()
            await gate.wait()

    text_source = "<p>一二三四五六<br/>甲乙<br/>子丑寅卯辰巳</p>" + "".join(
        f"<p>后续段落{i}：测试多页内容填充。</p>" for i in range(40)
    )
    doc = ChapterDocument(
        Book("reader", "1", "测试书"), Chapter("2", "第一章"), text_source, "epub"
    )
    worker = FakeRenderWorker(on_request=hold_paginate)
    copied: list[str] = []

    def fake_clipboard(text: str) -> ClipboardResult:
        """隔离宿主机剪贴板并记录意外复制调用，避免依赖外部 pbcopy 环境。"""
        copied.append(text)
        return ClipboardResult(ok=True, method="pbcopy")

    app2 = _RecordingApp()
    async with app2.run_test(size=(80, 26)) as pilot:
        screen = GraphicsScreen(
            provider,
            doc,
            TerminalCapabilities(8, 16, True, "#ffffff", "#1e1e2e"),
            callbacks=GraphicsCallbacks(write_clipboard=fake_clipboard),
            render=GraphicsRenderOptions(worker=worker),
        )
        await app2.push_screen(screen)
        await asyncio.wait_for(paginate_started.wait(), 5)
        await pilot.press("v")
        await wait_until(
            pilot,
            lambda: any(msg == "正在加载书页，请稍候。" for msg, _ in app2.notices),
            description="排版未就绪按 v 弹出加载中提示",
        )
        assert not screen.selection_active
        assert any(msg == "正在加载书页，请稍候。" for msg, _ in app2.notices)

        gate.set()
        await wait_for_render_settled(screen, pilot, timeout=10.0, require_frame=True)
        assert screen.session.page_count >= 2

        # 普通态无光标，j/k/↑/↓ 不进入光标态，l/h 仍正常翻页。
        await pilot.press("j", "k", "up", "down")
        await pilot.pause()
        assert not screen.selection_active
        assert not screen.pages.selection_overlay.active
        assert screen.current_page == 0

        await pilot.press("l")
        await wait_until(
            pilot,
            lambda: screen.current_page == 1 and not screen.rendering,
            description="翻到第 2 页",
        )
        assert screen.current_page == 1
        await pilot.press("h")
        await wait_until(
            pilot,
            lambda: screen.current_page == 0 and not screen.rendering,
            description="翻回第 1 页",
        )
        assert screen.current_page == 0

        paginate_count_before = sum(1 for job in worker.jobs if job.get("action") == "paginate")
        body_height_before = screen.query_one("#graphics-body").region.height

        # 按 v 进入光标定位态：落在首字「一」、底部模式栏出现光标提示、覆层激活且不改变阅读区高度。
        await pilot.press("v")
        await pilot.pause()
        assert screen.selection_active
        assert screen.selection.mode == "cursor"
        assert screen.selection.cursor_glyph is not None
        assert screen.selection.cursor_glyph.text == "一"
        assert screen.pages.selection_overlay.active
        assert "光标定位" in _status_text(screen)
        assert "光标定位" not in str(screen.query_one("#graphics-status", Static).render())
        assert screen.query_one("#graphics-body").region.height == body_height_before
        assert (
            screen.query_one("#graphics-mode-status", Static).region.y
            >= screen.query_one("#graphics-body").region.bottom
        )

        # 页首向左/向上严格钳制且不翻页。
        await pilot.press("h", "left", "k", "up")
        await pilot.pause()
        assert screen.selection.cursor_glyph.text == "一"
        assert screen.current_page == 0

        # 向右 4 格至「五」，向下过短行「乙」再向下恢复列感至「辰」。
        await pilot.press("l", "right", "l", "right")
        await pilot.pause()
        assert screen.selection.cursor_glyph.text == "五"
        await pilot.press("j")
        await pilot.pause()
        assert screen.selection.cursor_glyph.text == "乙"
        await pilot.press("down")
        await pilot.pause()
        assert screen.selection.cursor_glyph.text == "辰"

        # 激活态下未绑定按键被吞掉，不触发翻页、目录、切章、注释、帮助或挂起操作符前缀。
        await pilot.press("space", "t", "[", "]", "c", "?", "r")
        await pilot.pause()
        assert app2.screen is screen
        assert screen.current_page == 0
        assert not screen.hint_active
        assert screen.selection_active
        assert not screen.selection_input.has_pending
        assert copied == []

        # 持续向下与向右抵达当前单页末尾后严格钳制，不触发自动翻到下一页。
        assert screen.selection.snapshot is not None
        last_index = len(screen.selection.snapshot.glyphs) - 1
        for _ in range(len(screen.selection.snapshot.lines) + 2):
            await pilot.press("j")
        for _ in range(40):
            await pilot.press("l")
        await pilot.pause()
        assert screen.current_page == 0
        assert screen.selection.cursor_index == last_index
        assert copied == []
        await pilot.press("l", "right", "j", "down")
        await pilot.pause()
        assert screen.current_page == 0
        assert screen.selection.cursor_index == last_index

        # 移动与选区绝不触发任何 PDF 重排。
        paginate_count_after = sum(1 for job in worker.jobs if job.get("action") == "paginate")
        assert paginate_count_after == paginate_count_before

        # 按 Esc / v / q 均能从光标定位态退回普通阅读态并彻底释放覆层位图。
        for exit_key in ("escape", "v", "q"):
            if not screen.selection_active:
                await pilot.press("v")
                await pilot.pause()
                assert screen.selection_active
            await pilot.press(exit_key)
            await pilot.pause()
            assert app2.screen is screen
            assert not screen.selection_active
            assert not screen.pages.selection_overlay.active
            assert all(bitmap is None for bitmap in screen.pages.selection_overlay.bitmaps)
            assert "光标定位" not in _status_text(screen)


async def test_visual_selection_copy_loop_and_clipboard_failure_handling(tmp_path: Path) -> None:
    """验证普通态直按 Ctrl+v 起选、Esc/Ctrl+v 回退光标、y 复制还原纯文本、成功提示退回普通态与失败报错。"""
    provider = _make_provider(tmp_path)
    source = (
        '<p>春眠不觉晓<img class="qqreader-footnote" alt="注释" src="n.png"/>处处闻啼鸟</p>'
        "<p>第一行<br/>第二行</p>"
    )
    doc = ChapterDocument(Book("reader", "1", "诗集"), Chapter("2", "春晓"), source, "epub")

    copied: list[str] = []
    next_result = ClipboardResult(ok=True, method="pbcopy")

    def fake_clipboard(text: str) -> ClipboardResult:
        copied.append(text)
        return next_result

    app = _RecordingApp()
    async with app.run_test(size=(60, 26)) as pilot:
        screen = GraphicsScreen(
            provider,
            doc,
            TerminalCapabilities(8, 16, True, "#ffffff", "#1e1e2e"),
            callbacks=GraphicsCallbacks(write_clipboard=fake_clipboard),
        )
        await app.push_screen(screen)
        await wait_for_render_settled(screen, pilot, timeout=10.0, require_frame=True)

        # 普通态直按 Ctrl+v 从首字一步进入可视选区。
        await pilot.press("ctrl+v")
        await pilot.pause()
        assert screen.selection_active
        assert str(screen.selection.mode) == "visual"
        assert "可视选区" in _status_text(screen)
        assert "已选 1 字" in _status_text(screen)

        # 可视选区态下 q 与 v 被吞掉，不退出选区或屏幕。
        await pilot.press("q", "v")
        await pilot.pause()
        assert app.screen is screen
        assert str(screen.selection.mode) == "visual"

        # 按 Ctrl+v 或 Esc 从可视选区退回光标定位态（保留光标，清除选区高亮）。
        await pilot.press("ctrl+v")
        await pilot.pause()
        assert str(screen.selection.mode) == "cursor"
        assert screen.selection.selection_range() is None

        await pilot.press("ctrl+v")
        await pilot.pause()
        assert str(screen.selection.mode) == "visual"
        await pilot.press("escape")
        await pilot.pause()
        assert str(screen.selection.mode) == "cursor"

        # 再次按 Ctrl+v 起选并向下扩展至全页末尾，先模拟剪贴板失败确认报错且不伪报成功。
        await pilot.press("ctrl+v")
        for _ in range(25):
            await pilot.press("l")
        await pilot.pause()
        expected_text = "春眠不觉晓处处闻啼鸟\n第一行\n第二行"
        assert screen.selection.selected_text() == expected_text
        assert f"已选 {len(expected_text)} 字" in _status_text(screen)

        next_result = ClipboardResult(ok=False, method="none", error="模拟剪贴板失败")
        app.notices.clear()
        await pilot.press("y")
        await pilot.pause()
        assert copied == [expected_text]
        assert str(screen.selection.mode) == "visual"
        assert any(severity == "error" and "模拟剪贴板失败" in msg for msg, severity in app.notices)
        assert not any("已复制" in msg for msg, _ in app.notices)

        # 恢复剪贴板成功：按 y 复制并提示「已复制至剪贴板」、自动退回普通阅读态，短暂闪烁后彻底释放覆层位图。
        copied.clear()
        app.notices.clear()
        next_result = ClipboardResult(ok=True, method="pbcopy")
        await pilot.press("y")
        await pilot.pause()
        assert copied == [expected_text]
        assert not screen.selection_active
        assert screen.pages.selection_overlay.active
        assert any(msg == "已复制至剪贴板" for msg, _ in app.notices)
        assert "可视选区" not in _status_text(screen)
        assert screen.query_one("#graphics-mode-status", Static).styles.text_align == "right"
        await wait_until(
            pilot,
            lambda: not screen.pages.selection_overlay.active,
            timeout=2.0,
            description="等待复制闪烁结束并彻底释放覆层位图",
        )
        assert all(bitmap is None for bitmap in screen.pages.selection_overlay.bitmaps)


async def test_vim_motions_command_hint_debug_inset_three_layer_esc_and_line_numbers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证混合相对行号绘制、CommandHint 前缀与 --debug 避让、超时复位、全套 Vim 移动与三层 Esc。"""
    provider = _make_provider(tmp_path)
    doc = ChapterDocument(
        Book("reader", "1", "示例书"),
        Chapter("1", "第一章"),
        "<p>你好，世界！hello world.</p>"
        "<p>第二段甲乙丙丁</p>"
        "<p>第三段戊己庚辛</p>"
        "<p>第四段壬癸子丑</p>",
        "epub",
    )
    timers = ManualTimerController.patch_widget_timers(monkeypatch, GraphicsScreen)
    app = _RecordingApp(debug_mode=True)
    async with app.run_test(size=(80, 26)) as pilot:
        screen = GraphicsScreen(
            provider,
            doc,
            TerminalCapabilities(8, 16, True, "#f0f0f0", "#1e1e2e"),
            callbacks=GraphicsCallbacks(reading_time_status=lambda: "有效阅读 00:01"),
        )
        await app.push_screen(screen)
        await wait_for_render_settled(screen, pilot, timeout=10.0, require_frame=True)

        hint = screen.query_one("#command-hint", CommandHint)
        assert hint.display is False

        # 进入光标定位态后，左侧留白自动绘制混合相对行号。
        await pilot.press("v")
        await pilot.pause()
        assert screen.selection_active
        bitmap = screen.pages.selection_overlay.bitmaps[0]
        assert bitmap is not None
        assert screen.selection.snapshot is not None
        first_line = screen.selection.snapshot.lines[0]
        left_margin_crop = bitmap.crop(
            (0, int(first_line.top), max(1, int(first_line.left) - 4), int(first_line.bottom))
        )
        try:
            _, max_alpha = left_margin_crop.getchannel("A").getextrema()
            assert isinstance(max_alpha, (int, float)) and max_alpha >= 240
        finally:
            left_margin_crop.close()

        # --debug 模式下 CommandHint 右下角贴边并避让底部状态栏（y = height - 2）。
        await pilot.press("2")
        await pilot.pause()
        assert hint.display is True
        assert str(hint.content) == "2"
        assert int(hint.styles.offset.y.value) == screen.size.height - 2

        # 2j 移动两行，CommandHint 清空隐藏；$ 行尾，0 严格放行回行首。
        await pilot.press("j")
        await pilot.pause()
        assert hint.display is False
        assert screen.selection.cursor_glyph is not None
        assert screen.selection.cursor_glyph.line_index == 2

        await pilot.press("$")
        await pilot.pause()
        assert screen.selection.cursor_glyph.text == "辛"
        await pilot.press("0")
        await pilot.pause()
        assert screen.selection.cursor_glyph.text == "第"

        # gg / {count}G / G 与 H / M / L。
        await pilot.press("g")
        await pilot.pause()
        assert hint.display is True and str(hint.content) == "g"
        await pilot.press("g")
        await pilot.pause()
        assert hint.display is False
        assert screen.selection.cursor_glyph.line_index == 0

        await pilot.press("G")
        await pilot.pause()
        assert screen.selection.cursor_glyph.line_index == len(screen.selection.snapshot.lines) - 1
        await pilot.press("H")
        await pilot.pause()
        assert screen.selection.cursor_glyph.line_index == 0
        await pilot.press("L")
        await pilot.pause()
        assert screen.selection.cursor_glyph.line_index == len(screen.selection.snapshot.lines) - 1
        await pilot.press("M")
        await pilot.pause()
        assert (
            screen.selection.cursor_glyph.line_index
            == (len(screen.selection.snapshot.lines) - 1) // 2
        )

        # w / b / e 与 {/} 段跳。
        await pilot.press("g", "g", "w", "w")
        await pilot.pause()
        assert screen.selection.cursor_glyph.text == "世"
        await pilot.press("e")
        await pilot.pause()
        assert screen.selection.cursor_glyph.text == "界"
        await pilot.press("b")
        await pilot.pause()
        assert screen.selection.cursor_glyph.text == "世"
        await pilot.press("}")
        await pilot.pause()
        assert screen.selection.cursor_glyph.line_index == 1
        await pilot.press("{")
        await pilot.pause()
        assert screen.selection.cursor_glyph.line_index == 0

        # 超时自动复位挂起 y/yi 前缀。
        await pilot.press("y", "i")
        await pilot.pause()
        assert hint.display is True and str(hint.content) == "yi"
        assert await timers.flush(pilot) >= 1
        assert hint.display is False

        # 可视选区 o 换端 + 三层 Esc（清前缀 -> 退光标态 -> 退普通态）。
        await pilot.press("ctrl+v", "l", "l")
        await pilot.pause()
        assert screen.selection.selected_text() == "你好，"
        await pilot.press("o", "l")
        await pilot.pause()
        assert screen.selection.selected_text() == "好，"

        await pilot.press("3")
        await pilot.pause()
        assert hint.display is True and str(hint.content) == "3"
        await pilot.press("escape")
        await pilot.pause()
        assert hint.display is False
        assert str(screen.selection.mode) == "visual"

        await pilot.press("escape")
        await pilot.pause()
        assert str(screen.selection.mode) == "cursor"

        await pilot.press("escape")
        await pilot.pause()
        assert not screen.selection_active
        assert not screen.pages.selection_overlay.active


async def test_cursor_mode_line_and_paragraph_yank_including_truncated_paragraph(
    tmp_path: Path,
) -> None:
    """验证光标定位态 yy/{count}yy、yip/yap 复制并退回普通态，以及单页截断段落仅复制可见部分。"""
    provider = _make_provider(tmp_path)
    long_tail = "甲乙丙丁戊己庚辛壬癸" * 18
    doc = ChapterDocument(
        Book("reader", "1", "示例书"),
        Chapter("1", "第一章"),
        f"<p>首段短句</p><p>次段正文</p><p>{long_tail}</p>",
        "epub",
    )
    copied: list[str] = []

    def fake_copy(text: str) -> ClipboardResult:
        copied.append(text)
        return ClipboardResult(ok=True, method="pbcopy")

    app = _RecordingApp()
    async with app.run_test(size=(60, 14)) as pilot:
        screen = GraphicsScreen(
            provider,
            doc,
            TerminalCapabilities(8, 16, True, "#f0f0f0", "#1e1e2e"),
            callbacks=GraphicsCallbacks(write_clipboard=fake_copy),
        )
        await app.push_screen(screen)
        await wait_for_render_settled(screen, pilot, timeout=10.0, require_frame=True)
        assert screen.session.page_count >= 2

        # 1. yy 复制当前行并提示「已复制至剪贴板」、自动退回普通阅读态。
        await pilot.press("v", "y", "y")
        await pilot.pause()
        assert copied[-1] == "首段短句"
        assert not screen.selection_active
        assert any(msg == "已复制至剪贴板" for msg, _ in app.notices)

        # 2. 2yy 复制连续两行。
        app.notices.clear()
        await pilot.press("v", "2", "y", "y")
        await pilot.pause()
        assert copied[-1] == "首段短句\n次段正文"
        assert not screen.selection_active
        assert any(msg == "已复制至剪贴板" for msg, _ in app.notices)

        # 3. yip 复制第二段。
        app.notices.clear()
        await pilot.press("v", "j", "y", "i", "p")
        await pilot.pause()
        assert copied[-1] == "次段正文"
        assert not screen.selection_active
        assert any(msg == "已复制至剪贴板" for msg, _ in app.notices)

        # 4. 单页截断长段：跳到第三段后按 yap，仅复制当前可见页内的可见部分。
        app.notices.clear()
        await pilot.press("v", "2", "j", "y", "a", "p")
        await pilot.pause()
        copied_truncated = copied[-1]
        assert copied_truncated.startswith("甲乙丙丁")
        assert len(copied_truncated) < len(long_tail)
        assert not screen.selection_active
        assert any(msg == "已复制至剪贴板" for msg, _ in app.notices)


async def test_dual_page_spread_selection_tab_cross_page_copy_and_odd_last_page(
    tmp_path: Path,
) -> None:
    """宽屏双页对开支持连续行号、Tab 切页、跨页移动与选区复制、跨页段落 yip/yap 截断及奇数末页安全退化。"""
    provider = _make_provider(tmp_path)
    spanning_para = "甲乙丙丁戊己庚辛壬癸" * 36
    # 构造稳定 3 页（奇数页）：对开 0 显示页 0/1，对开 1 显示奇数末页 2（右侧留白）。
    doc = ChapterDocument(
        Book("reader", "1", "双页示例书"),
        Chapter("1", "双页章"),
        f"<p>左页引子</p><p>{spanning_para}</p>",
        "epub",
    )
    copied: list[str] = []

    def fake_copy(text: str) -> ClipboardResult:
        copied.append(text)
        return ClipboardResult(ok=True, method="pbcopy")

    app = _RecordingApp()
    async with app.run_test(size=(160, 15)) as pilot:
        screen = GraphicsScreen(
            provider,
            doc,
            TerminalCapabilities(8, 16, True, "#f0f0f0", "#1e1e2e"),
            session=GraphicsSessionOptions(
                reader_config=ReaderConfig(line_width=20, page_layout="auto")
            ),
            callbacks=GraphicsCallbacks(write_clipboard=fake_copy),
            render=GraphicsRenderOptions(reflow_debounce=0.01),
        )
        await app.push_screen(screen)
        await wait_for_render_settled(screen, pilot, timeout=10.0, require_frame=True)
        assert screen.pages.page_columns == 2
        assert screen.session.page_count >= 3

        # 1. 进入光标定位态：左右两页同时显示连续混合相对行号，两个覆层槽位均激活。
        await pilot.press("v")
        await pilot.pause()
        assert screen.selection_active
        assert screen.selection.snapshot is not None
        assert screen.selection.snapshot.pages == (0, 1)
        assert screen.pages.selection_overlay.slots[0].display is True
        assert screen.pages.selection_overlay.slots[1].display is True
        left_lines = [line for line in screen.selection.snapshot.lines if line.page == 0]
        right_lines = [line for line in screen.selection.snapshot.lines if line.page == 1]
        assert left_lines and right_lines
        assert right_lines[0].index == len(left_lines)
        assert screen.selection.cursor_glyph is not None and screen.selection.cursor_glyph.page == 0

        # 2. Tab 在左页与右页首字之间一键切换。
        await pilot.press("tab")
        await pilot.pause()
        assert screen.selection.cursor_glyph.page == 1
        assert screen.selection.cursor_index == right_lines[0].start_glyph
        await pilot.press("tab")
        await pilot.pause()
        assert screen.selection.cursor_glyph.page == 0
        assert screen.selection.cursor_index == left_lines[0].start_glyph

        # 3. {count}G 直接跨页落点至右页首行，k 跨回左页末行，h/l 跨页且首尾严格钳制不翻页。
        right_start_line_no = str(len(left_lines) + 1)
        await pilot.press(*right_start_line_no, "G")
        await pilot.pause()
        assert screen.selection.cursor_glyph.page == 1
        await pilot.press("k")
        await pilot.pause()
        assert screen.selection.cursor_glyph.page == 0
        await pilot.press("G", "$", "l")
        await pilot.pause()
        assert screen.selection.cursor_index == len(screen.selection.snapshot.glyphs) - 1
        assert screen.current_page == 0

        # 4. 跨左右两页连续流式选区复制：从左页末行起选，跨到右页首行并复制。
        await pilot.press(*str(len(left_lines)), "G", "ctrl+v", "j", "$")
        await pilot.pause()
        selected_pages = {glyph.page for glyph in screen.selection.selected_glyphs()}
        assert selected_pages == {0, 1}
        assert screen.pages.selection_overlay.slots[0].display is True
        assert screen.pages.selection_overlay.slots[1].display is True
        expected_cross = screen.selection.selected_text()
        await pilot.press("y")
        await pilot.pause()
        assert copied[-1] == expected_cross
        assert not screen.selection_active

        # 5. 跨左右两页的逻辑段落 yip 复制完整左右两页文本，但严格截断在当前对开（不含第 2 页）。
        await pilot.press("v", "}", "y", "i", "p")
        await pilot.pause()
        yanked_para = copied[-1]
        assert yanked_para.startswith("甲乙丙丁")
        assert len(yanked_para) < len(spanning_para)
        assert "\n" not in yanked_para

        # 6. 翻到奇数末页（右侧留白）：仅左页槽位激活，Tab 安全无操作。
        assert screen.session.page_count % 2 == 1
        while screen.current_page < screen.session.page_count - 1:
            before_page = screen.current_page
            await pilot.press("l")
            await wait_until(
                pilot,
                lambda page=before_page: screen.current_page > page,
                description="双页对开向后翻页至奇数末页",
            )
            await wait_for_render_settled(screen, pilot, timeout=10.0, require_frame=True)
        await pilot.press("v")
        await pilot.pause()
        assert screen.selection.snapshot is not None
        assert len(screen.selection.snapshot.pages) == 1
        assert screen.pages.selection_overlay.slots[0].display is True
        assert screen.pages.selection_overlay.slots[1].display is False
        before_idx = screen.selection.cursor_index
        await pilot.press("tab")
        await pilot.pause()
        assert screen.selection.cursor_index == before_idx


async def test_selection_mode_annotation_exclusivity_and_lifecycle_cleanup(
    tmp_path: Path,
) -> None:
    """验证与注释选取模式严格互斥，以及缩放/字号/行距/字间距/还原默认/翻页/卸载时的全量收口与位图释放。"""
    provider = _make_provider(tmp_path)
    doc = ChapterDocument(
        Book("reader", "1", "互斥测试书"),
        Chapter("1", "第一章"),
        (
            '<p>首段正文<img alt="行内脚注说明" class="qqreader-footnote" src="../Images/note.png"/>尾句。</p>'
            "<p>" + "一二三四五六七八九十" * 20 + "</p>"
        ),
        "epub",
    )
    app = _RecordingApp()
    async with app.run_test(size=(70, 14)) as pilot:
        screen = GraphicsScreen(
            provider,
            doc,
            TerminalCapabilities(8, 16, True, "#f0f0f0", "#1e1e2e"),
            render=GraphicsRenderOptions(reflow_debounce=0.01),
        )
        await app.push_screen(screen)
        await wait_for_render_settled(screen, pilot, timeout=10.0, require_frame=True)
        hint_widget = screen.query_one("#command-hint", CommandHint)

        # 1. 注释选取模式 -> 进入光标定位态：自动退出注释模式并清理角标覆层。
        await pilot.press("c")
        await pilot.pause()
        assert screen.hint_active and screen.pages.hint_overlay.active
        screen.action_enter_cursor_mode()
        await pilot.pause()
        assert not screen.hint_active and not screen.pages.hint_overlay.active
        assert screen.selection_active and screen.pages.selection_overlay.active

        # 2. 光标定位态（含挂起前缀）-> 进入注释选取模式：自动退出定位态、清前缀提示并释放选区覆层。
        await pilot.press("5", "y")
        await pilot.pause()
        assert hint_widget.display is True and screen.selection_input.has_pending
        screen.action_select_annotation()
        await pilot.pause()
        assert not screen.selection_active
        assert not screen.pages.selection_overlay.active
        assert not screen.selection_input.has_pending
        assert hint_widget.display is False
        assert screen.hint_active and screen.pages.hint_overlay.active
        await pilot.press("escape")
        await pilot.pause()

        # 3. 字号/行距/字间距/还原默认重排、窗口缩放与翻页均自动退出定位态并彻底释放位图与底图缓存。
        async def _assert_exited_and_released() -> None:
            await wait_for_render_settled(screen, pilot, timeout=10.0, require_frame=True)
            assert not screen.selection_active
            assert not screen.selection_input.has_pending
            assert hint_widget.display is False
            assert not screen.pages.selection_overlay.active
            assert all(bmp is None for bmp in screen.pages.selection_overlay.bitmaps)
            assert not screen.pages.selection_overlay._base_cache

        for trigger in (
            lambda: screen.action_font(0.1),
            lambda: screen.action_spacing(0.2),
            lambda: screen.action_letter_spacing(0.1),
            lambda: screen.action_reset_layout(),
        ):
            await pilot.press("v", "3")
            await pilot.pause()
            assert screen.selection_active and hint_widget.display is True
            trigger()
            await _assert_exited_and_released()

        # 窗口缩放触发重排同样自动收口。
        await pilot.press("v", "2")
        await pilot.pause()
        assert screen.selection_active and hint_widget.display is True
        version_before = screen.render_version
        await pilot.resize_terminal(82, 16)
        await wait_until(
            pilot,
            lambda: screen.render_version > version_before,
            description="窗口缩放触发重排",
        )
        await _assert_exited_and_released()

        # 翻页滚动同样自动收口。
        await pilot.press("v", "4")
        await pilot.pause()
        assert screen.selection_active and hint_widget.display is True
        screen.move_page(1)
        await wait_until(
            pilot,
            lambda: not screen.selection_active,
            description="翻页滚动退出光标定位态",
        )
        await _assert_exited_and_released()

        # 卸载书页时彻底收口并释放全部覆层位图。
        await pilot.press("v", "7")
        await pilot.pause()
        assert screen.selection_active and hint_widget.display is True
        await screen.dismiss(None)
        await pilot.pause()
        assert not screen.selection_active
        assert not screen.selection_input.has_pending
        assert not screen.pages.selection_overlay.active
        assert all(bmp is None for bmp in screen.pages.selection_overlay.bitmaps)
        assert not screen.pages.selection_overlay._base_cache


async def test_selection_key_repeat_coalesces_paints_and_cancels_on_exit_or_copy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同一事件循环批次连按移动键应合批为单次覆层绘制；退出或复制立即取消挂起刷新无滞后回绘。"""
    provider = _make_provider(tmp_path)
    doc = ChapterDocument(
        Book("reader", "1", "示例书"),
        Chapter("1", "第一章"),
        "<p>甲乙丙丁戊己庚辛壬癸</p><p>子丑寅卯辰巳午未申酉</p>",
        "epub",
    )
    copied: list[str] = []

    def fake_clipboard(text: str) -> ClipboardResult:
        copied.append(text)
        return ClipboardResult(ok=True, method="pbcopy")

    app = _RecordingApp()
    async with app.run_test(size=(80, 20)) as pilot:
        screen = GraphicsScreen(
            provider,
            doc,
            TerminalCapabilities(8, 16, True, "#f0f0f0", "#1e1e2e"),
            callbacks=GraphicsCallbacks(write_clipboard=fake_clipboard),
        )
        await app.push_screen(screen)
        await wait_for_render_settled(screen, pilot, timeout=10.0, require_frame=True)

        await pilot.press("v")
        await pilot.pause()
        assert screen.selection_active

        paint_calls = 0
        original_paint = screen.pages.selection_overlay.paint

        def spy_paint(*args: object, **kwargs: object) -> object:
            nonlocal paint_calls
            paint_calls += 1
            return original_paint(*args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(screen.pages.selection_overlay, "paint", spy_paint)

        # 1. 同批次连续 5 次右移合批为 1 次绘制，最终落点与状态栏准确。
        for _ in range(5):
            screen._handle_selection_key("l", "l")
        assert paint_calls == 0
        await wait_until(
            pilot,
            lambda: not screen._selection_paint_pending and paint_calls == 1,
            description="等待同批次移动合批绘制完成",
        )
        assert paint_calls == 1
        assert screen.selection.cursor_glyph is not None
        assert screen.selection.cursor_glyph.text == "己"
        assert "光标定位" in _status_text(screen)

        # 2. 同批次连按移动后紧接 Esc 退出：不产生滞后回绘，覆层与状态栏均收口。
        paint_calls = 0
        screen._handle_selection_key("j", "j")
        screen._handle_selection_key("l", "l")
        screen._handle_selection_key("escape", None)
        await pilot.pause()
        assert paint_calls == 0
        assert not screen.selection_active
        assert not screen.pages.selection_overlay.active
        assert "光标定位" not in _status_text(screen)

        # 3. 可视选区同批次扩选后紧接 y 复制：准确复制并退出，仅触发 1 次复制闪烁绘制、无滞后选区回绘。
        await pilot.press("ctrl+v")
        await pilot.pause()
        paint_calls = 0
        screen._handle_selection_key("l", "l")
        screen._handle_selection_key("l", "l")
        screen._handle_selection_key("y", "y")
        await pilot.pause()
        assert copied == ["甲乙丙"]
        assert paint_calls == 1
        assert not screen.selection_active
        assert screen.pages.selection_overlay.active
        assert "可视选区" not in _status_text(screen)
        await wait_until(
            pilot,
            lambda: not screen.pages.selection_overlay.active,
            timeout=2.0,
            description="等待复制闪烁自然结束",
        )
        assert paint_calls == 1


async def test_cursor_mode_motion_and_word_object_yank_e2e(tmp_path: Path) -> None:
    """端到端验证图形阅读页光标定位态按 yw / yiw / y$ 写入剪贴板、弹出提示并退回普通阅读态。"""
    provider = _make_provider(tmp_path)
    doc = ChapterDocument(
        Book("reader", "1", "示例书"),
        Chapter("1", "第一章"),
        "<p>你好，世界！hello world.</p><p>次段正文</p>",
        "epub",
    )
    copied: list[str] = []

    def fake_copy(text: str) -> ClipboardResult:
        copied.append(text)
        return ClipboardResult(ok=True, method="pbcopy")

    app = _RecordingApp()
    async with app.run_test(size=(80, 20)) as pilot:
        screen = GraphicsScreen(
            provider,
            doc,
            TerminalCapabilities(8, 16, True, "#f0f0f0", "#1e1e2e"),
            callbacks=GraphicsCallbacks(write_clipboard=fake_copy),
        )
        await app.push_screen(screen)
        await wait_for_render_settled(screen, pilot, timeout=10.0, require_frame=True)

        # 1. yw 复制当前中文子句并退出普通态。
        await pilot.press("v", "y", "w")
        await pilot.pause()
        assert copied[-1] == "你好"
        assert not screen.selection_active
        assert any(msg == "已复制至剪贴板" for msg, _ in app.notices)

        # 2. 跳至 "hello" 后按 yiw 复制当前英文词。
        app.notices.clear()
        await pilot.press("v", "4", "w", "y", "i", "w")
        await pilot.pause()
        assert copied[-1] == "hello"
        assert not screen.selection_active
        assert any(msg == "已复制至剪贴板" for msg, _ in app.notices)

        # 3. 跳至 "hello" 后按 y$ 复制至行尾。
        app.notices.clear()
        await pilot.press("v", "4", "w", "y", "$")
        await pilot.pause()
        assert copied[-1] == "hello world."
        assert not screen.selection_active
        assert any(msg == "已复制至剪贴板" for msg, _ in app.notices)


async def test_copy_flashes_yanked_region_in_ansi_blue_and_clears_on_timeout_or_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """复制成功应在复制区域以实底 ansi_blue 短暂闪烁 180ms 后自动清理，失败不闪烁，期间按键或滚动立即打断。"""
    provider = _make_provider(tmp_path)
    doc = ChapterDocument(
        Book("reader", "1", "示例书"),
        Chapter("1", "第一章"),
        "<p>第一行甲乙 hello world</p><p>第二行丙丁</p>",
        "epub",
    )
    copied: list[str] = []
    should_succeed = True

    def fake_copy(text: str) -> ClipboardResult:
        if not should_succeed:
            return ClipboardResult(ok=False, method="none", error="剪贴板不可用")
        copied.append(text)
        return ClipboardResult(ok=True, method="pbcopy")

    timers = ManualTimerController.patch_widget_timers(monkeypatch, GraphicsScreen)
    app = _RecordingApp()
    async with app.run_test(size=(80, 20)) as pilot:
        screen = GraphicsScreen(
            provider,
            doc,
            TerminalCapabilities(8, 16, True, "#f0f0f0", "#1e1e2e", ansi_blue="#1a5fb4"),
            callbacks=GraphicsCallbacks(write_clipboard=fake_copy),
        )
        await app.push_screen(screen)
        await wait_for_render_settled(screen, pilot, timeout=10.0, require_frame=True)

        # 1. 光标态 yy / yw / yiw / yip 复制成功：均触发实底 ansi_blue 闪烁，180ms 定时器到期后自动清空。
        for keys in (("v", "y", "y"), ("v", "y", "w"), ("v", "y", "i", "w"), ("v", "y", "i", "p")):
            await pilot.press(*keys)
            await pilot.pause()
            assert not screen.selection_active
            assert screen.pages.selection_overlay.active
            flash_timers = [t for t in timers.pending if t.name == "yank-flash"]
            assert len(flash_timers) == 1
            assert flash_timers[0].delay == pytest.approx(YANK_FLASH_DURATION_SECONDS)
            bitmap = screen.pages.selection_overlay.bitmaps[0]
            assert bitmap is not None
            # 确认覆层位图确实绘出了实底 ansi_blue (0x1a, 0x5f, 0xb4, 255) 像素。
            palette = bitmap.getcolors(maxcolors=bitmap.width * bitmap.height)
            assert palette is not None
            assert any(color == (0x1A, 0x5F, 0xB4, 255) for _, color in palette)
            assert await timers.flush(pilot, name="yank-flash") == 1
            assert not screen.pages.selection_overlay.active
            assert screen._yank_flash_timer is None

        # 2. 剪贴板失败：不触发闪烁且留在选区态。
        should_succeed = False
        await pilot.press("ctrl+v", "l", "y")
        await pilot.pause()
        assert screen.selection_active
        assert not any(t.name == "yank-flash" for t in timers.pending)

        # 3. 可视选区 y 复制成功并在闪烁期间立刻按 v 重进光标态：立即打断闪烁且不吞掉按键。
        should_succeed = True
        await pilot.press("y")
        await pilot.pause()
        assert copied[-1] == "第一"
        assert not screen.selection_active
        assert screen.pages.selection_overlay.active
        assert any(t.name == "yank-flash" for t in timers.pending)

        await pilot.press("v")
        await pilot.pause()
        assert screen.selection_active
        assert screen.pages.selection_overlay.active
        assert not any(t.name == "yank-flash" for t in timers.pending)
        await pilot.press("escape")
        await pilot.pause()

        # 4. 闪烁期间直接卸载屏幕应干净清理覆层且不留悬挂定时器。
        await pilot.press("v", "y", "y")
        await pilot.pause()
        assert screen.pages.selection_overlay.active
        assert any(t.name == "yank-flash" for t in timers.pending)
        await app.pop_screen()
        await pilot.pause()
        assert not screen.pages.selection_overlay.active
        assert not any(t.name == "yank-flash" for t in timers.pending)
