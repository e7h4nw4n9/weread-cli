"""终端剪贴板适配层：macOS 优先原生 pbcopy，失败记录脱敏日志并回退终端 OSC 52。"""

import base64
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, Protocol, TextIO

from weread_cli.core.diagnostics import failure, warning

_PBCOPY_PATH = "/usr/bin/pbcopy"
PBCOPY_TIMEOUT_SECONDS = 2.0

ClipboardMethod = Literal["pbcopy", "osc52", "none"]


@dataclass(frozen=True)
class ClipboardResult:
    """剪贴板写入结果：ok 指示成功与否，method 标明通道，error 仅含脱敏失败说明。"""

    ok: bool
    method: ClipboardMethod
    error: str = ""


ClipboardWriter = Callable[[str], ClipboardResult]


class _SubprocessRunner(Protocol):
    """受控子进程执行协议，用于注入 pbcopy 测试替身而不触碰宿主机剪贴板。"""

    def __call__(
        self,
        command: list[str],
        *,
        input: bytes,
        check: bool,
        timeout: float,
        stdout: int,
        stderr: int,
    ) -> subprocess.CompletedProcess[bytes]:
        """执行外部命令 command 并返回退出结果。"""
        ...


def _write_pbcopy(text: str, runner: _SubprocessRunner) -> bool:
    """调用 macOS 原生 pbcopy 写入 UTF-8 字节；失败仅记脱敏错误类型或退出码，不输出正文。"""
    try:
        completed = runner(
            [_PBCOPY_PATH],
            input=text.encode("utf-8"),
            check=False,
            timeout=PBCOPY_TIMEOUT_SECONDS,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError) as error:
        failure("clipboard.pbcopy", error, method="pbcopy")
        return False
    if completed.returncode != 0:
        warning("clipboard.pbcopy", method="pbcopy", returncode=completed.returncode)
        return False
    return True


def _write_osc52(text: str, *, stream: TextIO | None = None) -> bool:
    """通过终端 OSC 52 序列写入剪贴板；未显式传入 stream 时要求目标为有效 TTY。"""
    explicit_stream = stream is not None
    target = stream if stream is not None else (sys.__stdout__ or sys.stdout)
    if target is None or target.closed:
        warning("clipboard.osc52", method="osc52", reason="stream_unavailable")
        return False
    if not explicit_stream:
        try:
            is_tty = bool(target.isatty())
        except (OSError, ValueError):
            is_tty = False
        if not is_tty:
            warning("clipboard.osc52", method="osc52", reason="not_a_tty")
            return False
    encoded = base64.b64encode(text.encode("utf-8")).decode("ascii")
    try:
        target.write(f"\x1b]52;c;{encoded}\x1b\\")
        target.flush()
    except (OSError, ValueError) as error:
        failure("clipboard.osc52", error, method="osc52")
        return False
    return True


def _run_subprocess(
    command: list[str],
    *,
    input: bytes,
    check: bool,
    timeout: float,
    stdout: int,
    stderr: int,
) -> subprocess.CompletedProcess[bytes]:
    """默认通过 subprocess.run 调用系统命令。"""
    return subprocess.run(
        command,
        input=input,
        check=check,
        timeout=timeout,
        stdout=stdout,
        stderr=stderr,
    )


def copy_to_clipboard(
    text: str,
    *,
    platform: str | None = None,
    runner: _SubprocessRunner | None = None,
    stream: TextIO | None = None,
) -> ClipboardResult:
    """将纯文本 text 写入系统剪贴板：macOS 优先 pbcopy，失败自动回退 OSC 52。"""
    active_platform = sys.platform if platform is None else platform
    active_runner: _SubprocessRunner = _run_subprocess if runner is None else runner

    if active_platform == "darwin" and _write_pbcopy(text, active_runner):
        return ClipboardResult(ok=True, method="pbcopy")
    if _write_osc52(text, stream=stream):
        return ClipboardResult(ok=True, method="osc52")
    return ClipboardResult(
        ok=False,
        method="none",
        error="写入剪贴板失败，请检查终端或系统剪贴板权限。",
    )
