"""根测试夹具与钩子：隔离宿主机环境/剪贴板/钥匙串、提供慢调度压测开关与异步单用例超时兜底。"""

from __future__ import annotations

import asyncio
import functools
import inspect
import os
import shlex
import subprocess
from collections.abc import Callable, Generator, Iterator, Sequence
from pathlib import Path
from typing import Any, ParamSpec, TypeVar

import pytest

from weread_cli.core import diagnostics

_P = ParamSpec("_P")
_T = TypeVar("_T")

# 非 macos_native 异步测试的默认单用例超时上限（秒）。
ASYNC_TEST_TIMEOUT_SECONDS: float = 60.0

# 需在每个用例前统一清除的宿主机污染环境变量。
_ISOLATED_ENV_VARS: tuple[str, ...] = (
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
)


def pytest_configure(config: pytest.Config | None) -> None:
    """在测试模块导入 textual.constants 前清除宿主机 TEXTUAL_* 环境变量。"""
    del config
    for key in tuple(os.environ):
        if key.startswith("TEXTUAL_"):
            os.environ.pop(key, None)


def _is_pbcopy_executable(token: str) -> bool:
    """判断单个命令词 token 是否指向宿主机 pbcopy 可执行文件。"""
    if not token:
        return False
    return token in {"/usr/bin/pbcopy", "pbcopy"} or Path(token).name == "pbcopy"


def _is_pbcopy_command(command: object) -> bool:
    """识别 subprocess.run 传入的命令对象是否调用宿主机 pbcopy，兼容空列表/元组/Path/字符串。"""
    if command is None:
        return False
    if isinstance(command, os.PathLike):
        return _is_pbcopy_executable(os.fsdecode(command))
    if isinstance(command, bytes):
        command = os.fsdecode(command)
    if isinstance(command, str):
        text = command.strip()
        if not text:
            return False
        try:
            tokens = shlex.split(text)
        except ValueError:
            tokens = text.split()
        return bool(tokens) and _is_pbcopy_executable(tokens[0])
    if isinstance(command, Sequence):
        if len(command) == 0:
            return False
        first = command[0]
        if isinstance(first, os.PathLike):
            return _is_pbcopy_executable(os.fsdecode(first))
        if isinstance(first, bytes):
            return _is_pbcopy_executable(os.fsdecode(first))
        if isinstance(first, str):
            return _is_pbcopy_executable(first.strip())
    return False


def install_stress_thread_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    """按环境变量 WEREAD_TEST_STRESS_THREAD_DELAY_MS 安装可控 to_thread 延迟；<=0 时零包装直通。"""
    raw = os.environ.get("WEREAD_TEST_STRESS_THREAD_DELAY_MS", "").strip()
    if not raw:
        return
    delay_ms = float(raw)
    if delay_ms <= 0:
        return
    delay_seconds = delay_ms / 1000.0
    original_to_thread = asyncio.to_thread

    async def _delayed_to_thread(
        func: Callable[_P, _T],
        /,
        *args: _P.args,
        **kwargs: _P.kwargs,
    ) -> _T:
        """在进入原始线程池执行前插入毫秒级异步等待，放大取消与调度竞态窗口。"""
        await asyncio.sleep(delay_seconds)
        return await original_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", _delayed_to_thread)


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_runtest_call(item: pytest.Item) -> Generator[None, None, None]:
    """为非 macos_native 的异步测试套上 60s asyncio.wait_for 超时兜底。"""
    if not isinstance(item, pytest.Function) or item.get_closest_marker("macos_native") is not None:
        yield
        return
    original = item.obj
    if not inspect.iscoroutinefunction(original):
        yield
        return

    @functools.wraps(original)
    async def _bounded(*args: object, **kwargs: object) -> object:
        """以纯标准库超时边界执行异步测试协程，超时优雅取消而不中断应用清理链路。"""
        return await asyncio.wait_for(original(*args, **kwargs), timeout=ASYNC_TEST_TIMEOUT_SECONDS)

    item.obj = _bounded
    try:
        yield
    finally:
        item.obj = original


@pytest.fixture(autouse=True)
def isolate_runtime_paths_and_diagnostics(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[None]:
    """统一隔离 XDG 目录、宿主机环境变量、剪贴板/Keychain 边界与慢调度开关，并复位诊断日志。"""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / ".config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / ".local/share"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / ".local/state"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / ".cache"))

    for key in _ISOLATED_ENV_VARS:
        monkeypatch.delenv(key, raising=False)
    for key in tuple(os.environ):
        if key.startswith("TEXTUAL_"):
            monkeypatch.delenv(key, raising=False)

    original_run = subprocess.run

    def _guarded_subprocess_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        """拦截未隔离的宿主机 pbcopy 调用并抛 AssertionError（严禁抛 OSError 以免回退 OSC 52）。"""
        command = args[0] if args else kwargs.get("args")
        if _is_pbcopy_command(command):
            raise AssertionError("测试禁止调用宿主机 pbcopy，请显式注入剪贴板 runner 或替身。")
        return original_run(*args, **kwargs)

    monkeypatch.setattr(subprocess, "run", _guarded_subprocess_run)

    # 延迟导入 UI 与凭据模块，确保 pytest_configure 先于 textual.constants 导入执行。
    from weread_cli.account.credentials import CredentialStore
    from weread_cli.ui import graphics_screen

    def _forbidden_system_keychain(cls: type[CredentialStore]) -> CredentialStore:
        """拦截未显式替换的宿主机 Keychain 访问。"""
        del cls
        raise AssertionError(
            "测试禁止访问宿主机 Keychain，请显式构造 CredentialStore() 或 monkeypatch。"
        )

    def _forbidden_graphics_clipboard(*args: Any, **kwargs: Any) -> Any:
        """拦截未注入 write_clipboard 替身的图形阅读页默认剪贴板写入。"""
        del args, kwargs
        raise AssertionError("UI 测试触发剪贴板写入但未注入 write_clipboard 替身。")

    monkeypatch.setattr(CredentialStore, "system", classmethod(_forbidden_system_keychain))
    monkeypatch.setattr(graphics_screen, "copy_to_clipboard", _forbidden_graphics_clipboard)
    install_stress_thread_delay(monkeypatch)

    try:
        yield
    finally:
        diagnostics.reset()
