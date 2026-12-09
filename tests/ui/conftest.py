"""界面测试固定外部系统浏览器查询与即时任务调度，不依赖测试主机的桌面会话。"""

import asyncio
import json
import subprocess
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest
from support.fake_render_worker import FakeRenderWorker

from weread_cli.rendering import graphics_render
from weread_cli.terminal import terminal


@pytest.fixture(autouse=True)
def terminal_cell_size_boundary() -> Iterator[None]:
    """统一通过终端适配器公开接缝初始化并还原单元格像素缓存，避免界面测试触及私有缓存。"""
    with terminal.override_terminal_cell_size(8, 16):
        yield


@pytest.fixture(autouse=True)
def render_worker_boundary(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """未标记 macos_native 的界面测试默认跨 RenderWorker 接缝使用内存分页适配器；原生冒烟用例放行真实子进程。"""
    if request.node.get_closest_marker("macos_native") is not None:
        return
    monkeypatch.setattr(graphics_render, "create_render_worker", FakeRenderWorker)


@pytest.fixture(autouse=True)
async def eager_task_factory_boundary() -> AsyncIterator[None]:
    """全局启用 Textual 正式运行使用的 eager_task_factory，并在测试结束后恢复原任务工厂。"""
    loop = asyncio.get_running_loop()
    previous = loop.get_task_factory()
    loop.set_task_factory(asyncio.eager_task_factory)
    try:
        yield
    finally:
        loop.set_task_factory(previous)


@pytest.fixture(autouse=True)
def browser_system_boundary(monkeypatch: pytest.MonkeyPatch) -> None:
    """仅替换 osascript 系统边界，保留实际浏览器检测及身份传递逻辑。"""
    original = subprocess.run

    def run(command: Any, *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        """浏览器查询返回固定元数据，其余系统进程沿用真实实现。"""
        if isinstance(command, list) and command[0] == "/usr/bin/osascript":
            return subprocess.CompletedProcess(
                command, 0, json.dumps({"id": "com.google.Chrome", "version": "158.0.8127.38"})
            )
        return original(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
