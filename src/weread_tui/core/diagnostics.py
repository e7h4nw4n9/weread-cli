"""本地轮转诊断，只记录安全元数据与堆栈位置。"""

from contextlib import contextmanager
import json
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import sys
from time import monotonic
from traceback import extract_tb
from collections.abc import Iterator

logger = logging.getLogger("weread_tui")
logger.addHandler(logging.NullHandler())
_warned = False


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


def configure(debug: bool = False) -> bool:
    """debug 开启阶段诊断；目录不可写时返回失败，不影响阅读。"""
    for previous in list(logger.handlers):
        logger.removeHandler(previous)
        try:
            previous.close()
        except Exception:
            pass
    logger.propagate = False
    logger.setLevel(logging.DEBUG if debug else logging.WARNING)
    try:
        directory = Path.home() / ".local/state/weread-tui"
        directory.mkdir(parents=True, exist_ok=True)
        handler = _SafeRotatingHandler(directory / "weread.log", maxBytes=5 * 1024 * 1024,
                                       backupCount=3, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        logger.addHandler(handler)
    except Exception:
        logger.addHandler(logging.NullHandler())
        _warn_once()
        return False
    return True


def _record(level: int, metadata: dict[str, object]) -> None:
    """仅写入调用方构建的安全 metadata，level 决定诊断级别。"""
    try:
        logger.log(level, json.dumps(metadata))
    except Exception:
        _warn_once()


def failure(stage: str, error: BaseException, *, returncode: int | None = None) -> None:
    """记录 stage、error 类型、代码位置与 returncode，不保存异常文本。"""
    try:
        frames = [{"file": Path(frame.filename).name, "function": frame.name, "line": frame.lineno}
                  for frame in extract_tb(error.__traceback__)]
        _record(logging.ERROR, {"stage": stage, "exception": type(error).__name__, "frames": frames,
                               "returncode": returncode, "signal": -returncode if returncode and returncode < 0 else None})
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
        _record(logging.DEBUG, {"stage": stage, "event": "finish", "elapsed_ms": round((monotonic() - started) * 1000)})
