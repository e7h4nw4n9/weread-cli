"""界面测试固定外部系统浏览器查询，不依赖测试主机的桌面会话。"""
import json
import subprocess
from typing import Any
import pytest


@pytest.fixture(autouse=True)
def browser_system_boundary(monkeypatch: pytest.MonkeyPatch) -> None:
    """仅替换 osascript 系统边界，保留实际浏览器检测及身份传递逻辑。"""
    original = subprocess.run
    def run(command: Any, *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        """浏览器查询返回固定元数据，其余系统进程沿用真实实现。"""
        if isinstance(command, list) and command[0] == '/usr/bin/osascript':
            return subprocess.CompletedProcess(command, 0, json.dumps({'id':'com.google.Chrome','version':'158.0.8127.38'}))
        return original(command, *args, **kwargs)
    monkeypatch.setattr(subprocess, 'run', run)
