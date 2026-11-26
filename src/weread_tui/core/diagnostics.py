"""本地轮转诊断，只记录安全元数据与堆栈位置。"""

import json
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
from traceback import extract_tb

logger = logging.getLogger("weread_tui")
logger.addHandler(logging.NullHandler())


def configure(debug: bool = False) -> bool:
    """debug 开启阶段诊断；目录不可写时返回失败，不影响阅读。"""
    try:
        directory = Path.home() / ".local/state/weread-tui"
        directory.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(directory / "weread.log", maxBytes=5 * 1024 * 1024,
                                      backupCount=3, encoding="utf-8")
    except OSError:
        return False
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG if debug else logging.WARNING)
    logger.propagate = False
    return True


def failure(stage: str, error: BaseException) -> None:
    """记录 stage 和 error 类型、代码位置，不记录异常文本或局部变量。"""
    frames = [{"file": Path(frame.filename).name, "function": frame.name, "line": frame.lineno}
              for frame in extract_tb(error.__traceback__)]
    logger.error(json.dumps({"stage": stage, "exception": type(error).__name__, "frames": frames}))
