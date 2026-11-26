"""安全诊断的持久化、脱敏及失败隔离回归。"""

import logging
from pathlib import Path

import pytest

from weread_tui.core import diagnostics


def test_log_contains_only_safe_metadata(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """tmp_path 隔离日志；monkeypatch 避免访问真实用户目录。"""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    assert diagnostics.configure(True)
    try:
        raise ValueError("正文 Cookie secret")
    except ValueError as error:
        diagnostics.failure("render.result", error, returncode=-9)
    with diagnostics.phase("render.worker"):
        pass
    content = (tmp_path / ".local/state/weread-tui/weread.log").read_text()
    assert "ValueError" in content and '"signal": 9' in content
    assert "elapsed_ms" in content and "render.worker" in content
    assert "secret" not in content and "Cookie" not in content
    handler = diagnostics.logger.handlers[0]
    assert isinstance(handler, logging.handlers.RotatingFileHandler)
    assert handler.maxBytes == 5 * 1024 * 1024 and handler.backupCount == 3


@pytest.mark.parametrize("failure_point", ["write", "rollover"])
def test_runtime_log_failure_does_not_escape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure_point: str,
) -> None:
    """failure_point 复现写入及轮转故障，stderr 同时失效也不打断业务。"""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    assert diagnostics.configure()
    handler = diagnostics.logger.handlers[0]
    assert isinstance(handler, diagnostics._SafeRotatingHandler)

    def unavailable(*args: object, **kwargs: object) -> None:
        """args/kwargs 接收被替换接口的参数，模拟存储故障。"""
        raise OSError("sensitive details")

    monkeypatch.setattr(diagnostics, "_warned", False)
    monkeypatch.setattr(diagnostics.sys, "stderr", None)
    if failure_point == "write":
        monkeypatch.setattr(handler.stream, "write", unavailable)
    else:
        monkeypatch.setattr(handler, "shouldRollover", lambda record: True)
        monkeypatch.setattr(handler, "doRollover", unavailable)
    diagnostics.failure("render", ValueError("secret"))
    diagnostics.failure("render", ValueError("secret"))
    assert diagnostics._warned


def test_log_creation_failure_is_nonfatal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """tmp_path 下的文件阻断日志目录创建，configure 只返回失败。"""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    (tmp_path / ".local").write_text("blocked")
    assert not diagnostics.configure()
    diagnostics.failure("render", RuntimeError("secret"))
