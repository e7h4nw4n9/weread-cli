"""轻量只读 TOML 用户配置模型与加载入口。"""

import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

from weread_cli.core.diagnostics import failure, warning
from weread_cli.core.paths import config_path

LineNumberMode = Literal["relative", "absolute", "none"]
_VALID_LINE_NUMBER_MODES: frozenset[str] = frozenset({"relative", "absolute", "none"})


@dataclass(frozen=True)
class LibraryConfig:
    """书架界面配置。"""

    line_numbers: LineNumberMode = "relative"


@dataclass(frozen=True)
class AppConfig:
    """应用只读用户配置根模型。"""

    library: LibraryConfig = LibraryConfig()


@dataclass(frozen=True)
class ConfigLoadResult:
    """配置加载结果，包含生效配置与面向用户的中文告警列表。"""

    config: AppConfig
    warnings: tuple[str, ...] = ()


def load_config(path: Path | None = None) -> ConfigLoadResult:
    """只读加载配置文件 path（默认遵循 XDG_CONFIG_HOME），缺失静默返回默认且绝不写盘。"""
    target = config_path() if path is None else path
    if not target.exists():
        return ConfigLoadResult(AppConfig())

    try:
        raw_bytes = target.read_bytes()
        data = tomllib.loads(raw_bytes.decode("utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        failure("config.load", error)
        return ConfigLoadResult(
            AppConfig(),
            warnings=("配置文件读取或解析失败，已使用默认设置。",),
        )

    warnings_list: list[str] = []
    line_numbers: LineNumberMode = "relative"

    if "library" in data:
        library_section = data["library"]
        if not isinstance(library_section, dict):
            warning("config.invalid_section", key="library")
            warnings_list.append("配置项 [library] 格式无效，已使用默认行号设置。")
        elif "line_numbers" in library_section:
            raw_mode = library_section["line_numbers"]
            if isinstance(raw_mode, str):
                normalized = raw_mode.strip().lower()
                if normalized in _VALID_LINE_NUMBER_MODES:
                    line_numbers = cast(LineNumberMode, normalized)
                else:
                    warning("config.invalid_value", key="library.line_numbers")
                    warnings_list.append(
                        "配置项 library.line_numbers 无效（仅支持 relative/absolute/none），已回退默认相对行号。"
                    )
            else:
                warning("config.invalid_value", key="library.line_numbers")
                warnings_list.append("配置项 library.line_numbers 类型无效，已回退默认相对行号。")

    return ConfigLoadResult(
        config=AppConfig(library=LibraryConfig(line_numbers=line_numbers)),
        warnings=tuple(warnings_list),
    )
