"""本地轮转诊断，只记录安全元数据与堆栈位置。"""

import json
import logging
import sys
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from logging.handlers import RotatingFileHandler
from pathlib import Path
from time import monotonic
from traceback import extract_tb

from weread_cli.core.paths import log_dir

logger = logging.getLogger("weread_cli")
logger.addHandler(logging.NullHandler())
_warned = False

LOG_LEVEL_ENV = "WEREAD_LOG_LEVEL"
_INVALID_LEVEL_MESSAGE = "日志等级仅支持 error、warning、info、debug。"
LOG_LEVELS: dict[str, int] = {
    "error": logging.ERROR,
    "warning": logging.WARNING,
    "info": logging.INFO,
    "debug": logging.DEBUG,
}
_LEVEL_NAMES: dict[int, str] = {value: name for name, value in LOG_LEVELS.items()}


def parse_log_level(value: str) -> int:
    """大小写不敏感解析日志等级名称 value，非法值抛 ValueError。"""
    level = LOG_LEVELS.get(value.strip().lower())
    if level is None:
        raise ValueError(_INVALID_LEVEL_MESSAGE)
    return level


def resolve_log_level(debug: bool = False, level: str | int | None = None) -> int:
    """解析生效日志等级：显式 level 优先，其次 debug 升级为 DEBUG，默认 WARNING。"""
    if level is not None:
        if isinstance(level, str):
            return parse_log_level(level)
        if level in _LEVEL_NAMES:
            return level
        raise ValueError(_INVALID_LEVEL_MESSAGE)
    return logging.DEBUG if debug else logging.WARNING


def current_level_name() -> str:
    """返回当前诊断日志生效等级名称，未配置时返回默认 warning。"""
    return _LEVEL_NAMES.get(logger.level, "warning")


def _warn_once() -> None:
    """日志不可用时最多提醒一次，stderr 不可写也不影响业务。"""
    global _warned
    if _warned:
        return
    _warned = True
    try:
        if sys.stderr is None:
            return
        print("本地诊断日志写入失败。", file=sys.stderr)
    except Exception:
        pass


class _SafeRotatingHandler(RotatingFileHandler):
    """隔离运行时写入及轮转错误，禁止 logging 输出原始异常。"""

    def handleError(self, record: logging.LogRecord) -> None:
        """record 的写入失败只触发固定提醒。"""
        _warn_once()


def reset() -> None:
    """关闭并清理全局诊断日志句柄，恢复默认等级、NullHandler 与一次性告警标记。"""
    global _warned
    for previous in list(logger.handlers):
        logger.removeHandler(previous)
        with suppress(Exception):
            previous.close()
    logger.addHandler(logging.NullHandler())
    logger.setLevel(logging.NOTSET)
    logger.propagate = False
    _warned = False


def configure(debug: bool = False, *, level: str | int | None = None) -> bool:
    """按 debug 与显式 level 配置日志；目录不可写时返回失败，不影响阅读。"""
    resolved = resolve_log_level(debug=debug, level=level)
    for previous in list(logger.handlers):
        logger.removeHandler(previous)
        with suppress(Exception):
            previous.close()
    logger.propagate = False
    logger.setLevel(resolved)
    try:
        directory = log_dir()
        directory.mkdir(parents=True, exist_ok=True)
        handler = _SafeRotatingHandler(
            directory / "weread.log", maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8"
        )
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        logger.addHandler(handler)
    except Exception:
        logger.addHandler(logging.NullHandler())
        _warn_once()
        return False
    return True


def _record(level: int, metadata: dict[str, object]) -> None:
    """仅写入调用方构建的安全 metadata，level 决定诊断级别。"""
    if not logger.isEnabledFor(level):
        return
    try:
        logger.log(level, json.dumps(metadata))
    except Exception:
        _warn_once()


def event(level: int, stage: str, **metadata: object) -> None:
    """按 level 记录 stage 及调用方传入的脱敏 metadata。"""
    _record(level, {"stage": stage, **metadata})


def debug(stage: str, **metadata: object) -> None:
    """记录 DEBUG 级 stage 及脱敏 metadata 事件。"""
    event(logging.DEBUG, stage, **metadata)


def info(stage: str, **metadata: object) -> None:
    """记录 INFO 级 stage 及脱敏 metadata 核心操作事件。"""
    event(logging.INFO, stage, **metadata)


def warning(stage: str, **metadata: object) -> None:
    """记录 WARNING 级 stage 及脱敏 metadata 可恢复告警事件。"""
    event(logging.WARNING, stage, **metadata)


def failure(
    stage: str, error: BaseException, *, returncode: int | None = None, **metadata: object
) -> None:
    """记录 stage、error 类型、代码位置、returncode 及安全 metadata，不保存异常文本。"""
    try:
        frames = [
            {"file": Path(frame.filename).name, "function": frame.name, "line": frame.lineno}
            for frame in extract_tb(error.__traceback__)
        ]
        _record(
            logging.ERROR,
            {
                "stage": stage,
                "exception": type(error).__name__,
                "frames": frames,
                "returncode": returncode,
                "signal": -returncode if returncode and returncode < 0 else None,
                **metadata,
            },
        )
    except Exception:
        _warn_once()


@contextmanager
def phase(stage: str) -> Iterator[None]:
    """debug 模式记录 stage 的开始、完成与耗时，不接收正文或凭据。"""
    started = monotonic()
    _record(logging.DEBUG, {"stage": stage, "event": "start"})
    try:
        yield
    finally:
        _record(
            logging.DEBUG,
            {
                "stage": stage,
                "event": "finish",
                "elapsed_ms": round((monotonic() - started) * 1000),
            },
        )
