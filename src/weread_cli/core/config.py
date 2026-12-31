"""轻量只读 TOML 本地整体配置模型与加载入口。"""

import math
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, cast

from weread_cli.core.diagnostics import failure, warning
from weread_cli.core.paths import config_path

LineNumberMode = Literal["relative", "absolute", "none"]
PageLayoutMode = Literal["auto", "center", "full"]
LogLevelName = Literal["error", "warning", "info", "debug"]
RenderProtocolMode = Literal["auto", "kitty", "sixel"]

DEFAULT_FONT_SCALE = 1.0
DEFAULT_LINE_HEIGHT = 1.6
DEFAULT_LETTER_SPACING_SCALE = 1.0
DEFAULT_LINE_WIDTH = 36
DEFAULT_PAGE_LAYOUT: PageLayoutMode = "auto"
DEFAULT_MARGIN_Y = 24
DEFAULT_MARGIN_X = 32
DEFAULT_FONT_FAMILY = "'PingFang SC', 'Hiragino Sans GB', 'Heiti SC', sans-serif"
DEFAULT_LOG_LEVEL: LogLevelName = "warning"
DEFAULT_RENDER_PROTOCOL: RenderProtocolMode = "auto"

MIN_FONT_SCALE = 0.5
MAX_FONT_SCALE = 5.0
MIN_LINE_HEIGHT = 0.8
MAX_LINE_HEIGHT = 5.0
MIN_LETTER_SPACING_SCALE = 0.0
MAX_LETTER_SPACING_SCALE = 5.0
MIN_LINE_WIDTH = 20
MAX_LINE_WIDTH = 120
MIN_MARGIN_PX = 0
MAX_MARGIN_PX = 200
MAX_FONT_FAMILY_LENGTH = 256
MIN_VIEWPORT_SIZE = 160
MIN_CONTENT_SIZE = 96

_VALID_LINE_NUMBER_MODES: frozenset[str] = frozenset({"relative", "absolute", "none"})
_VALID_PAGE_LAYOUTS: frozenset[str] = frozenset({"auto", "center", "full"})
_VALID_LOG_LEVELS: frozenset[str] = frozenset({"error", "warning", "info", "debug"})
_VALID_RENDER_PROTOCOLS: frozenset[str] = frozenset({"auto", "kitty", "sixel"})
_FORBIDDEN_FONT_SUBSTRINGS: tuple[str, ...] = (";", "{", "}", "\\", "/*", "*/", "</")


def has_sufficient_viewport(
    width: int,
    height: int,
    *,
    margin_x: int = DEFAULT_MARGIN_X,
    margin_y: int = DEFAULT_MARGIN_Y,
) -> bool:
    """判断视口总尺寸与扣除页边距后的净内容区是否满足最低排版要求。"""
    return (
        width >= MIN_VIEWPORT_SIZE
        and height >= MIN_VIEWPORT_SIZE
        and width - 2 * margin_x >= MIN_CONTENT_SIZE
        and height - 2 * margin_y >= MIN_CONTENT_SIZE
    )


@dataclass(frozen=True)
class LibraryConfig:
    """书架界面配置。"""

    line_numbers: LineNumberMode = "relative"


@dataclass(frozen=True)
class ReaderConfig:
    """阅读页面默认排版配置。"""

    font_scale: float = DEFAULT_FONT_SCALE
    line_height: float = DEFAULT_LINE_HEIGHT
    letter_spacing_scale: float = DEFAULT_LETTER_SPACING_SCALE
    line_width: int = DEFAULT_LINE_WIDTH
    page_layout: PageLayoutMode = DEFAULT_PAGE_LAYOUT
    margin_y: int = DEFAULT_MARGIN_Y
    margin_x: int = DEFAULT_MARGIN_X
    font_family: str = DEFAULT_FONT_FAMILY


@dataclass(frozen=True)
class LoggingConfig:
    """诊断日志配置。"""

    level: LogLevelName = DEFAULT_LOG_LEVEL


@dataclass(frozen=True)
class RenderingConfig:
    """终端图形渲染配置。"""

    protocol: RenderProtocolMode = DEFAULT_RENDER_PROTOCOL


@dataclass(frozen=True)
class AppConfig:
    """应用只读本地整体配置根模型。"""

    library: LibraryConfig = LibraryConfig()
    reader: ReaderConfig = ReaderConfig()
    logging: LoggingConfig = LoggingConfig()
    rendering: RenderingConfig = RenderingConfig()


@dataclass(frozen=True)
class ConfigDiagnostic:
    """配置加载期间记录的脱敏诊断事件，支持在日志系统初始化后延迟落盘。"""

    kind: Literal["warning", "failure"]
    event: str
    key: str | None = None
    error: BaseException | None = None


@dataclass(frozen=True)
class ConfigLoadResult:
    """配置加载结果，包含生效配置、面向用户的中文告警列表、脱敏诊断记录与文件加载标记。"""

    config: AppConfig
    warnings: tuple[str, ...] = ()
    diagnostics: tuple[ConfigDiagnostic, ...] = ()
    loaded_from_file: bool = False


@dataclass
class _ConfigIssues:
    """集中收集配置解析期间的中文告警与脱敏诊断记录。"""

    warnings: list[str] = field(default_factory=list)
    diagnostics: list[ConfigDiagnostic] = field(default_factory=list)

    def invalid_section(self, section_name: str, label: str) -> None:
        """记录配置节类型非法告警。"""
        self.diagnostics.append(
            ConfigDiagnostic(kind="warning", event="config.invalid_section", key=section_name)
        )
        self.warnings.append(f"配置项 [{section_name}] 格式无效，已使用默认{label}。")

    def invalid_value(self, full_key: str, message: str) -> None:
        """记录配置字段非法告警。"""
        self.diagnostics.append(
            ConfigDiagnostic(kind="warning", event="config.invalid_value", key=full_key)
        )
        self.warnings.append(message)


def emit_config_diagnostics(result: ConfigLoadResult) -> None:
    """将配置加载期间收集的脱敏诊断事件写入当前诊断日志。"""
    for item in result.diagnostics:
        if item.kind == "failure" and item.error is not None:
            failure(item.event, item.error)
        elif item.key is not None:
            warning(item.event, key=item.key)
        else:
            warning(item.event)


def _parse_enum_field(
    section: dict[str, Any],
    field_name: str,
    full_key: str,
    valid_values: frozenset[str],
    default: str,
    allowed_hint: str,
    fallback_label: str,
    issues: _ConfigIssues,
) -> str:
    """解析并归一化枚举字符串字段，非法时回退默认值并记录中文告警。"""
    if field_name not in section:
        return default
    raw_value = section[field_name]
    if not isinstance(raw_value, str):
        issues.invalid_value(full_key, f"配置项 {full_key} 类型无效，已回退默认{fallback_label}。")
        return default
    normalized = raw_value.strip().lower()
    if normalized not in valid_values:
        issues.invalid_value(
            full_key,
            f"配置项 {full_key} 无效（仅支持 {allowed_hint}），已回退默认{fallback_label}。",
        )
        return default
    return normalized


def _parse_float_field(
    section: dict[str, Any],
    field_name: str,
    full_key: str,
    minimum: float,
    maximum: float,
    default: float,
    fallback_label: str,
    issues: _ConfigIssues,
) -> float:
    """解析闭区间内的有限浮点字段（拒绝 bool 与非有限值），非法时回退默认值。"""
    if field_name not in section:
        return default
    raw_value = section[field_name]
    if isinstance(raw_value, bool) or not isinstance(raw_value, (int, float)):
        issues.invalid_value(full_key, f"配置项 {full_key} 类型无效，已回退默认{fallback_label}。")
        return default
    value = float(raw_value)
    if not math.isfinite(value) or value < minimum or value > maximum:
        issues.invalid_value(
            full_key,
            f"配置项 {full_key} 超出允许范围（{minimum}–{maximum}），已回退默认{fallback_label}。",
        )
        return default
    return value


def _parse_int_field(
    section: dict[str, Any],
    field_name: str,
    full_key: str,
    minimum: int,
    maximum: int,
    default: int,
    fallback_label: str,
    issues: _ConfigIssues,
) -> int:
    """解析闭区间内的整数字段（拒绝 bool 与浮点），非法时回退默认值。"""
    if field_name not in section:
        return default
    raw_value = section[field_name]
    if isinstance(raw_value, bool) or not isinstance(raw_value, int):
        issues.invalid_value(full_key, f"配置项 {full_key} 类型无效，已回退默认{fallback_label}。")
        return default
    value = int(raw_value)
    if value < minimum or value > maximum:
        issues.invalid_value(
            full_key,
            f"配置项 {full_key} 超出允许范围（{minimum}–{maximum}），已回退默认{fallback_label}。",
        )
        return default
    return value


def _is_safe_font_family(value: str) -> bool:
    """校验字体声明非空、长度可控且不包含可破坏 CSS 规则块的危险字符。"""
    if not value or len(value) > MAX_FONT_FAMILY_LENGTH:
        return False
    if any(ord(char) < 32 or char == "\x7f" for char in value):
        return False
    return not any(token in value for token in _FORBIDDEN_FONT_SUBSTRINGS)


def _parse_line_width(section: dict[str, Any], issues: _ConfigIssues) -> int:
    """解析 reader.line_width，仅允许整数 0（不限制行宽）或 20–120 闭区间。"""
    if "line_width" not in section:
        return DEFAULT_LINE_WIDTH
    raw_value = section["line_width"]
    if isinstance(raw_value, bool) or not isinstance(raw_value, int):
        issues.invalid_value(
            "reader.line_width", "配置项 reader.line_width 类型无效，已回退默认目标行宽。"
        )
        return DEFAULT_LINE_WIDTH
    value = int(raw_value)
    if value != 0 and (value < MIN_LINE_WIDTH or value > MAX_LINE_WIDTH):
        issues.invalid_value(
            "reader.line_width",
            f"配置项 reader.line_width 超出允许范围（0 或 {MIN_LINE_WIDTH}–{MAX_LINE_WIDTH}），已回退默认目标行宽。",
        )
        return DEFAULT_LINE_WIDTH
    return value


def _parse_font_family(section: dict[str, Any], issues: _ConfigIssues) -> str:
    """解析 reader.font_family，拒绝空白或含非法 CSS 字符的声明。"""
    if "font_family" not in section:
        return DEFAULT_FONT_FAMILY
    raw_value = section["font_family"]
    if not isinstance(raw_value, str):
        issues.invalid_value(
            "reader.font_family", "配置项 reader.font_family 类型无效，已回退默认正文字体。"
        )
        return DEFAULT_FONT_FAMILY
    normalized = raw_value.strip()
    if not _is_safe_font_family(normalized):
        issues.invalid_value(
            "reader.font_family", "配置项 reader.font_family 格式无效，已回退默认正文字体。"
        )
        return DEFAULT_FONT_FAMILY
    return normalized


def _parse_library_section(data: dict[str, Any], issues: _ConfigIssues) -> LibraryConfig:
    """解析 [library] 配置段。"""
    if "library" not in data:
        return LibraryConfig()
    section = data["library"]
    if not isinstance(section, dict):
        issues.invalid_section("library", "行号设置")
        return LibraryConfig()
    mode = _parse_enum_field(
        section,
        "line_numbers",
        "library.line_numbers",
        _VALID_LINE_NUMBER_MODES,
        "relative",
        "relative/absolute/none",
        "相对行号",
        issues,
    )
    return LibraryConfig(line_numbers=cast(LineNumberMode, mode))


def _parse_reader_section(data: dict[str, Any], issues: _ConfigIssues) -> ReaderConfig:
    """解析 [reader] 阅读默认排版配置段。"""
    if "reader" not in data:
        return ReaderConfig()
    section = data["reader"]
    if not isinstance(section, dict):
        issues.invalid_section("reader", "阅读排版设置")
        return ReaderConfig()
    return ReaderConfig(
        font_scale=_parse_float_field(
            section,
            "font_scale",
            "reader.font_scale",
            MIN_FONT_SCALE,
            MAX_FONT_SCALE,
            DEFAULT_FONT_SCALE,
            "字号倍率",
            issues,
        ),
        line_height=_parse_float_field(
            section,
            "line_height",
            "reader.line_height",
            MIN_LINE_HEIGHT,
            MAX_LINE_HEIGHT,
            DEFAULT_LINE_HEIGHT,
            "行距",
            issues,
        ),
        letter_spacing_scale=_parse_float_field(
            section,
            "letter_spacing_scale",
            "reader.letter_spacing_scale",
            MIN_LETTER_SPACING_SCALE,
            MAX_LETTER_SPACING_SCALE,
            DEFAULT_LETTER_SPACING_SCALE,
            "字间距倍率",
            issues,
        ),
        line_width=_parse_line_width(section, issues),
        page_layout=cast(
            PageLayoutMode,
            _parse_enum_field(
                section,
                "page_layout",
                "reader.page_layout",
                _VALID_PAGE_LAYOUTS,
                DEFAULT_PAGE_LAYOUT,
                "auto/center/full",
                "宽屏布局策略",
                issues,
            ),
        ),
        margin_y=_parse_int_field(
            section,
            "margin_y",
            "reader.margin_y",
            MIN_MARGIN_PX,
            MAX_MARGIN_PX,
            DEFAULT_MARGIN_Y,
            "上下页边距",
            issues,
        ),
        margin_x=_parse_int_field(
            section,
            "margin_x",
            "reader.margin_x",
            MIN_MARGIN_PX,
            MAX_MARGIN_PX,
            DEFAULT_MARGIN_X,
            "左右页边距",
            issues,
        ),
        font_family=_parse_font_family(section, issues),
    )


def _parse_logging_section(data: dict[str, Any], issues: _ConfigIssues) -> LoggingConfig:
    """解析 [logging] 日志等级配置段。"""
    if "logging" not in data:
        return LoggingConfig()
    section = data["logging"]
    if not isinstance(section, dict):
        issues.invalid_section("logging", "日志等级")
        return LoggingConfig()
    level = _parse_enum_field(
        section,
        "level",
        "logging.level",
        _VALID_LOG_LEVELS,
        DEFAULT_LOG_LEVEL,
        "error/warning/info/debug",
        "日志等级",
        issues,
    )
    return LoggingConfig(level=cast(LogLevelName, level))


def _parse_rendering_section(data: dict[str, Any], issues: _ConfigIssues) -> RenderingConfig:
    """解析 [rendering] 终端图形渲染配置段。"""
    if "rendering" not in data:
        return RenderingConfig()
    section = data["rendering"]
    if not isinstance(section, dict):
        issues.invalid_section("rendering", "图形协议")
        return RenderingConfig()
    protocol = _parse_enum_field(
        section,
        "protocol",
        "rendering.protocol",
        _VALID_RENDER_PROTOCOLS,
        DEFAULT_RENDER_PROTOCOL,
        "auto/kitty/sixel",
        "图形协议",
        issues,
    )
    return RenderingConfig(protocol=cast(RenderProtocolMode, protocol))


def load_config(path: Path | None = None, *, emit_logs: bool = True) -> ConfigLoadResult:
    """只读加载配置文件 path（默认遵循 XDG_CONFIG_HOME），缺失静默返回默认且绝不写盘。

    emit_logs 为 False 时仅收集脱敏诊断记录，便于 CLI 完成日志等级初始化后再补发。
    """
    target = config_path() if path is None else path
    if not target.exists():
        return ConfigLoadResult(AppConfig())

    try:
        raw_bytes = target.read_bytes()
        data = tomllib.loads(raw_bytes.decode("utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        result = ConfigLoadResult(
            AppConfig(),
            warnings=("配置文件读取或解析失败，已使用默认设置。",),
            diagnostics=(ConfigDiagnostic(kind="failure", event="config.load", error=error),),
        )
        if emit_logs:
            emit_config_diagnostics(result)
        return result

    issues = _ConfigIssues()
    result = ConfigLoadResult(
        config=AppConfig(
            library=_parse_library_section(data, issues),
            reader=_parse_reader_section(data, issues),
            logging=_parse_logging_section(data, issues),
            rendering=_parse_rendering_section(data, issues),
        ),
        warnings=tuple(issues.warnings),
        diagnostics=tuple(issues.diagnostics),
        loaded_from_file=True,
    )
    if emit_logs:
        emit_config_diagnostics(result)
    return result
