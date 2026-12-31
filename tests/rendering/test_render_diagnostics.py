"""渲染子进程故障边界不依赖原生库或真实正文。"""

import asyncio
from pathlib import Path
from typing import Any

import pytest

from weread_cli.rendering import graphics_render, render_process


@pytest.mark.parametrize(
    ("output", "code", "stage"),
    [
        (b"", 0, "render.empty"),
        (b"[]", 0, "render.result"),
        (b"not-json", 0, "render.result"),
        (b'{"error":"secret"}', 0, "render.worker_error"),
        (b'{"error":"secret"}', 1, "render.worker_error"),
        (b"", 1, "render.exit"),
        (b"", -9, "render.signal"),
        (b'{"page_count": "bad", "spans": []}', 0, "render.result"),
    ],
)
async def test_render_fault_classification(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    output: bytes,
    code: int,
    stage: str,
) -> None:
    """output/code 模拟进程结果，stage 是期望的安全诊断分类。"""
    stages: list[str] = []

    class FakeStdin:
        """只模拟长驻子进程的逐行输入管道。"""

        def __init__(self) -> None:
            """初始化未关闭状态的模拟输入管道。"""
            self._closed = False

        def is_closing(self) -> bool:
            """返回输入管道是否已关闭。"""
            return self._closed

        def write(self, data: bytes) -> None:
            """接收任务数据 data，不做真实进程 I/O。"""

        async def drain(self) -> None:
            """模拟输入刷新完成。"""

        def close(self) -> None:
            """标记输入管道关闭。"""
            self._closed = True

    class Process:
        """只模拟已退出长驻进程的逐行通信和回收。"""

        pid = 10001
        returncode = code

        def __init__(self) -> None:
            """初始化已填充测试输出并立即 EOF 的模拟进程流。"""
            self.stdin = FakeStdin()
            self.stdout = asyncio.StreamReader()
            if output:
                self.stdout.feed_data(output)
            self.stdout.feed_eof()

        async def wait(self) -> int:
            """返回已退出进程状态。"""
            return code

    async def spawn(*args: Any, **kwargs: Any) -> Any:
        """args/kwargs 保留生产调用签名，返回模拟进程。"""
        return Process()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(
        render_process, "failure", lambda name, error, **metadata: stages.append(name)
    )
    session = graphics_render.RenderSession(tmp_path)
    try:
        with pytest.raises(graphics_render.RenderError) as error:
            await session._run({"action": "paginate"})
        assert stage in stages
        assert "secret" not in str(error.value)
    finally:
        await session.close()


async def test_spawn_failure_is_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """monkeypatch 模拟系统无法创建进程，不需要真实原生依赖。"""
    stages: list[str] = []

    async def spawn(*args: Any, **kwargs: Any) -> Any:
        """args/kwargs 接收进程参数并模拟创建失败。"""
        raise OSError("secret")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(
        render_process, "failure", lambda name, error, **metadata: stages.append(name)
    )
    session = graphics_render.RenderSession(tmp_path)
    try:
        with pytest.raises(graphics_render.RenderError):
            await session._run({"action": "paginate"})
        assert stages == ["render.spawn"]
    finally:
        await session.close()


async def test_normal_cancellation_is_not_a_fault(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """tmp_path 隔离缓存；创建任务被正常取消时不得写故障日志。"""
    stages: list[str] = []
    started = asyncio.Event()

    class FakeStdin:
        """模拟长驻子进程写入后即标记任务开始。"""

        def __init__(self) -> None:
            """初始化未关闭状态的模拟输入管道。"""
            self._closed = False

        def is_closing(self) -> bool:
            """返回输入管道是否已关闭。"""
            return self._closed

        def write(self, data: bytes) -> None:
            """接收任务数据 data。"""

        async def drain(self) -> None:
            """通知测试任务已发出，等待被取消。"""
            started.set()

        def close(self) -> None:
            """标记输入管道关闭。"""
            self._closed = True

    class Process:
        """模拟等待响应的长驻进程，保留取消后的回收状态。"""

        pid = 10002
        returncode: int | None = None

        def __init__(self) -> None:
            """初始化阻塞等待响应的模拟进程管道。"""
            self.stdin = FakeStdin()
            self.stdout = asyncio.StreamReader()

        def kill(self) -> None:
            """记录进程已结束。"""
            self.returncode = -9

        async def wait(self) -> int | None:
            """返回回收结果。"""
            return self.returncode

    async def spawn(*args: Any, **kwargs: Any) -> Any:
        """args/kwargs 接收生产进程参数。"""
        return Process()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(
        render_process, "failure", lambda name, error, **metadata: stages.append(name)
    )
    session = graphics_render.RenderSession(tmp_path)
    task = asyncio.create_task(session._run({"action": "paginate"}))
    try:
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not stages
    finally:
        await session.close()


def test_render_environment_propagates_log_level(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """render_environment 透传当前生效日志等级至 WEREAD_LOG_LEVEL。"""
    from weread_cli.core import diagnostics

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    assert diagnostics.configure(level="info")
    assert graphics_render.render_environment()[diagnostics.LOG_LEVEL_ENV] == "info"
    assert diagnostics.configure(True)
    assert graphics_render.render_environment()[diagnostics.LOG_LEVEL_ENV] == "debug"


@pytest.mark.parametrize(
    ("level_name", "expect_native"),
    [
        ("debug", True),
        ("warning", False),
    ],
)
def test_render_worker_reads_log_level_from_environment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    level_name: str,
    expect_native: bool,
) -> None:
    """render_worker 按 WEREAD_LOG_LEVEL 同步日志级别，控制 render.native 阶段日志。"""
    import io
    import json
    import sys

    from weread_cli.core import diagnostics
    from weread_cli.rendering import render_worker

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv(diagnostics.LOG_LEVEL_ENV, level_name)
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(json.dumps({"action": "rasterize", "directory": str(tmp_path), "index": 0})),
    )
    monkeypatch.setattr(render_worker, "rasterize", lambda directory, index: None)

    render_worker.main()
    content = (tmp_path / ".local/state/weread-cli/weread.log").read_text()
    assert ('"stage": "render.native"' in content) is expect_native
