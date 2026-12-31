"""在真实伪终端字节边界验证启动探测，不替换项目内部协作者。"""

import json
import os
import pty
import select
import subprocess
import sys
import termios
from pathlib import Path
from time import monotonic

import pytest


def _minimal_subprocess_env(**extra: str) -> dict[str, str]:
    """构造仅保留解释器、路径与隔离 XDG 目录的最小子进程环境变量，阻断宿主机终端与配置泄漏。"""
    allowed = (
        "PATH",
        "PYTHONPATH",
        "PYTHONHOME",
        "VIRTUAL_ENV",
        "TMPDIR",
        "HOME",
        "LANG",
        "LC_ALL",
        "DYLD_FALLBACK_LIBRARY_PATH",
        "XDG_DATA_HOME",
        "XDG_STATE_HOME",
        "XDG_CACHE_HOME",
        "XDG_CONFIG_HOME",
    )
    env = {key: os.environ[key] for key in allowed if key in os.environ}
    if "PYTHONPATH" not in env:
        env["PYTHONPATH"] = str(Path(__file__).parents[2] / "src")
    env.update(extra)
    return env


def _drain_pty(master_fd: int, *, timeout: float = 1.0) -> bytes:
    """循环排空伪终端主端缓冲区直到收到完整 RESULT 行或管道静默，避免单次 os.read 截断。"""
    chunks: list[bytes] = []
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        remaining = max(0.0, min(0.05, deadline - monotonic()))
        if not select.select([master_fd], [], [], remaining)[0]:
            if chunks:
                break
            continue
        try:
            part = os.read(master_fd, 4096)
        except OSError:
            break
        if not part:
            break
        chunks.append(part)
        joined = b"".join(chunks)
        if b"RESULT" in joined and b"\n" in joined.split(b"RESULT", 1)[1]:
            break
    return b"".join(chunks)


@pytest.mark.parametrize("protocol", ["kitty", "sixel"])
@pytest.mark.parametrize("initialize", [False, True])
def test_terminal_replies_are_used_instead_of_terminal_name(
    protocol: str, initialize: bool
) -> None:
    """protocol 指定回复；initialize 确认图像库复用能力而不再查询终端。"""
    master, slave = pty.openpty()
    original = termios.tcgetattr(slave)
    code = "from weread_cli.terminal.startup import probe_terminal, initialize_graphics; import json, sys; from dataclasses import asdict; probe=probe_terminal(timeout=.3); "
    if initialize:
        code += "output=sys.__stdout__; initialize_graphics(probe); assert sys.__stdout__ is output; from weread_cli.terminal.terminal import terminal_capabilities; caps=terminal_capabilities(); assert (caps.foreground,caps.background)==('#ffeedd','#001122'); "
    code += "print('RESULT'+json.dumps(asdict(probe)))"
    process = subprocess.Popen(
        [sys.executable, "-c", code],
        stdin=slave,
        stdout=slave,
        stderr=slave,
        env=_minimal_subprocess_env(TERM_PROGRAM="unsupported-name"),
    )
    data = b""
    sent = False
    deadline = monotonic() + 5
    try:
        while monotonic() < deadline:
            if select.select([master], [], [], 0.1)[0]:
                try:
                    part = os.read(master, 4096)
                except OSError:
                    break
                if not part:
                    break
                data += part
                if b"\x1b[16t" in data and not sent:
                    os.write(master, b"\x1b]11;rgb:0000/1111/2222\x07\x1b[6;24;12t")
                    image_reply = b"\x1b_Gi=31;OK\x1b\\" if protocol == "kitty" else b"\x1b[?1;2;4c"
                    os.write(master, image_reply + b"\x1b]10;rgb:ffff/eeee/dddd\x1b\\\x1b[?1;2c")
                    sent = True
                if b"RESULT" in data and b"\n" in data.split(b"RESULT", 1)[1]:
                    break
        process.wait(timeout=2)
        assert process.returncode == 0, data.decode(errors="replace")
        assert data.count(b"\x1b[c") == 1, "图像库初始化不得再次查询设备属性"
        result = json.loads(data.split(b"RESULT", 1)[1].strip())
        assert result["protocol"] == protocol
        assert (result["cell_width"], result["cell_height"]) == (12, 24)
        assert result["foreground"] == "#ffeedd" and result["background"] == "#001122"
        mode_flags = termios.ECHO | termios.ICANON | termios.ISIG
        assert termios.tcgetattr(slave)[3] & mode_flags == original[3] & mode_flags
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        os.close(master)
        os.close(slave)


def test_silent_terminal_times_out_and_restores_input_mode() -> None:
    """静默伪终端不应无限等待或以默认像素/颜色冒充能力存在。"""
    master, slave = pty.openpty()
    original = termios.tcgetattr(slave)
    try:
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "from weread_cli.terminal.startup import probe_terminal; from dataclasses import asdict; import json; print('RESULT'+json.dumps(asdict(probe_terminal(.05))))",
            ],
            stdin=slave,
            stdout=slave,
            stderr=slave,
            env=_minimal_subprocess_env(),
            timeout=3,
        )
        assert result.returncode == 0
        data = _drain_pty(master)
        probe = json.loads(data.split(b"RESULT", 1)[1].strip())
        assert probe == {
            "protocol": "",
            "cell_width": 0,
            "cell_height": 0,
            "foreground": "",
            "background": "",
            "ansi_blue": "",
        }
        mode_flags = termios.ECHO | termios.ICANON | termios.ISIG
        assert termios.tcgetattr(slave)[3] & mode_flags == original[3] & mode_flags
    finally:
        os.close(master)
        os.close(slave)


@pytest.mark.macos_native
@pytest.mark.parametrize("complete", [True, False])
def test_doctor_uses_real_terminal_replies_and_native_render(complete: bool) -> None:
    """complete 控制颜色能力缺失；实际 CLI 子进程必须根据回复决定成功或修复提示。"""
    if sys.platform != "darwin":
        pytest.skip("原生验收针对 macOS")
    master, slave = pty.openpty()
    process = subprocess.Popen(
        [str(os.path.join(os.path.dirname(sys.executable), "weread")), "doctor"],
        stdin=slave,
        stdout=slave,
        stderr=slave,
        env=_minimal_subprocess_env(),
    )
    data = b""
    sent = False
    deadline = monotonic() + 25
    try:
        while monotonic() < deadline:
            if select.select([master], [], [], 0.1)[0]:
                try:
                    part = os.read(master, 4096)
                except OSError:
                    break
                if not part:
                    break
                data += part
                if b"\x1b[16t" in data and not sent:
                    reply = b"\x1b_Gi=31;OK\x1b\\\x1b[6;24;12t\x1b]10;rgb:ffff/eeee/dddd\x07"
                    if complete:
                        reply += b"\x1b]11;rgb:0000/1111/2222\x1b\\"
                    os.write(master, reply)
                    sent = True
            if process.poll() is not None and not select.select([master], [], [], 0.05)[0]:
                break
        process.wait(timeout=2)
        output = data.decode(errors="replace")
        assert process.returncode == (0 if complete else 1), output
        if complete:
            assert "中文排版与栅格化正常" in output
            assert "12×24px" in output and "#001122" in output
        else:
            assert "前景/背景色" in output and "OSC 10/11" in output
        assert "Traceback" not in output
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        os.close(master)
        os.close(slave)


def test_terminal_mode_failure_has_a_controlled_error() -> None:
    """真实非终端描述符触发 termios.error，公开探测边界应统一转为可诊断错误。"""
    code = """
from weread_cli.terminal.startup import probe_terminal
try:
    probe_terminal()
except OSError:
    print('controlled terminal failure')
"""
    result = subprocess.run(
        [sys.executable, "-c", code],
        input="",
        capture_output=True,
        text=True,
        env=_minimal_subprocess_env(),
        timeout=3,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "controlled terminal failure"
    assert "Traceback" not in result.stderr


def test_probe_terminal_exits_early_without_protocol_when_not_required() -> None:
    """强制协议模式下无需等待图形协议回复，收到单元格尺寸与前背景色后即刻返回。"""
    master, slave = pty.openpty()
    code = (
        "from time import monotonic; "
        "from weread_cli.terminal.startup import probe_terminal; "
        "from dataclasses import asdict; import json; "
        "started = monotonic(); "
        "probe = probe_terminal(timeout=1.5, require_protocol=False); "
        "elapsed = monotonic() - started; "
        "print('RESULT' + json.dumps({'probe': asdict(probe), 'elapsed': elapsed}))"
    )
    process = subprocess.Popen(
        [sys.executable, "-c", code],
        stdin=slave,
        stdout=slave,
        stderr=slave,
        env=_minimal_subprocess_env(),
    )
    data = b""
    sent = False
    deadline = monotonic() + 5
    try:
        while monotonic() < deadline:
            if select.select([master], [], [], 0.05)[0]:
                try:
                    part = os.read(master, 4096)
                except OSError:
                    break
                if not part:
                    break
                data += part
                if b"\x1b[16t" in data and not sent:
                    os.write(
                        master,
                        b"\x1b[6;24;12t\x1b]10;rgb:ffff/eeee/dddd\x07\x1b]11;rgb:0000/1111/2222\x1b\\",
                    )
                    sent = True
                if b"RESULT" in data and b"\n" in data.split(b"RESULT", 1)[1]:
                    break
        process.wait(timeout=2)
        assert process.returncode == 0, data.decode(errors="replace")
        payload = json.loads(data.split(b"RESULT", 1)[1].strip())
        elapsed = float(payload["elapsed"])
        assert elapsed < 1.0, f"应提前结束而不等待满 1.5s 超时，实际耗时 {elapsed:.2f}s"
        result = payload["probe"]
        assert result == {
            "protocol": "",
            "cell_width": 12,
            "cell_height": 24,
            "foreground": "#ffeedd",
            "background": "#001122",
            "ansi_blue": "",
        }
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        os.close(master)
        os.close(slave)


def test_check_environment_forced_protocol_and_custom_font(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """强制图形协议时不报协议缺失，并透传自定义正文字体给 native_check。"""
    from weread_cli.terminal import startup

    probed_kwargs: list[dict[str, object]] = []
    native_cmds: list[list[str]] = []

    def fake_probe(*, require_protocol: bool = True) -> startup.TerminalProbe:
        probed_kwargs.append({"require_protocol": require_protocol})
        return startup.TerminalProbe("", 12, 24, "#ffffff", "#000000")

    def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        native_cmds.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout='{"ok": true}', stderr="")

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(startup, "probe_terminal", fake_probe)
    monkeypatch.setattr(subprocess, "run", fake_run)

    report = startup.check_environment(protocol="sixel", font_family="'PingFang SC', sans-serif")

    assert report.issues == []
    assert report.native_ready is True
    assert report.configured_protocol == "sixel"
    assert report.detected_protocol == ""
    assert report.terminal.protocol == "sixel"
    assert probed_kwargs == [{"require_protocol": False}]
    assert native_cmds == [
        [
            sys.executable,
            "-m",
            "weread_cli.rendering.native_check",
            "--font-family",
            "'PingFang SC', sans-serif",
        ]
    ]


def test_check_environment_custom_font_missing_mentions_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """自定义字体缺失字形时，诊断提示应明确指出当前配置字体与 reader.font_family。"""
    from weread_cli.terminal import startup

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(
        startup,
        "probe_terminal",
        lambda *, require_protocol=True: startup.TerminalProbe(
            "kitty", 12, 24, "#ffffff", "#000000"
        ),
    )
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **_kwargs: subprocess.CompletedProcess(
            cmd, 1, stdout='{"ok": false, "kind": "font"}', stderr=""
        ),
    )

    report = startup.check_environment(font_family="MissingFont")

    assert report.native_ready is False
    assert any("MissingFont" in issue and "reader.font_family" in issue for issue in report.issues)


def test_probe_terminal_parses_optional_osc4_ansi_blue() -> None:
    """启动探测应发送 OSC 4;4;? 并解析 ansi_blue（兼容 ST/BEL 与 2/4 位十六进制），写入能力缓存。"""
    from weread_cli.terminal.startup import _terminal_reply

    bel_probe = _terminal_reply(
        b"\x1b]4;4;rgb:1a/5f/b4\x07\x1b_Gi=31;OK\x1b\\\x1b[6;24;12t"
        b"\x1b]10;rgb:ff/ee/dd\x07\x1b]11;rgb:00/11/22\x07"
    )
    assert bel_probe.ansi_blue == "#1a5fb4"

    master, slave = pty.openpty()
    code = (
        "from weread_cli.terminal.startup import probe_terminal, initialize_graphics; "
        "import json; from dataclasses import asdict; "
        "probe = probe_terminal(timeout=0.3); "
        "initialize_graphics(probe); "
        "from weread_cli.terminal.terminal import terminal_capabilities; "
        "caps = terminal_capabilities(); "
        "print('RESULT' + json.dumps({'probe': asdict(probe), 'ansi_blue': caps.ansi_blue}))"
    )
    process = subprocess.Popen(
        [sys.executable, "-c", code],
        stdin=slave,
        stdout=slave,
        stderr=slave,
        env=_minimal_subprocess_env(),
    )
    data = b""
    sent = False
    deadline = monotonic() + 5
    try:
        while monotonic() < deadline:
            if select.select([master], [], [], 0.1)[0]:
                try:
                    part = os.read(master, 4096)
                except OSError:
                    break
                if not part:
                    break
                data += part
                if b"\x1b]4;4;?" in data and not sent:
                    os.write(
                        master,
                        b"\x1b]4;4;rgb:1a1a/5f5f/b4b4\x1b\\"
                        b"\x1b_Gi=31;OK\x1b\\"
                        b"\x1b[6;24;12t"
                        b"\x1b]10;rgb:ffff/eeee/dddd\x1b\\"
                        b"\x1b]11;rgb:0000/1111/2222\x07",
                    )
                    sent = True
                if b"RESULT" in data and b"\n" in data.split(b"RESULT", 1)[1]:
                    break
        process.wait(timeout=2)
        assert process.returncode == 0, data.decode(errors="replace")
        assert sent, "probe_terminal 应发送 OSC 4;4;? 查询 ANSI 4 号色"
        payload = json.loads(data.split(b"RESULT", 1)[1].strip())
        assert payload["probe"]["ansi_blue"] == "#1a5fb4"
        assert payload["ansi_blue"] == "#1a5fb4"
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        os.close(master)
        os.close(slave)
