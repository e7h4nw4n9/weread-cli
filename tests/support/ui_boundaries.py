"""共享界面运行时测试边界：复用 eager_task_factory、单元格像素尺寸与 osascript 系统隔离。"""

from __future__ import annotations

import asyncio
import json
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest

from weread_cli.terminal import terminal


@contextmanager
def eager_task_factory_context() -> Iterator[None]:
    """在当前事件循环中启用 Textual 正式运行使用的 eager_task_factory，退出时恢复原工厂。"""
    loop = asyncio.get_running_loop()
    previous = loop.get_task_factory()
    loop.set_task_factory(asyncio.eager_task_factory)
    try:
        yield
    finally:
        loop.set_task_factory(previous)


def install_browser_system_boundary(monkeypatch: pytest.MonkeyPatch) -> None:
    """仅替换 osascript 浏览器查询边界，其余命令透传给当前 subprocess.run（保留根级 pbcopy 守卫）。"""
    original = subprocess.run

    def run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        """浏览器查询返回固定元数据，其余系统进程交由上层已安装的 subprocess.run 处理。"""
        command = args[0] if args else kwargs.get("args")
        if isinstance(command, list) and command and command[0] == "/usr/bin/osascript":
            return subprocess.CompletedProcess(
                command, 0, json.dumps({"id": "com.google.Chrome", "version": "158.0.8127.38"})
            )
        return original(*args, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)


@contextmanager
def ui_runtime_boundaries(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """为非 tests/ui 目录中的应用测试统一启用急切任务工厂、终端单元格尺寸与 osascript 隔离。"""
    install_browser_system_boundary(monkeypatch)
    with eager_task_factory_context(), terminal.override_terminal_cell_size(8, 16):
        yield
