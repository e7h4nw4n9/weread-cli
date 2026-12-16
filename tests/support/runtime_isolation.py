"""根测试夹具：隔离 XDG 运行目录并在每条用例后自动复位全局诊断日志状态。"""

from collections.abc import Iterator
from pathlib import Path

import pytest

from weread_cli.core import diagnostics


@pytest.fixture(autouse=True)
def isolate_runtime_paths_and_diagnostics(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[None]:
    """默认将 XDG 配置/数据/状态/缓存目录隔离到 tmp_path，并在用例结束后复位全局诊断 logger。"""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / ".config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / ".local/share"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / ".local/state"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / ".cache"))
    try:
        yield
    finally:
        diagnostics.reset()
