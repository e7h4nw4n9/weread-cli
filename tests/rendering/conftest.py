"""原生排版契约测试共享夹具：按模块复用单一长驻 RenderWorkerProcess，减少重复冷启动。"""

from collections.abc import AsyncIterator

import pytest_asyncio

from weread_cli.rendering.graphics_render import RenderWorkerProcess


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def native_render_worker() -> AsyncIterator[RenderWorkerProcess]:
    """为同一原生排版契约测试模块提供共享长驻子进程，模块结束后统一优雅关闭。"""
    worker = RenderWorkerProcess()
    await worker.warm_up()
    try:
        yield worker
    finally:
        await worker.close()
