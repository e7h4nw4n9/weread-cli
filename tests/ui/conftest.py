"""界面测试固定外部系统浏览器查询与即时任务调度，不依赖测试主机的桌面会话。"""

from collections.abc import AsyncIterator, Iterator

import pytest
from support.fake_render_worker import FakeRenderWorker
from support.ui_boundaries import eager_task_factory_context, install_browser_system_boundary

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
    with eager_task_factory_context():
        yield


@pytest.fixture(autouse=True)
def browser_system_boundary(monkeypatch: pytest.MonkeyPatch) -> None:
    """仅替换 osascript 系统边界，保留实际浏览器检测、身份传递及根级 pbcopy 守卫。"""
    install_browser_system_boundary(monkeypatch)
