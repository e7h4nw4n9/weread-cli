"""隔离已锁版本的图像协议及终端像素尺寸查询。"""

import io
import sys
from base64 import b64encode
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

from textual._context import active_app
from textual.geometry import Size
from textual_image._pixeldata import PixelData
from textual_image._terminal import (  # type: ignore[attr-defined]  # 平台函数未显式导出。
    CellSize,
    TerminalError,
    get_cell_size,
    get_tiocgwinsz,
    prepare_terminal_sequence,
)
from textual_image.renderable import Image
from textual_image.renderable import tgp as _tgp_module
from textual_image.renderable.sixel import Image as SixelRenderable
from textual_image.renderable.tgp import Image as TGPRenderable

_TGP_PNG_COMPRESS_LEVEL = 1


def _pixeldata_scaled_fast(self: PixelData, width: int, height: int) -> PixelData:
    """目标尺寸与源图 1:1 相等时直接返回自身，避免每帧白做整图 resize 与拷贝。"""
    target_w = max(1, width)
    target_h = max(1, height)
    if (self.width, self.height) == (target_w, target_h):
        return self
    return PixelData(self._image.resize((target_w, target_h)))


def _pixeldata_to_base64_fast(self: PixelData) -> str:
    """以低压缩等级快速编码 PNG，降低覆层高频更新时的编码延迟。"""
    image_buffer = io.BytesIO()
    self._image.save(image_buffer, format="png", compress_level=_TGP_PNG_COMPRESS_LEVEL)
    return b64encode(image_buffer.getvalue()).decode("ascii")


def _send_tgp_message_single_stream(
    *, payload: str | None = None, **kwargs: int | str | None
) -> None:
    """将 Kitty TGP 控制序列路由至活跃 Textual WriterThread 单一 FIFO 流，消除跨 FD 并发撕裂。"""
    params = ",".join(f"{k}={v}" for k, v in kwargs.items() if v is not None)
    body = f";{payload}" if payload else ""
    sequence = f"{_tgp_module._TGP_MESSAGE_START}{params}{body}{_tgp_module._TGP_MESSAGE_END}"
    sequence = prepare_terminal_sequence(sequence)

    app = active_app.get(None)
    driver = getattr(app, "_driver", None) if app is not None else None
    if (
        driver is not None
        and not getattr(driver, "is_headless", True)
        and getattr(driver, "_writer_thread", None) is not None
    ):
        driver.write(sequence)
        return

    stdout = sys.__stdout__
    if stdout is None:
        raise TerminalError("sys.__stdout__ is None")
    stdout.write(sequence)
    stdout.flush()


def _tgp_cleanup_compat(self: TGPRenderable) -> None:
    """修复 textual-image 0.13.2 误发 a=d,I=<id> 导致 Ghostty 不释放显存的协议缺陷。"""
    if self.terminal_image_id:
        _tgp_module._send_tgp_message(a="d", d="I", i=self.terminal_image_id, q=2)
        self.terminal_image_id = None


def patch_tgp_transport() -> None:
    """将 textual-image 的 TGP 写出路径适配为 Textual WriterThread 单流串行化（幂等）。"""
    _tgp_module._send_tgp_message = _send_tgp_message_single_stream


def patch_pixeldata_fast_path() -> None:
    """为 PixelData 安装 1:1 零缩放快速路径与快速 PNG 编码（幂等）。"""
    PixelData.scaled = _pixeldata_scaled_fast  # type: ignore[method-assign]
    PixelData.to_base64 = _pixeldata_to_base64_fast  # type: ignore[method-assign]


def patch_tgp_cleanup() -> None:
    """将 Kitty 图像释放统一适配为标准 a=d,d=I,i=<id>,q=2，集中隔离在终端适配器中。"""
    TGPRenderable.cleanup = _tgp_cleanup_compat  # type: ignore[method-assign]


def patch_graphics_runtime() -> None:
    """统一安装全部 textual-image 0.13.2 协议兼容与性能补丁（幂等）。"""
    patch_tgp_transport()
    patch_pixeldata_fast_path()
    patch_tgp_cleanup()


patch_graphics_runtime()


DEFAULT_ANSI_BLUE = "#000080"
_terminal_colors = ("#000000", "#ffffff")
_terminal_ansi_blue = DEFAULT_ANSI_BLUE
_UNSET = object()


def set_terminal_colors(foreground: str, background: str, *, ansi_blue: str = "") -> None:
    """缓存启动探测所得 foreground/background 与可选 ansi_blue；不在 TUI 运行中再次读取终端。"""
    global _terminal_colors, _terminal_ansi_blue
    _terminal_colors = foreground, background
    _terminal_ansi_blue = ansi_blue or DEFAULT_ANSI_BLUE


def set_terminal_cell_size(width: int, height: int) -> None:
    """显式设置终端单元格像素尺寸缓存；用于启动初始化与测试边界隔离。"""
    if width <= 0 or height <= 0:
        raise ValueError("单元格像素尺寸必须为正整数")
    # textual-image 0.13.2 的所有图像控件共享此缓存，兼容操作集中于本模块。
    setattr(get_cell_size, "_result", CellSize(width, height))  # noqa: B010


@contextmanager
def override_terminal_cell_size(width: int, height: int) -> Iterator[None]:
    """临时覆写终端单元格像素尺寸缓存，退出作用域时还原既有缓存状态。"""
    previous = getattr(get_cell_size, "_result", _UNSET)
    set_terminal_cell_size(width, height)
    try:
        yield
    finally:
        if previous is _UNSET:
            if hasattr(get_cell_size, "_result"):
                delattr(get_cell_size, "_result")
        else:
            setattr(get_cell_size, "_result", previous)  # noqa: B010


@dataclass(frozen=True)
class TerminalCapabilities:
    """cell_width/cell_height 为单元格像素，graphics 表示图像协议探测结果，ansi_blue 为终端 ANSI 4 号色。"""

    cell_width: int
    cell_height: int
    graphics: bool
    foreground: str = "#000000"
    background: str = "#ffffff"
    ansi_blue: str = DEFAULT_ANSI_BLUE


def has_graphics_protocol() -> bool:
    """判断当前进程是否已激活终端图形协议，不触发终端尺寸探测。"""
    return Image in (TGPRenderable, SixelRenderable)


def active_graphics_protocol() -> str:
    """返回当前进程已激活的终端图形协议名称（kitty/sixel/none），不触发终端尺寸探测。"""
    if Image is TGPRenderable:
        return "kitty"
    if Image is SixelRenderable:
        return "sixel"
    return "none"


def _build_capabilities(cell_width: int, cell_height: int) -> TerminalCapabilities:
    """按当前单元格像素与已缓存终端颜色构造 TerminalCapabilities。"""
    return TerminalCapabilities(
        cell_width,
        cell_height,
        has_graphics_protocol(),
        *_terminal_colors,
        ansi_blue=_terminal_ansi_blue,
    )


def terminal_capabilities() -> TerminalCapabilities:
    """读取启动前已探测并缓存的结果，不在运行中的 Textual 抢读输入。"""
    cell = get_cell_size()
    return _build_capabilities(cell.width, cell.height)


def refresh_terminal_capabilities(
    size: Size | None = None, pixel_size: Size | None = None
) -> TerminalCapabilities | None:
    """用 size/pixel_size 或只读 ioctl 更新像素缓存，不发送查询或读取标准输入。"""
    if size is not None and pixel_size is not None:
        columns, rows = size
        pixel_width, pixel_height = pixel_size
    else:
        try:
            rows, columns, pixel_width, pixel_height = get_tiocgwinsz()
        except OSError:
            return None
    if min(columns, rows, pixel_width, pixel_height) <= 0:
        return None
    cell = CellSize(pixel_width // columns, pixel_height // rows)
    if min(cell) <= 0:
        return None
    set_terminal_cell_size(cell.width, cell.height)
    return _build_capabilities(cell.width, cell.height)
