"""TUI 接管输入前的有界终端查询及本地环境诊断，不导入图像或原生库。"""

import json
import os
import re
import select
import subprocess
import sys
from dataclasses import dataclass, field, replace
from time import monotonic
from typing import Literal

from weread_cli.core.config import (
    DEFAULT_FONT_FAMILY,
    DEFAULT_RENDER_PROTOCOL,
    RenderProtocolMode,
)


@dataclass(frozen=True)
class TerminalProbe:
    """实际查询所得协议、单元格像素及 RGB 颜色；缺失字段不填猜测值。"""

    protocol: str = ""
    cell_width: int = 0
    cell_height: int = 0
    foreground: str = ""
    background: str = ""
    ansi_blue: str = ""


def _parse_osc_rgb(red: bytes, green: bytes, blue: bytes) -> str:
    """将 OSC 10/11/4 回复中的 1~4 位十六进制 RGB 分量归一化为标准 #rrggbb 字符串。"""
    return "#" + "".join(
        f"{int(value, 16) * 255 // (16 ** len(value) - 1):02x}" for value in (red, green, blue)
    )


def probe_terminal(timeout: float = 1.0, *, require_protocol: bool = True) -> TerminalProbe:
    """在标准输入输出终端查询能力，timeout 是所有回复共享的总秒数上限。

    require_protocol 为 False 时（强制图形协议模式）不等待协议回复即可提前返回。
    """
    import termios
    import tty

    descriptor = sys.stdin.fileno()
    try:
        previous = termios.tcgetattr(descriptor)
        response = b""
        try:
            tty.setcbreak(descriptor, termios.TCSANOW)
            # Kitty 查询不保存/展示图片；将可选的 OSC 4;4;? 置于必选 OSC 10/11 之前，
            # 终端按 FIFO 回复时无需额外等待即可捕获 ANSI 4 号蓝，不支持时也不增加超时延迟。
            sys.stdout.write(
                "\x1b_Gi=31,s=1,v=1,a=q,t=d,f=24;AAAA\x1b\\\x1b[c\x1b[16t\x1b]4;4;?\x1b\\\x1b]10;?\x1b\\\x1b]11;?\x1b\\"
            )
            sys.stdout.flush()
            deadline = monotonic() + timeout
            while (remaining := deadline - monotonic()) > 0:
                if not select.select([descriptor], [], [], remaining)[0]:
                    break
                part = os.read(descriptor, 4096)
                if not part:
                    break
                response += part
                result = _terminal_reply(response)
                if (
                    (not require_protocol or result.protocol)
                    and result.cell_width
                    and result.cell_height
                    and result.foreground
                    and result.background
                ):
                    return result
            return _terminal_reply(response)
        finally:
            termios.tcsetattr(descriptor, termios.TCSANOW, previous)
    except termios.error as error:
        raise OSError("终端输入模式操作失败") from error


def _terminal_reply(response: bytes) -> TerminalProbe:
    """将 response 中已完整接收的标准控制序列转成能力，不保存原始输入。"""
    protocol = ""
    if re.search(rb"\x1b_Gi=31;OK\x1b\\", response):
        protocol = "kitty"
    attributes = re.search(rb"\x1b\[\?([0-9;]+)c", response)
    if not protocol and attributes and b"4" in attributes[1].split(b";"):
        protocol = "sixel"
    size = re.search(rb"\x1b\[6;([0-9]+);([0-9]+)t", response)
    colors = {}
    for match in re.finditer(
        rb"\x1b\](10|11);rgb:([0-9a-fA-F]{1,4})/([0-9a-fA-F]{1,4})/([0-9a-fA-F]{1,4})(?:\x07|\x1b\\)",
        response,
    ):
        colors[match[1]] = _parse_osc_rgb(match[2], match[3], match[4])
    ansi_blue_match = re.search(
        rb"\x1b\]4;4;rgb:([0-9a-fA-F]{1,4})/([0-9a-fA-F]{1,4})/([0-9a-fA-F]{1,4})(?:\x07|\x1b\\)",
        response,
    )
    ansi_blue = (
        _parse_osc_rgb(ansi_blue_match[1], ansi_blue_match[2], ansi_blue_match[3])
        if ansi_blue_match
        else ""
    )
    return TerminalProbe(
        protocol,
        int(size[2]) if size else 0,
        int(size[1]) if size else 0,
        colors.get(b"10", ""),
        colors.get(b"11", ""),
        ansi_blue,
    )


@dataclass
class StartupReport:
    """共享诊断结果；issues 含用户可操作的原因与修复方法。"""

    terminal: TerminalProbe = field(default_factory=TerminalProbe)
    issues: list[str] = field(default_factory=list)
    native_ready: bool = False
    configured_protocol: RenderProtocolMode = DEFAULT_RENDER_PROTOCOL
    detected_protocol: str = ""


def check_environment(
    *,
    protocol: RenderProtocolMode = DEFAULT_RENDER_PROTOCOL,
    font_family: str = DEFAULT_FONT_FAMILY,
) -> StartupReport:
    """集中检查本地必要能力；支持按配置强制图形协议并按生效正文字体做原生字形自检。"""
    report = StartupReport(configured_protocol=protocol)
    forced_protocol = protocol if protocol != "auto" else ""
    if sys.platform != "darwin":
        report.issues.append("当前系统不是 macOS；请在 macOS 的原生 Ghostty 中运行。")
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        report.issues.append(
            "需要交互式终端输入和输出；请直接在 Ghostty 运行，不使用管道或重定向。"
        )
    elif os.name == "posix":
        try:
            probed = probe_terminal(require_protocol=not forced_protocol)
        except (OSError, ValueError):
            report.issues.append("终端查询失败；请在原生 Ghostty 新窗口中重试。")
            probed = TerminalProbe()
        report.detected_protocol = probed.protocol
        report.terminal = replace(probed, protocol=forced_protocol) if forced_protocol else probed
        terminal = report.terminal
        if not forced_protocol and not terminal.protocol:
            report.issues.append(
                "图像协议查询无有效回复或已超时；请使用支持 Kitty Graphics 或 Sixel 的原生 Ghostty，退出终端复用器后重试。"
            )
        if min(terminal.cell_width, terminal.cell_height) <= 0:
            report.issues.append(
                "无法获取实际单元格像素尺寸（查询缺失或超时）；请更新 Ghostty 并在原生窗口重试。"
            )
        if not terminal.foreground or not terminal.background:
            report.issues.append(
                "无法查询终端前景/背景色（查询缺失或超时）；请使用允许 OSC 10/11 查询的原生 Ghostty。"
            )
    if sys.platform == "darwin":
        from weread_cli.rendering.graphics_render import render_environment

        try:
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "weread_cli.rendering.native_check",
                    "--font-family",
                    font_family,
                ],
                capture_output=True,
                text=True,
                env=render_environment(),
                timeout=20,
            )
            data = json.loads(result.stdout) if result.stdout else {}
            if result.returncode == 0 and data.get("ok") is True:
                report.native_ready = True
            else:
                kind = data.get("kind", "render")
                if kind == "font":
                    if font_family == DEFAULT_FONT_FAMILY:
                        report.issues.append(
                            "排版引擎缺少测试中文字符的字形；请用 macOS 字体册确认系统内置中文字体（PingFang SC / Hiragino Sans GB / Heiti SC）可用，或在 config.toml 中设置 reader.font_family 后重试。"
                        )
                    else:
                        report.issues.append(
                            f"排版引擎缺少测试中文字符的字形（当前配置字体 {font_family}）；"
                            "请确认该字体已安装或调整 config.toml 中的 reader.font_family。"
                        )
                else:
                    report.issues.append(_native_dependency_guidance("render"))
        except subprocess.TimeoutExpired:
            report.issues.append(
                "中文图形小页渲染超过 20 秒；请检查本机字体与 Pango 安装，然后重新运行 weread doctor。"
            )
        except (OSError, ValueError):
            report.issues.append(_native_dependency_guidance("exec"))
    return report


def _native_dependency_guidance(kind: Literal["render", "exec"]) -> str:
    """按安装来源返回原生图形依赖缺失时的中文排障建议。"""
    install_source = os.environ.get("WEREAD_CLI_INSTALL_SOURCE", "").strip().lower()
    if install_source == "homebrew":
        if kind == "exec":
            return "原生渲染检查无法完成；请执行 brew reinstall pango 和 brew reinstall weread-cli 后重试。"
        return "Pango/WeasyPrint/PDFium 图形排版或栅格化失败；请执行 brew reinstall pango 和 brew reinstall weread-cli 后重试。"
    if install_source == "bundle":
        if kind == "exec":
            return "原生渲染检查无法完成；请先核对 brew install pango，并重新运行安装包内的 ./install.sh 后重试。"
        return "Pango/WeasyPrint/PDFium 图形排版或栅格化失败；请执行 brew install pango 并重新运行安装包内的 ./install.sh 后重试。"
    if kind == "exec":
        return "原生渲染检查无法完成；请执行 uv sync --dev 并核对 Pango 安装后重试。"
    return "Pango/WeasyPrint/PDFium 图形排版或栅格化失败；请执行 brew install pango 和 uv sync --dev 后重试。"


def initialize_graphics(terminal: TerminalProbe) -> None:
    """使用 terminal 实测结果初始化固定版本图像组件，必须在导入 TUI 前调用。"""
    # 0.13.2 在导入时检查 __stdout__.isatty 并自动查询。仅初始化期间关闭该路径，
    # 随即恢复句柄并使用已验证协议；不改变实际 stdout/stdin，也不修改终端配置。
    output = sys.__stdout__
    try:
        setattr(sys, "__stdout__", None)  # noqa: B010
        from textual_image import renderable
    finally:
        setattr(sys, "__stdout__", output)  # noqa: B010

    renderable.Image = (
        renderable.TGPImage if terminal.protocol == "kitty" else renderable.SixelImage
    )

    from weread_cli.terminal.terminal import (
        patch_graphics_runtime,
        set_terminal_cell_size,
        set_terminal_colors,
    )

    set_terminal_cell_size(terminal.cell_width, terminal.cell_height)
    patch_graphics_runtime()
    set_terminal_colors(terminal.foreground, terminal.background, ansi_blue=terminal.ansi_blue)
