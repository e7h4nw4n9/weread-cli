"""验证全局测试隔离插件的环境变量清洗、Fail-Fast 护栏、慢调度压测开关与异步超时兜底。"""

import asyncio
import io
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from support import runtime_isolation
from support.fake_render_worker import FakeRenderWorker
from support.ui_boundaries import install_browser_system_boundary

from weread_cli.account.credentials import Credentials, CredentialStore
from weread_cli.core.models import Book, Chapter, ChapterDocument
from weread_cli.terminal.clipboard import copy_to_clipboard
from weread_cli.terminal.terminal import TerminalCapabilities
from weread_cli.ui.graphics_screen import GraphicsRenderOptions, GraphicsScreen
from weread_cli.weread.provider import WereadProvider


def test_pytest_configure_clears_textual_env_vars(monkeypatch: pytest.MonkeyPatch) -> None:
    """pytest_configure 应在导入界面框架前清除宿主机残留的 TEXTUAL_* 环境变量。"""
    monkeypatch.setenv("TEXTUAL_DRIVER", "fake-driver")
    monkeypatch.setenv("TEXTUAL_LOG", "/tmp/leak.log")

    runtime_isolation.pytest_configure(config=None)

    assert "TEXTUAL_DRIVER" not in os.environ
    assert "TEXTUAL_LOG" not in os.environ


def test_autouse_fixture_strips_polluting_host_env_vars() -> None:
    """用例级自动夹具应清除宿主机终端、CI、日志、安装来源与令牌环境变量。"""
    for key in (
        "GITHUB_ACTIONS",
        "FORCE_COLOR",
        "NO_COLOR",
        "TERM",
        "COLORTERM",
        "TERM_PROGRAM",
        "COLUMNS",
        "LINES",
        "CLICOLOR",
        "CLICOLOR_FORCE",
        "WEREAD_LOG_LEVEL",
        "WEREAD_CLI_INSTALL_SOURCE",
        "WEREAD_CLI_HOMEBREW_LIB",
        "WEREAD_PYTHON",
        "GITHUB_TOKEN",
        "GH_TOKEN",
    ):
        assert key not in os.environ
    assert not [key for key in os.environ if key.startswith("TEXTUAL_")]


@pytest.mark.parametrize(
    "command",
    [
        ["/usr/bin/pbcopy"],
        ["pbcopy"],
        ("/usr/bin/pbcopy",),
        [Path("/usr/bin/pbcopy")],
        "/usr/bin/pbcopy",
        "pbcopy --help",
        Path("/usr/bin/pbcopy"),
    ],
)
def test_pbcopy_guard_fails_fast_for_all_command_shapes(command: Any) -> None:
    """宿主机 pbcopy 守卫必须兼容序列、Path 与字符串形式并一律抛 AssertionError。"""
    with pytest.raises(AssertionError, match="pbcopy"):
        subprocess.run(command)


def test_pbcopy_guard_accepts_keyword_args_and_tolerates_empty_command() -> None:
    """守卫支持 args 关键字传参，且遇到空命令不会在守卫逻辑内误报。"""
    with pytest.raises(AssertionError, match="pbcopy"):
        subprocess.run(args=["/usr/bin/pbcopy"])

    with pytest.raises((IndexError, ValueError, FileNotFoundError)):
        subprocess.run([])


def test_pbcopy_guard_prevents_silent_osc52_fallback() -> None:
    """未注入 runner 调用 copy_to_clipboard 时必须直接 AssertionError，严禁静默回退 OSC 52。"""
    stream = io.StringIO()
    with pytest.raises(AssertionError, match="pbcopy"):
        copy_to_clipboard("测试正文", platform="darwin", stream=stream)
    assert stream.getvalue() == ""


def test_browser_boundary_chains_with_root_pbcopy_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    """UI 层的 osascript 替身必须与根级 pbcopy 守卫链式协同，不得覆盖剪贴板拦截。"""
    install_browser_system_boundary(monkeypatch)
    browser = subprocess.run(["/usr/bin/osascript", "-e", "demo"])
    assert browser.returncode == 0
    assert "com.google.Chrome" in str(browser.stdout)

    with pytest.raises(AssertionError, match="pbcopy"):
        subprocess.run(["/usr/bin/pbcopy"])


async def test_keychain_and_graphics_clipboard_default_guards_fail_fast(tmp_path: Path) -> None:
    """未显式替身注入时，CredentialStore.system 与图形屏默认剪贴板写入均立即抛 AssertionError。"""
    with pytest.raises(AssertionError, match="Keychain"):
        CredentialStore.system()

    provider = WereadProvider(
        Credentials(vid="reader", skey="session"),
        httpx.MockTransport(lambda _request: httpx.Response(200, json={})),
        tmp_path,
    )
    document = ChapterDocument(
        Book("reader", "1", "书名"), Chapter("2", "第一章"), "<p>正文</p>", "epub"
    )
    screen = GraphicsScreen(
        provider,
        document,
        TerminalCapabilities(8, 16, True),
        render=GraphicsRenderOptions(worker=FakeRenderWorker()),
    )
    try:
        with pytest.raises(AssertionError, match="write_clipboard"):
            screen.write_clipboard("测试选区")
    finally:
        await screen.session.close()


async def test_stress_thread_delay_zero_keeps_original_to_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """压测开关未设置或 <= 0 时完全不包装 asyncio.to_thread，保持零额外开销。"""
    original = asyncio.to_thread
    monkeypatch.delenv("WEREAD_TEST_STRESS_THREAD_DELAY_MS", raising=False)
    runtime_isolation.install_stress_thread_delay(monkeypatch)
    assert asyncio.to_thread is original

    monkeypatch.setenv("WEREAD_TEST_STRESS_THREAD_DELAY_MS", "0")
    runtime_isolation.install_stress_thread_delay(monkeypatch)
    assert asyncio.to_thread is original


async def test_stress_thread_delay_positive_sleeps_before_delegating(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """压测开关大于 0 时，必须在进入原始 asyncio.to_thread 前插入对应毫秒级异步等待。"""
    events: list[tuple[str, Any]] = []

    async def fake_sleep(seconds: float) -> None:
        events.append(("sleep", seconds))

    async def fake_to_thread(func: Any, *args: Any, **kwargs: Any) -> Any:
        events.append(("to_thread", func(*args, **kwargs)))
        return events[-1][1]

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(asyncio, "to_thread", fake_to_thread)
    monkeypatch.setenv("WEREAD_TEST_STRESS_THREAD_DELAY_MS", "5")
    runtime_isolation.install_stress_thread_delay(monkeypatch)

    result = await asyncio.to_thread(lambda x: x + 1, 41)

    assert result == 42
    assert events == [("sleep", 0.005), ("to_thread", 42)]


def test_async_timeout_hook_cancels_hanging_non_native_and_skips_native_and_sync(
    tmp_path: Path,
) -> None:
    """验证 pytest_runtest_call 60s 兜底钩子在真实 pytest-asyncio 生命周期内正确生效与豁免。"""
    conftest = tmp_path / "conftest.py"
    conftest.write_text(
        "from support import runtime_isolation\n"
        "pytest_plugins = ['support.runtime_isolation']\n"
        "runtime_isolation.ASYNC_TEST_TIMEOUT_SECONDS = 0.05\n",
        encoding="utf-8",
    )
    sample = tmp_path / "test_timeout_probe.py"
    sample.write_text(
        "import asyncio\n"
        "import time\n"
        "import pytest\n\n"
        "async def test_hanging_non_native() -> None:\n"
        "    await asyncio.sleep(5.0)\n\n"
        "@pytest.mark.macos_native\n"
        "async def test_macos_native_exempt() -> None:\n"
        "    await asyncio.sleep(0.08)\n\n"
        "def test_sync_exempt() -> None:\n"
        "    time.sleep(0.08)\n",
        encoding="utf-8",
    )

    repo_root = Path(__file__).resolve().parents[2]
    env = dict(os.environ)
    env["PYTHONPATH"] = f"{repo_root / 'src'}{os.pathsep}{repo_root / 'tests'}"
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-o",
            "asyncio_mode=auto",
            "-o",
            "asyncio_default_fixture_loop_scope=function",
            "-o",
            "markers=macos_native",
            str(sample),
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    output = completed.stdout + "\n" + completed.stderr
    assert completed.returncode == 1, output
    assert "FAILED" in output and "test_hanging_non_native" in output, output
    assert "TimeoutError" in output, output
    assert "1 failed, 2 passed" in output, output
