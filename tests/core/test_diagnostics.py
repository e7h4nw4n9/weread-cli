"""安全诊断的持久化、脱敏及失败隔离回归。"""

import logging
import sys
from pathlib import Path

import pytest

from weread_cli.core import diagnostics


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
    content = (tmp_path / ".local/state/weread-cli/weread.log").read_text()
    assert "ValueError" in content and '"signal": 9' in content
    assert "elapsed_ms" in content and "render.worker" in content
    assert "secret" not in content and "Cookie" not in content
    handler = diagnostics.logger.handlers[0]
    assert isinstance(handler, logging.handlers.RotatingFileHandler)
    assert handler.maxBytes == 5 * 1024 * 1024 and handler.backupCount == 3


@pytest.mark.parametrize("failure_point", ["write", "rollover"])
def test_runtime_log_failure_does_not_escape(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_point: str,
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
    monkeypatch.setattr(sys, "stderr", None)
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


def test_parse_and_resolve_log_level() -> None:
    """校验日志等级解析大小写不敏感、非法值报错，以及与 debug 的优先级。"""
    assert diagnostics.parse_log_level("error") == logging.ERROR
    assert diagnostics.parse_log_level("WARNING") == logging.WARNING
    assert diagnostics.parse_log_level("Info") == logging.INFO
    assert diagnostics.parse_log_level("debug") == logging.DEBUG
    with pytest.raises(ValueError, match="日志等级仅支持"):
        diagnostics.parse_log_level("verbose")

    assert diagnostics.resolve_log_level() == logging.WARNING
    assert diagnostics.resolve_log_level(debug=True) == logging.DEBUG
    assert diagnostics.resolve_log_level(debug=True, level="info") == logging.INFO
    assert diagnostics.resolve_log_level(debug=False, level="error") == logging.ERROR
    assert diagnostics.resolve_log_level(level=logging.INFO) == logging.INFO


@pytest.mark.parametrize(
    ("level_name", "expected_stages"),
    [
        ("error", {"s.err"}),
        ("warning", {"s.err", "s.warn"}),
        ("info", {"s.err", "s.warn", "s.info"}),
        ("debug", {"s.err", "s.warn", "s.info", "s.dbg", "s.phase"}),
    ],
)
def test_log_level_filtering_and_safe_metadata(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    level_name: str,
    expected_stages: set[str],
) -> None:
    """level_name 控制四级过滤，failure 附加安全元数据且不泄露原始异常文本。"""
    import json

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    assert diagnostics.configure(level=level_name)
    assert diagnostics.current_level_name() == level_name

    try:
        raise ValueError("secret-exception-text")
    except ValueError as error:
        diagnostics.failure("s.err", error, status_code=502)
    diagnostics.warning("s.warn", count=2)
    diagnostics.info("s.info", book_id="b1")
    diagnostics.debug("s.dbg", page=3)
    with diagnostics.phase("s.phase"):
        pass

    content = (tmp_path / ".local/state/weread-cli/weread.log").read_text()
    assert "secret-exception-text" not in content
    records = [json.loads(line.split(" ", 3)[3]) for line in content.splitlines() if line.strip()]
    stages = {record["stage"] for record in records}
    assert stages == expected_stages
    err_record = next(record for record in records if record["stage"] == "s.err")
    assert err_record["status_code"] == 502 and err_record["exception"] == "ValueError"


def test_reset_closes_handlers_and_restores_default_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """reset 必须关闭既有文件句柄、恢复仅含 NullHandler 与默认告警等级，并清零一次性告警标记。"""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    assert diagnostics.configure(level="debug")
    assert diagnostics.current_level_name() == "debug"
    file_handler = diagnostics.logger.handlers[0]
    assert isinstance(file_handler, logging.handlers.RotatingFileHandler)
    monkeypatch.setattr(diagnostics, "_warned", True)

    diagnostics.reset()

    assert file_handler.stream is None
    assert len(diagnostics.logger.handlers) == 1
    assert isinstance(diagnostics.logger.handlers[0], logging.NullHandler)
    assert diagnostics.current_level_name() == "warning"
    assert diagnostics._warned is False
