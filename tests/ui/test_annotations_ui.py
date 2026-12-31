"""图形书页下的注释端到端冒烟、跳转进度不变量接线与 Ghostty 图像释放测试。"""

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image, ImageChops, ImageFont
from support.ui_harness import wait_for_render_settled, wait_until
from textual.app import App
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
    now = [100.0]
    app = App[None]()
    async with app.run_test(size=(90, 26)) as pilot:
        screen = GraphicsScreen(
            provider,
            document,
            TerminalCapabilities(8, 16, True),
            session=GraphicsSessionOptions(reading_clock=ReadingClock(lambda: now[0])),
        )
        await app.push_screen(screen)
        await wait_for_render_settled(screen, pilot, timeout=15.0, require_frame=True)

        await pilot.press("c")
        await pilot.pause()
        assert screen.hint_active is True
        assert list(screen.hint_targets) == ["1", "2"]
        assert screen.pages.hint_overlay.active
        page_widget = screen.pages.images[0]
        hint_widget = screen.pages.hint_overlay.slots[0]
        top_widget, _ = screen.get_widget_at(page_widget.region.x + 2, page_widget.region.y + 2)
        assert top_widget is hint_widget
        mode_bar = screen.query_one("#graphics-mode-status", Static)
        assert "选取注释" in str(mode_bar.render())
        assert "选取注释" not in str(screen.query_one("#graphics-status", Static).render())
        assert mode_bar.region.y >= screen.query_one("#graphics-body").region.bottom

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
        now[0] += 1.0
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
        await wait_for_render_settled(screen, pilot, timeout=15.0, require_frame=True)
        assert screen.current_page == 0
        initial_saved = store.load("reader", "1", "2")
        initial_pending = store.pending_position("reader", "1")
        assert initial_saved is not None

        # 跳转到尾注页后状态栏提示返回，且持久进度与待同步位置保持不变。
        await pilot.press("c")
        await pilot.pause()
        await pilot.press("1")
        await wait_until(
            pilot,
            lambda: (
                not screen.rendering
                and screen.current_page == 2
                and screen.displayed_frame is not None
            ),
            timeout=15.0,
            description="注释跳转至第 3 页尾注并完成展示",
        )
        assert "可按 Ctrl+o 返回" in str(screen.query_one("#graphics-mode-status", Static).render())
        assert "可按 Ctrl+o 返回" not in str(screen.query_one("#graphics-status", Static).render())
        assert store.load("reader", "1", "2") == initial_saved
        assert store.pending_position("reader", "1") == initial_pending

        # Ctrl+o 返回原始阅读页后清空栈，且持久进度未被尾注污染。
        await pilot.press("ctrl+o")
        await wait_until(
            pilot,
            lambda: (
                not screen.rendering
                and screen.current_page == 0
                and screen.displayed_frame is not None
            ),
            timeout=15.0,
            description="按 Ctrl+o 返回原始第 1 页并完成展示",
        )
        assert screen.jump_stack == ()
        assert "可按 Ctrl+o 返回" not in str(
            screen.query_one("#graphics-mode-status", Static).render()
        )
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
        await wait_for_render_settled(screen, pilot, timeout=15.0, require_frame=True)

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
            await wait_until(
                pilot,
                lambda: screen.hint_active and screen.pages.hint_overlay.active,
                description=f"第 {cycle} 轮进入双字母注释选取模式",
            )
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
            await wait_until(
                pilot,
                lambda: "a" in str(screen.query_one("#graphics-mode-status", Static).render()),
                description=f"第 {cycle} 轮显示双字母首键前缀",
            )
            await pilot.pause()
            monkeypatch.setattr(tgp_mod, "_send_tgp_message", orig_receive)
            assert tgp_during_prefix == [], (
                f"第 {cycle} 轮双字母首按触发了图像删改/重传：{tgp_during_prefix}"
            )
            await pilot.press(second)
            await wait_until(
                pilot,
                lambda: isinstance(app.screen, AnnotationModal),
                description=f"第 {cycle} 轮打开注释弹窗",
            )
            assert isinstance(app.screen, AnnotationModal)
            await pilot.press("escape")
            await wait_until(
                pilot,
                lambda: (
                    app.screen_stack[-1] is screen
                    and not screen.pages.hint_overlay.active
                    and len(live_store) <= 3
                ),
                description=f"第 {cycle} 轮关闭注释弹窗并释放角标图像",
            )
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
        await wait_for_render_settled(screen, pilot, timeout=15.0, require_frame=True)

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
            await wait_for_render_settled(screen, pilot, timeout=15.0, require_frame=True)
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
            await wait_for_render_settled(screen, pilot, timeout=15.0, require_frame=True)
        assert round(screen.font_size) < base_font_px

        await pilot.press("c")
        await pilot.pause()
        zoomed_out_bitmap = screen.pages.hint_overlay.bitmaps[0]
        out_left, out_top, out_right, out_bottom = _badge_bbox(
            screen.session.directory / "page-0.png", zoomed_out_bitmap
        )
        assert (out_bottom - out_top) < base_height
        assert (out_right - out_left) < base_width


async def test_annotation_overlay_tgp_defers_delete_until_after_refresh_and_supports_immediate_clear(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AnnotationOverlay 重绘与隐藏须在刷新后再释放旧图，clear(immediate=True) 须同步释放。"""
    import textual_image.renderable.tgp as tgp_mod
    import textual_image.widget as ti_widget
    from textual.app import ComposeResult
    from textual.containers import Vertical

    from weread_cli.core.annotations import Annotation
    from weread_cli.ui import annotation_overlay as ao_mod
    from weread_cli.ui.annotation_overlay import AnnotationOverlay

    events: list[tuple[str, int | None]] = []

    def fake_send_tgp(*, payload: str | None = None, **kwargs: object) -> None:
        del payload
        action = kwargs.get("a")
        img_id = kwargs.get("i") or kwargs.get("I")
        id_int = int(img_id) if isinstance(img_id, int) else None
        if action in {"p", "d"}:
            events.append((str(action), id_int))

    fake_cell = type("CellSize", (), {"width": 10, "height": 20})()
    monkeypatch.setattr(tgp_mod, "_send_tgp_message", fake_send_tgp)
    monkeypatch.setattr(tgp_mod, "get_cell_size", lambda: fake_cell)
    monkeypatch.setattr(ti_widget._base, "get_cell_size", lambda: fake_cell)
    monkeypatch.setattr(ao_mod, "Image", ti_widget.TGPImage)

    page_path = tmp_path / "page-0.png"
    Image.new("RGBA", (200, 100), (0, 0, 0, 0)).save(page_path)

    note1 = Annotation(
        annotation_id="n1",
        kind="popup",
        page=0,
        x=20.0,
        top=10.0,
        width=16.0,
        height=16.0,
        text="注释一",
    )
    note2 = Annotation(
        annotation_id="n2",
        kind="popup",
        page=0,
        x=60.0,
        top=30.0,
        width=16.0,
        height=16.0,
        text="注释二",
    )

    overlay = AnnotationOverlay()

    class _OverlayApp(App[None]):
        def compose(self) -> ComposeResult:
            yield Vertical(*overlay.slots)

    async with _OverlayApp().run_test(size=(40, 10)) as pilot:
        overlay.paint(
            {0: [("1", note1)]},
            {0: page_path},
            page_rows=5,
            font_size=14,
            foreground="#ffffff",
            background="#101820",
            page_width_cols=20,
            page_offsets={0: (0, 0)},
        )
        await wait_until(
            pilot,
            lambda: any(action == "p" for action, _ in events),
            description="等待首次角标图像放置事件",
        )
        first_bitmap = overlay.bitmaps[0]
        first_id = next(img_id for action, img_id in events if action == "p")
        events.clear()

        # 重绘替换：paint 返回后绝不能同步发出 a=d；下一帧上屏后先 a=p 再 a=d 且关闭旧位图。
        overlay.paint(
            {0: [("2", note2)]},
            {0: page_path},
            page_rows=5,
            font_size=14,
            foreground="#ffffff",
            background="#101820",
            page_width_cols=20,
            page_offsets={0: (0, 0)},
        )
        assert overlay.slots[0].display is True
        assert not any(action == "d" for action, _ in events)
        await wait_until(
            pilot,
            lambda: any(action == "d" and img_id == first_id for action, img_id in events),
            description="等待重绘后旧角标延迟删除事件",
        )
        placed_idx = next(idx for idx, (action, _) in enumerate(events) if action == "p")
        deleted_idx = next(
            idx
            for idx, (action, img_id) in enumerate(events)
            if action == "d" and img_id == first_id
        )
        assert placed_idx < deleted_idx
        with pytest.raises((ValueError, AttributeError)):
            first_bitmap.getpixel((0, 0))

        # 退出 clear()：延迟到隐藏帧刷新后再删图。
        second_id = events[placed_idx][1]
        events.clear()
        overlay.clear()
        assert not overlay.active
        assert overlay.bitmaps == []
        assert not any(action == "d" for action, _ in events)
        await wait_until(
            pilot,
            lambda: ("d", second_id) in events,
            description="等待退出 clear 后延迟删除角标图像",
        )
        assert ("d", second_id) in events

        # 重新绘制后 clear(immediate=True)：同步立即删图（卸载收口路径）。
        events.clear()
        overlay.paint(
            {0: [("1", note1)]},
            {0: page_path},
            page_rows=5,
            font_size=14,
            foreground="#ffffff",
            background="#101820",
            page_width_cols=20,
            page_offsets={0: (0, 0)},
        )
        await wait_until(
            pilot,
            lambda: any(action == "p" for action, _ in events),
            description="等待重新绘制角标图像放置事件",
        )
        third_id = next(img_id for action, img_id in events if action == "p")
        events.clear()
        overlay.clear(immediate=True)
        assert ("d", third_id) in events


async def test_annotation_modal_scrolls_to_bottom_without_bottom_clipping() -> None:
    """长注释触发 max-height 限高时，正文滚动区不得溢出对话框内容区且按 G 后末行完整可见。"""

    def _flat_screen_text(app: App[None]) -> str:
        strips = app.screen._compositor.render_strips(app.screen.size)
        return "".join(strip.text.strip(" │╭╮╰╯─┃▐▎") for strip in strips)

    # 短注释仍按内容自适应高度，不强行撑满 75% 上限。
    short_app = App[None]()
    async with short_app.run_test(size=(80, 16)) as pilot:
        modal = AnnotationModal("国家：指天子。")
        await short_app.push_screen(modal)
        await pilot.pause()
        dialog = modal.query_one("#annotation-dialog")
        body = modal.query_one("#annotation-body", VimScroll)
        assert dialog.region.height < 12
        assert body.region.bottom <= dialog.content_region.bottom
        assert body.max_scroll_y == 0
        assert "国家：指天子。" in _flat_screen_text(short_app)

    # 还原 16 行终端下超过弹窗可视高度的连续长注释：此前 max-height: 1fr 忽略标题占位导致末两行截断且无法滚动。
    wrapped_note = (
        "“管仲谓桓公曰……忘槛车”句：春秋齐襄公统治时期，政局不稳，鲍叔牙随同公子小白逃到莒国。"
        "襄公被杀，管仲与召忽随同公子纠逃到鲁国。管仲曾在小白回国途中伏击小白，射中小白的带钩。"
        "结果小白抢先回国为君，就是齐桓公。桓公逼鲁杀死公子纠，召忽自杀，管仲被囚，用槛车送回齐国。"
        "桓公任之为相，辅佐桓公称霸诸侯。此言应常想困窘苦难之时，以使自己慎而不骄，永有天下。"
    )
    compact_app = App[None]()
    async with compact_app.run_test(size=(80, 16)) as pilot:
        modal = AnnotationModal(wrapped_note)
        await compact_app.push_screen(modal)
        await pilot.pause()
        dialog = modal.query_one("#annotation-dialog")
        title = modal.query_one("#annotation-title", Static)
        body = modal.query_one("#annotation-body", VimScroll)
        assert body.region.bottom <= dialog.content_region.bottom
        assert not title.region.overlaps(body.region)
        assert body.max_scroll_y > 0
        assert "管仲谓桓公曰" in _flat_screen_text(compact_app)

        await pilot.press("G")
        await pilot.pause()
        assert body.scroll_y == body.max_scroll_y
        bottom_text = _flat_screen_text(compact_app)
        assert "注释" in bottom_text
        assert "永有天下。" in bottom_text

    # 常规 24 行终端下的多行长注释滚到底部时，末行同样完整可见。
    multiline_note = "\n".join(f"第{index:02d}行注释内容" for index in range(1, 21))
    tall_app = App[None]()
    async with tall_app.run_test(size=(80, 24)) as pilot:
        modal = AnnotationModal(multiline_note)
        await tall_app.push_screen(modal)
        await pilot.pause()
        dialog = modal.query_one("#annotation-dialog")
        body = modal.query_one("#annotation-body", VimScroll)
        assert body.region.bottom <= dialog.content_region.bottom
        assert body.max_scroll_y > 0

        await pilot.press("G")
        await pilot.pause()
        assert body.scroll_y == body.max_scroll_y
        assert "第20行注释内容" in _flat_screen_text(tall_app)


async def test_annotation_modal_switches_items_with_hjkl_arrows_and_resets_scroll() -> None:
    """注释弹窗支持 h/l 与左右方向键切换、显示 序号/总数、边界不循环，并在切换时复位滚动条。"""
    long_first = "\n".join(f"第一条第{index:02d}行注释" for index in range(1, 25))
    items = [long_first, "第二条简短注释", "第三条末尾注释"]
    activity_count = 0

    def record_activity() -> None:
        nonlocal activity_count
        activity_count += 1

    app = App[None]()
    async with app.run_test(size=(80, 20)) as pilot:
        modal = AnnotationModal(items[0], items=items, index=0, activity=record_activity)
        await app.push_screen(modal)
        await pilot.pause()

        title = modal.query_one("#annotation-title", Static)
        content = modal.query_one("#annotation-content", Static)
        body = modal.query_one("#annotation-body", VimScroll)

        assert str(title.render()) == "注释 1/3"
        assert "第一条第01行注释" in str(content.render())

        # 首条按 h/left 停在边界不循环。
        await pilot.press("h")
        await pilot.pause()
        assert str(title.render()) == "注释 1/3"
        await pilot.press("left")
        await pilot.pause()
        assert str(title.render()) == "注释 1/3"

        # 向下滚动后再按 l 切换下一条，应重置滚动位置回顶部。
        await pilot.press("G")
        await pilot.pause()
        assert body.scroll_offset.y > 0

        before_activity = activity_count
        await pilot.press("l")
        await pilot.pause()
        assert str(title.render()) == "注释 2/3"
        assert str(content.render()) == "第二条简短注释"
        assert body.scroll_offset.y == 0
        assert activity_count > before_activity

        # 按 right 切到末条，再按 right/l 停在边界不循环。
        await pilot.press("right")
        await pilot.pause()
        assert str(title.render()) == "注释 3/3"
        assert str(content.render()) == "第三条末尾注释"
        await pilot.press("right")
        await pilot.pause()
        assert str(title.render()) == "注释 3/3"
        await pilot.press("l")
        await pilot.pause()
        assert str(title.render()) == "注释 3/3"

        # 按 left 和 h 依次切回第一条。
        await pilot.press("left")
        await pilot.pause()
        assert str(title.render()) == "注释 2/3"
        await pilot.press("h")
        await pilot.pause()
        assert str(title.render()) == "注释 1/3"
        assert "第一条第01行注释" in str(content.render())

    # 单条注释默认显示 1/1。
    single_app = App[None]()
    async with single_app.run_test(size=(80, 20)) as pilot:
        single_modal = AnnotationModal("唯一一条注释")
        await single_app.push_screen(single_modal)
        await pilot.pause()
        assert str(single_modal.query_one("#annotation-title", Static).render()) == "注释 1/1"


async def test_graphics_screen_annotation_modal_cycles_only_visible_popup_annotations(
    tmp_path: Path,
) -> None:
    """视口同时存在 popup 与 jump 注释时，弹窗仅在可见 popup 注释间切换且编号准确。"""
    provider = _make_provider(tmp_path)
    source = (
        '<p>正文一<img alt="弹窗注释一" class="qqreader-footnote" src="../Images/note.png"/>'
        '正文二<a href="#endnote-1"><sup>[跳]</sup></a>'
        '正文三<img alt="弹窗注释二" class="qqreader-footnote" src="../Images/note.png"/></p>'
        '<p id="endnote-1" style="break-before: page;">尾注目标页。</p>'
    )
    document = ChapterDocument(
        Book("reader", "1", "测试书"), Chapter("2", "第一章"), source, "epub"
    )
    app = App[None]()
    async with app.run_test(size=(90, 26)) as pilot:
        screen = GraphicsScreen(provider, document, TerminalCapabilities(8, 16, True))
        await app.push_screen(screen)
        await wait_for_render_settled(screen, pilot, timeout=15.0, require_frame=True)

        # 视口内有 3 个角标：1(popup)、2(jump)、3(popup)；按 3 打开第二条 popup。
        await pilot.press("c")
        await pilot.pause()
        assert list(screen.hint_targets) == ["1", "2", "3"]
        await pilot.press("3")
        await pilot.pause()
        assert isinstance(app.screen, AnnotationModal)
        modal = app.screen
        assert str(modal.query_one("#annotation-title", Static).render()) == "注释 2/2"
        assert str(modal.query_one("#annotation-content", Static).render()) == "弹窗注释二"

        # 按 h 切回第一条 popup，跳过中间的 jump 注释。
        await pilot.press("h")
        await pilot.pause()
        assert str(modal.query_one("#annotation-title", Static).render()) == "注释 1/2"
        assert str(modal.query_one("#annotation-content", Static).render()) == "弹窗注释一"


def test_help_sections_include_annotation_modal_switch_binding() -> None:
    """图形阅读帮助节包含注释弹窗内 h/l 与方向键切换注释的快捷键说明。"""
    from weread_cli.ui.keybindings import build_help_sections

    graphics_section = next(
        section for section in build_help_sections() if section.module_id == "graphics"
    )
    assert any(
        entry.key == "h/l 或 ←/→" and "注释弹窗" in entry.description
        for entry in graphics_section.entries
    )
