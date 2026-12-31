"""锁定 textual-image 尺寸缓存的兼容契约。"""

from contextlib import suppress
from typing import Any

import pytest
from textual.geometry import Size
from textual_image import _terminal

from weread_cli.terminal import terminal


def test_ioctl_refresh_updates_image_cache_without_reading_input(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """monkeypatch 只替换系统尺寸及输入边界，运行中的刷新不能读取标准输入。"""
    monkeypatch.setattr(
        _terminal.get_cell_size, "_result", _terminal.CellSize(8, 16), raising=False
    )
    monkeypatch.setattr(terminal, "get_tiocgwinsz", lambda: (30, 80, 960, 720))

    def forbidden_input(*args: Any, **kwargs: Any) -> Any:
        """args/kwargs 代表终端查询参数，此路径不允许被运行中的刷新调用。"""
        raise AssertionError("刷新尺寸时不得读取终端输入")

    monkeypatch.setattr(_terminal, "read", forbidden_input)
    monkeypatch.setattr(_terminal, "capture_terminal_response", forbidden_input)
    result = terminal.refresh_terminal_capabilities()
    assert result is not None
    assert (result.cell_width, result.cell_height) == (12, 24)
    assert _terminal.get_cell_size() == _terminal.CellSize(12, 24)


def test_unknown_pixel_size_keeps_existing_image_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """monkeypatch 固定既有有效缓存；未知像素不能破坏已知单元格尺寸。"""
    monkeypatch.setattr(
        _terminal.get_cell_size, "_result", _terminal.CellSize(8, 16), raising=False
    )
    monkeypatch.setattr(terminal, "get_tiocgwinsz", lambda: (30, 80, 0, 0))
    assert terminal.refresh_terminal_capabilities(Size(80, 30), Size(0, 0)) is None
    assert _terminal.get_cell_size() == _terminal.CellSize(8, 16)


def test_tgp_cleanup_sends_spec_compliant_delete_and_frees_image_data(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Kitty 图像清理必须发送 a=d,d=I,i=<id>,q=2 以真正释放终端图像存储，避免泄漏淘汰书页。"""
    from PIL import Image as PillowImage
    from textual_image.renderable import tgp

    sent: list[dict[str, Any]] = []
    monkeypatch.setattr(tgp, "_send_tgp_message", lambda **kwargs: sent.append(kwargs))

    renderable = tgp.Image(PillowImage.new("RGBA", (8, 8), (0, 0, 0, 0)))
    renderable.terminal_image_id = 123456
    renderable.cleanup()

    assert renderable.terminal_image_id is None
    assert sent == [{"a": "d", "d": "I", "i": 123456, "q": 2}]


def test_set_and_override_terminal_cell_size_restores_previous_state() -> None:
    """公开单元格尺寸接缝应更新能力缓存、拒绝非法值并在退出覆写作用域后还原原状态。"""
    with terminal.override_terminal_cell_size(8, 16):
        caps = terminal.terminal_capabilities()
        assert (caps.cell_width, caps.cell_height) == (8, 16)

        with terminal.override_terminal_cell_size(10, 20):
            inner = terminal.terminal_capabilities()
            assert (inner.cell_width, inner.cell_height) == (10, 20)
            terminal.set_terminal_cell_size(12, 24)
            updated = terminal.terminal_capabilities()
            assert (updated.cell_width, updated.cell_height) == (12, 24)

        restored = terminal.terminal_capabilities()
        assert (restored.cell_width, restored.cell_height) == (8, 16)

    with pytest.raises(ValueError):
        terminal.set_terminal_cell_size(0, 16)
    with pytest.raises(ValueError):
        terminal.set_terminal_cell_size(8, -1)


def test_tgp_transport_routes_through_active_driver_writer_thread_and_falls_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """活跃非 headless 驱动存在 _writer_thread 时 TGP 序列应走 driver.write；否则安全回退 sys.__stdout__。"""
    import io

    from textual._context import active_app
    from textual_image.renderable import tgp

    terminal.patch_tgp_transport()

    stdout_buf = io.StringIO()
    monkeypatch.setattr("sys.__stdout__", stdout_buf)

    # 1. 活跃非 headless driver 且已启动 _writer_thread：经 driver.write 串行入队，不直写 __stdout__。
    driver_writes: list[str] = []

    class _FakeLiveDriver:
        is_headless = False
        _writer_thread = object()

        def write(self, data: str) -> None:
            driver_writes.append(data)

    class _FakeApp:
        def __init__(self, driver: object) -> None:
            self._driver = driver

    token = active_app.set(_FakeApp(_FakeLiveDriver()))  # type: ignore[arg-type]
    try:
        tgp._send_tgp_message(a="d", d="I", i=42, q=2)
    finally:
        active_app.reset(token)

    assert driver_writes == ["\x1b_Ga=d,d=I,i=42,q=2\x1b\\"]
    assert stdout_buf.getvalue() == ""

    # 2. headless driver：回退到 sys.__stdout__。
    class _FakeHeadlessDriver:
        is_headless = True
        _writer_thread = None

        def write(self, data: str) -> None:
            raise AssertionError("headless driver 不应接管 TGP 输出")

    token = active_app.set(_FakeApp(_FakeHeadlessDriver()))  # type: ignore[arg-type]
    try:
        tgp._send_tgp_message(a="p", i=7, c=2, r=3, U=1, q=2)
    finally:
        active_app.reset(token)

    assert stdout_buf.getvalue() == "\x1b_Ga=p,i=7,c=2,r=3,U=1,q=2\x1b\\"

    # 3. 无活跃 app（启动期探测场景）：回退到 sys.__stdout__。
    stdout_buf.truncate(0)
    stdout_buf.seek(0)
    tgp._send_tgp_message(i=9, f=100, m=0, payload="AAAA", q=2)
    assert stdout_buf.getvalue() == "\x1b_Gi=9,f=100,m=0,q=2;AAAA\x1b\\"


def test_pixeldata_fast_path_skips_identity_resize_and_scales_different_size(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PixelData.scaled 在目标尺寸与源图 1:1 相等时直接返回自身跳过 resize，异尺寸正常缩放且可编码 PNG。"""
    import base64
    import io

    from PIL import Image as PillowImage
    from textual_image._pixeldata import PixelData

    terminal.patch_pixeldata_fast_path()

    src = PillowImage.new("RGBA", (32, 24), (10, 20, 30, 255))
    pixel_data = PixelData(src)

    resize_calls = 0
    original_resize = PillowImage.Image.resize

    def spy_resize(
        self: PillowImage.Image, size: tuple[int, int], *args: Any, **kwargs: Any
    ) -> Any:
        nonlocal resize_calls
        resize_calls += 1
        return original_resize(self, size, *args, **kwargs)

    monkeypatch.setattr(PillowImage.Image, "resize", spy_resize)

    same = pixel_data.scaled(32, 24)
    assert same is pixel_data
    assert resize_calls == 0

    different = pixel_data.scaled(16, 12)
    assert different is not pixel_data
    assert (different.width, different.height) == (16, 12)
    assert resize_calls >= 1

    raw_png = base64.b64decode(pixel_data.to_base64())
    with PillowImage.open(io.BytesIO(raw_png)) as decoded:
        assert decoded.size == (32, 24)
        assert decoded.getpixel((0, 0)) == (10, 20, 30, 255)


def _analyze_tgp_pty_wire(raw: bytes) -> tuple[list[tuple[str, str]], int, int, int, set[int]]:
    """解析真实 PTY 主端字节流，检测跨流交错、UTF-8/ESC 撕裂、同步帧内插入 APC 及过早删图。"""
    from textual_image.renderable import tgp as tgp_mod

    diacritic_to_num = {cp: idx for idx, cp in enumerate(tgp_mod._NUMBER_TO_DIACRITIC)}
    anomalies: list[tuple[str, str]] = []
    live_images: set[int] = set()
    displayed_ids: set[int] = set()
    pending_frame_ids: set[int] = set()
    decoded_frame_ids: set[int] = set()
    in_sync = False
    sync_frames = 0
    placements = 0
    deletes = 0
    current_fg: tuple[int, int, int] | None = None
    expecting_diacritics = 0

    state = "NORMAL"
    buf = bytearray()
    i = 0
    n = len(raw)

    def handle_csi(payload: bytes) -> None:
        nonlocal in_sync, sync_frames, current_fg, displayed_ids
        text = payload.decode("ascii", errors="replace")
        if text == "?2026h":
            in_sync = True
            pending_frame_ids.clear()
            return
        if text == "?2026l":
            in_sync = False
            sync_frames += 1
            for img_id in pending_frame_ids:
                if img_id not in live_images:
                    anomalies.append(("ORPHAN_AT_SYNC_END", f"img={img_id}"))
            displayed_ids = set(pending_frame_ids)
            return
        if text.endswith("m"):
            params = text[:-1].split(";")
            idx = 0
            while idx < len(params):
                p = params[idx]
                if p in ("", "0", "39"):
                    current_fg = None
                    idx += 1
                elif p == "38" and idx + 4 < len(params) and params[idx + 1] == "2":
                    with suppress(ValueError):
                        current_fg = (
                            int(params[idx + 2]),
                            int(params[idx + 3]),
                            int(params[idx + 4]),
                        )
                    idx += 5
                else:
                    idx += 1

    def handle_apc(payload: bytes) -> None:
        nonlocal placements, deletes
        if not payload.startswith(b"G"):
            return
        if in_sync:
            anomalies.append(("APC_INSIDE_SYNC_FRAME", payload[:40].decode("ascii", "replace")))
        header = payload[1:].split(b";", 1)[0].decode("ascii", errors="replace")
        kv = dict(part.split("=", 1) for part in header.split(",") if "=" in part)
        action = kv.get("a", "t")
        img_id_str = kv.get("i")
        img_id = int(img_id_str) if img_id_str and img_id_str.isdigit() else None
        if action == "d" and img_id is not None:
            deletes += 1
            live_images.discard(img_id)
            if img_id in displayed_ids:
                anomalies.append(("PREMATURE_DELETE_VISIBLE_IMAGE", f"img={img_id}"))
            elif img_id in pending_frame_ids:
                anomalies.append(("PREMATURE_DELETE_PENDING_IMAGE", f"img={img_id}"))
        elif action == "p" and img_id is not None:
            placements += 1
            live_images.add(img_id)
        elif img_id is not None:
            live_images.add(img_id)

    while i < n:
        b = raw[i]
        if state == "NORMAL":
            if b == 0x1B:
                if expecting_diacritics > 0:
                    anomalies.append(("SPLIT_PLACEHOLDER_CLUSTER", f"esc@{i}"))
                    expecting_diacritics = 0
                state = "ESC"
                buf.clear()
                i += 1
                continue
            if b < 0x80:
                if expecting_diacritics > 0:
                    anomalies.append(("SPLIT_PLACEHOLDER_CLUSTER", f"ascii@{i}"))
                    expecting_diacritics = 0
                i += 1
                continue
            if (b & 0xE0) == 0xC0:
                seq_len = 2
            elif (b & 0xF0) == 0xE0:
                seq_len = 3
            elif (b & 0xF8) == 0xF0:
                seq_len = 4
            else:
                anomalies.append(("BROKEN_UTF8", f"lead=0x{b:02x}@{i}"))
                expecting_diacritics = 0
                i += 1
                continue
            try:
                ch = raw[i : i + seq_len].decode("utf-8")
            except UnicodeDecodeError:
                anomalies.append(("BROKEN_UTF8", f"decode@{i}"))
                expecting_diacritics = 0
                i += 1
                continue
            cp = ord(ch)
            if cp == 0x10EEEE:
                if expecting_diacritics > 0:
                    anomalies.append(("SPLIT_PLACEHOLDER_CLUSTER", f"nested@{i}"))
                expecting_diacritics = 3
            elif expecting_diacritics > 0:
                expecting_diacritics -= 1
                if expecting_diacritics == 0 and current_fg is not None:
                    r, g, bl = current_fg
                    msb = diacritic_to_num.get(cp, 0)
                    frame_id = (msb << 24) | (r << 16) | (g << 8) | bl
                    pending_frame_ids.add(frame_id)
                    decoded_frame_ids.add(frame_id)
            i += seq_len
            continue
        if state == "ESC":
            if b == ord("["):
                state = "CSI"
                buf.clear()
            elif b == ord("_"):
                state = "APC"
                buf.clear()
            elif b == ord("]"):
                state = "OSC"
                buf.clear()
            else:
                state = "NORMAL"
            i += 1
            continue
        if state == "CSI":
            if b == 0x1B:
                anomalies.append(("CSI_INTERRUPTED_BY_ESC", f"offset={i}"))
                state = "ESC"
                buf.clear()
                i += 1
                continue
            buf.append(b)
            if 0x40 <= b <= 0x7E:
                handle_csi(bytes(buf))
                state = "NORMAL"
            i += 1
            continue
        if state == "APC":
            if b == 0x1B:
                if i + 1 < n and raw[i + 1] == ord("\\"):
                    handle_apc(bytes(buf))
                    state = "NORMAL"
                    i += 2
                    continue
                anomalies.append(("APC_INTERRUPTED_BY_ESC", f"offset={i}"))
                state = "ESC"
                buf.clear()
                i += 1
                continue
            buf.append(b)
            i += 1
            continue
        if state == "OSC":
            if b == 0x07:
                state = "NORMAL"
            elif b == 0x1B and i + 1 < n and raw[i + 1] == ord("\\"):
                state = "NORMAL"
                i += 2
                continue
            i += 1

    return anomalies, sync_frames, placements, deletes, decoded_frame_ids


def test_real_pty_tgp_single_stream_has_zero_wire_corruption_or_premature_delete(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真实 macOS PTY 集成回归：快速光标跳转下单一 WriterThread 流不得出现字节流撕裂、同步帧内 APC 或过早删图。"""
    import asyncio
    import os
    import pty
    import select
    import sys
    import termios
    import threading
    import time

    from PIL import Image as PillowImage
    from PIL import ImageDraw
    from textual.app import App, ComposeResult
    from textual.containers import Vertical
    from textual.drivers.linux_driver import LinuxDriver
    from textual_image import widget as ti_widget
    from textual_image.renderable import tgp as tgp_mod

    import weread_cli.ui.selection_overlay as overlay_module
    from weread_cli.reading.text_selection import SelectionGlyph, SelectionLine
    from weread_cli.ui.selection_overlay import PageSelectionRender, SelectionOverlay

    terminal.patch_graphics_runtime()
    monkeypatch.setattr(overlay_module, "Image", ti_widget.TGPImage)
    fake_cell = _terminal.CellSize(10, 20)
    monkeypatch.setattr(tgp_mod, "get_cell_size", lambda: fake_cell)
    monkeypatch.setattr(ti_widget._base, "get_cell_size", lambda: fake_cell)

    # 构造贴近真实书页压缩体积的测试 PNG（400x400）。
    page_path = tmp_path / "pty-page.png"
    img = PillowImage.new("RGBA", (400, 400), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    glyphs: list[SelectionGlyph] = []
    idx = 0
    for row in range(10):
        y = 32 + row * 34
        for col in range(14):
            x = 48 + col * 22
            draw.rectangle((x + 2, y + 3, x + 16, y + 6), fill=(220, 220, 220, 255))
            draw.line((x + 4, y + 4, x + 15, y + 18), fill=(220, 220, 220, 200), width=2)
            glyphs.append(
                SelectionGlyph(
                    index=idx,
                    line_index=row,
                    column_index=col,
                    page=0,
                    run_id=f"r{row}",
                    start=idx,
                    end=idx + 1,
                    paragraph_id=row // 3,
                    text="字",
                    x=float(x),
                    top=float(y),
                    width=18.0,
                    height=20.0,
                )
            )
            idx += 1
    img.save(page_path, format="PNG")
    img.close()

    lines = tuple(
        SelectionLine(
            index=row,
            page=0,
            top=float(32 + row * 34),
            bottom=float(32 + row * 34 + 20),
            start_glyph=row * 14,
            end_glyph=row * 14 + 13,
            left=48.0,
        )
        for row in range(10)
    )

    captured = bytearray()
    captured_lock = threading.Lock()
    stop_reader = threading.Event()

    def _wire_counts() -> tuple[int, int, int]:
        """读取当前 PTY 缓冲并统计已落盘的同步帧、放置帧与删除帧数量。"""
        with captured_lock:
            snapshot = bytes(captured)
        _, sync_frames, placements, deletes, _ = _analyze_tgp_pty_wire(snapshot)
        return sync_frames, placements, deletes

    class _FixedLinuxDriver(LinuxDriver):
        def __init__(self, app: App[None], **kwargs: Any) -> None:
            kwargs["size"] = (80, 30)
            super().__init__(app, **kwargs)

    class _PtyHarnessApp(App[None]):
        CSS = """
        #canvas { width: 100%; height: 100%; layers: pages cursor; }
        .selection-layer { layer: cursor; position: absolute; }
        """

        def __init__(self) -> None:
            super().__init__(driver_class=_FixedLinuxDriver)
            self.overlay = SelectionOverlay()

        def compose(self) -> ComposeResult:
            with Vertical(id="canvas"):
                yield from self.overlay.slots

        def on_mount(self) -> None:
            self._sync_available = True
            self.run_worker(self._drive(), exclusive=True)

        async def _drive(self) -> None:
            for step in range(12):
                prev_placements = _wire_counts()[1]
                cursor = glyphs[(step * 17) % len(glyphs)]
                req = PageSelectionRender(
                    page=0,
                    path=page_path,
                    cursor=cursor,
                    selected_glyphs=tuple(glyphs[: cursor.index + 1]),
                    lines=lines,
                    current_line_index=cursor.line_index,
                    font_size=18,
                    offset=(4, 1),
                )
                self.overlay.paint(
                    (req,),
                    page_width_cols=40,
                    page_rows=20,
                    foreground="#e0e0e0",
                    background="#1c1c1c",
                )
                step_deadline = time.monotonic() + 2.0
                while _wire_counts()[1] <= prev_placements and time.monotonic() < step_deadline:
                    await asyncio.sleep(0.01)
            flush_deadline = time.monotonic() + 5.0
            while time.monotonic() < flush_deadline:
                sync_frames, placements, _ = _wire_counts()
                if sync_frames >= 1 and placements >= 2:
                    break
                await asyncio.sleep(0.01)
            self.overlay.clear()
            delete_deadline = time.monotonic() + 5.0
            while _wire_counts()[2] < 1 and time.monotonic() < delete_deadline:
                await asyncio.sleep(0.01)
            self.exit()

    master_fd, slave_fd = pty.openpty()
    attrs = termios.tcgetattr(slave_fd)
    attrs[1] &= ~termios.OPOST
    termios.tcsetattr(slave_fd, termios.TCSANOW, attrs)

    def _reader() -> None:
        while not stop_reader.is_set():
            readable, _, _ = select.select([master_fd], [], [], 0.02)
            if not readable:
                continue
            try:
                chunk = os.read(master_fd, 65536)
            except OSError:
                break
            if not chunk:
                break
            with captured_lock:
                captured.extend(chunk)
            # 故意制造 PTY 读端背压，覆盖多帧写入与读取交错竞态。
            time.sleep(0.002)
        while True:
            readable, _, _ = select.select([master_fd], [], [], 0.02)
            if not readable:
                break
            try:
                chunk = os.read(master_fd, 65536)
            except OSError:
                break
            if not chunk:
                break
            with captured_lock:
                captured.extend(chunk)

    reader_thread = threading.Thread(target=_reader, daemon=True)
    reader_thread.start()

    dup_in = os.dup(slave_fd)
    dup_out = os.dup(slave_fd)
    dup_err = os.dup(slave_fd)
    f_in = os.fdopen(dup_in, "r", encoding="utf-8", buffering=1)
    f_out = os.fdopen(dup_out, "w", encoding="utf-8", buffering=1)
    f_err = os.fdopen(dup_err, "w", encoding="utf-8", buffering=1)
    try:
        with monkeypatch.context() as mp:
            mp.setenv("TERM", "xterm-256color")
            mp.setenv("COLORTERM", "truecolor")
            mp.setattr(sys, "__stdin__", f_in)
            mp.setattr(sys, "__stdout__", f_out)
            mp.setattr(sys, "__stderr__", f_err)
            _PtyHarnessApp().run()
    finally:
        for handle in (f_in, f_out, f_err):
            with suppress(OSError):
                handle.close()
        os.close(slave_fd)
        stop_reader.set()
        reader_thread.join(timeout=2.0)
        os.close(master_fd)

    anomalies, sync_frames, placements, deletes, decoded_frame_ids = _analyze_tgp_pty_wire(
        bytes(captured)
    )
    assert sync_frames >= 1
    assert placements >= 2
    assert deletes >= 1
    assert decoded_frame_ids, "线协议解析器应解码到非空真彩图像帧 ID，避免因色彩降级造成假绿"
    assert anomalies == []


def test_set_terminal_colors_caches_ansi_blue_and_falls_back_to_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """set_terminal_colors 应缓存可选 ansi_blue，未提供时回退标准 ANSI 蓝默认色。"""
    monkeypatch.setattr(terminal, "_terminal_colors", ("#000000", "#ffffff"))
    monkeypatch.setattr(terminal, "_terminal_ansi_blue", terminal.DEFAULT_ANSI_BLUE, raising=False)
    with terminal.override_terminal_cell_size(10, 20):
        terminal.set_terminal_colors("#eeeeee", "#111111", ansi_blue="#268bd2")
        caps = terminal.terminal_capabilities()
        assert (caps.foreground, caps.background, caps.ansi_blue) == (
            "#eeeeee",
            "#111111",
            "#268bd2",
        )

        terminal.set_terminal_colors("#eeeeee", "#111111")
        fallback = terminal.terminal_capabilities()
        assert fallback.ansi_blue == terminal.DEFAULT_ANSI_BLUE
