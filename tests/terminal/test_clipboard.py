"""验证终端剪贴板写入（macOS pbcopy 优先、失败脱敏记录并回退 OSC 52），不触碰宿主机剪贴板。"""

import base64
import io
import logging
import subprocess
from typing import Any

import pytest

from weread_cli.terminal.clipboard import ClipboardResult, copy_to_clipboard


class _RecordingLogHandler(logging.Handler):
    """收集 weread_cli 诊断日志输出，供验证脱敏约束。"""

    def __init__(self) -> None:
        """初始化空日志记录列表。"""
        super().__init__()
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        """保存格式化后的日志字符串。"""
        self.messages.append(record.getMessage())


def _attach_log_capture() -> tuple[logging.Logger, _RecordingLogHandler]:
    """在全局 weread_cli 日志器上临时挂载采集处理器。"""
    logger = logging.getLogger("weread_cli")
    handler = _RecordingLogHandler()
    logger.setLevel(logging.DEBUG)
    logger.addHandler(handler)
    return logger, handler


def test_copy_to_clipboard_prefers_pbcopy_on_macos() -> None:
    """macOS 下优先通过 pbcopy 写入 UTF-8 原文，成功时不发送 OSC 52。"""
    calls: list[tuple[list[str], bytes, float]] = []

    def fake_runner(
        command: list[str],
        *,
        input: bytes,
        check: bool,
        timeout: float,
        stdout: Any,
        stderr: Any,
    ) -> subprocess.CompletedProcess[bytes]:
        assert not check
        calls.append((command, input, timeout))
        return subprocess.CompletedProcess(command, 0)

    stream = io.StringIO()
    result = copy_to_clipboard("春眠不觉晓", platform="darwin", runner=fake_runner, stream=stream)
    assert result == ClipboardResult(ok=True, method="pbcopy")
    assert len(calls) == 1
    assert calls[0][0] == ["/usr/bin/pbcopy"]
    assert calls[0][1] == "春眠不觉晓".encode()
    assert calls[0][2] > 0
    assert stream.getvalue() == ""


@pytest.mark.parametrize("failure_mode", ["returncode", "timeout", "oserror"])
def test_copy_to_clipboard_falls_back_to_osc52_and_sanitizes_logs(failure_mode: str) -> None:
    """pbcopy 异常或非零退出时记录脱敏日志（严禁含正文）并自动回退 OSC 52。"""
    secret_body = "绝密正文摘录-SECRET-PAYLOAD-42"
    logger, handler = _attach_log_capture()
    try:

        def failing_runner(
            command: list[str],
            *,
            input: bytes,
            check: bool,
            timeout: float,
            stdout: Any,
            stderr: Any,
        ) -> subprocess.CompletedProcess[bytes]:
            if failure_mode == "returncode":
                return subprocess.CompletedProcess(command, 1)
            if failure_mode == "timeout":
                raise subprocess.TimeoutExpired(command, timeout, output=secret_body.encode())
            raise OSError(f"cannot run pbcopy with {secret_body}")

        stream = io.StringIO()
        result = copy_to_clipboard(
            secret_body, platform="darwin", runner=failing_runner, stream=stream
        )
        assert result == ClipboardResult(ok=True, method="osc52")
        expected_b64 = base64.b64encode(secret_body.encode("utf-8")).decode("ascii")
        assert stream.getvalue() == f"\x1b]52;c;{expected_b64}\x1b\\"
        assert handler.messages
        joined_logs = "\n".join(handler.messages)
        assert secret_body not in joined_logs
        assert expected_b64 not in joined_logs
        assert "clipboard.pbcopy" in joined_logs
    finally:
        logger.removeHandler(handler)


def test_copy_to_clipboard_reports_failure_when_both_pbcopy_and_osc52_fail() -> None:
    """pbcopy 与 OSC 52 双双失败时返回结构化错误且不伪报成功，日志不包含正文。"""
    secret_body = "双通道失败正文-SECRET-99"
    logger, handler = _attach_log_capture()
    try:

        def failing_runner(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            raise OSError("pbcopy missing")

        class _BrokenStream(io.StringIO):
            def write(self, s: str) -> int:
                raise OSError(f"broken tty while writing {s}")

        result = copy_to_clipboard(
            secret_body, platform="darwin", runner=failing_runner, stream=_BrokenStream()
        )
        assert not result.ok
        assert result.method == "none"
        assert result.error
        assert secret_body not in result.error
        joined_logs = "\n".join(handler.messages)
        assert secret_body not in joined_logs
        assert "clipboard.osc52" in joined_logs
    finally:
        logger.removeHandler(handler)


def test_copy_to_clipboard_rejects_non_tty_default_stream_when_osc52_fallback_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """未注入显式流且默认 stdout 非 TTY 时，OSC 52 回退明确失败而非假装成功。"""
    fake_stdout = io.StringIO()
    monkeypatch.setattr("weread_cli.terminal.clipboard.sys.__stdout__", fake_stdout)
    monkeypatch.setattr("weread_cli.terminal.clipboard.sys.stdout", fake_stdout)

    result = copy_to_clipboard("非终端测试", platform="linux")
    assert not result.ok
    assert result.method == "none"
    assert fake_stdout.getvalue() == ""
