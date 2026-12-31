"""验证轻量只读 TOML 配置文件解析、默认回退、容错告警与 XDG 隔离。"""

from pathlib import Path

import pytest

from weread_cli.core.config import (
    AppConfig,
    LibraryConfig,
    LoggingConfig,
    ReaderConfig,
    RenderingConfig,
    emit_config_diagnostics,
    load_config,
)
from weread_cli.core.paths import config_path


def test_missing_config_returns_default_without_creating_file(tmp_path: Path) -> None:
    """配置文件缺失时静默返回默认配置（含系统默认无衬线正文字体），且绝不自动创建目录或文件。"""
    target = tmp_path / "missing" / "config.toml"

    result = load_config(target)

    assert result.config == AppConfig(library=LibraryConfig(line_numbers="relative"))
    assert (
        result.config.reader.font_family
        == "'PingFang SC', 'Hiragino Sans GB', 'Heiti SC', sans-serif"
    )
    assert result.warnings == ()
    assert result.loaded_from_file is False
    assert not target.exists()
    assert not target.parent.exists()


@pytest.mark.parametrize(
    ("raw_value", "expected"),
    [
        ("relative", "relative"),
        ("absolute", "absolute"),
        ("none", "none"),
        ("  ABSOLUTE  ", "absolute"),
        ("\tNone ", "none"),
    ],
)
def test_valid_line_number_modes_with_whitespace_and_case_normalization(
    tmp_path: Path, raw_value: str, expected: str
) -> None:
    """合法行号模式支持去首尾空白与大小写归一化。"""
    target = tmp_path / "config.toml"
    target.write_text(f'[library]\nline_numbers = "{raw_value}"\n', encoding="utf-8")

    result = load_config(target)

    assert result.config.library.line_numbers == expected
    assert result.warnings == ()


def test_unknown_sections_and_keys_are_silently_ignored(tmp_path: Path) -> None:
    """未知配置段与未知配置键静默忽略，保障向前兼容。"""
    target = tmp_path / "config.toml"
    target.write_text(
        '[library]\nline_numbers = "absolute"\nfuture_flag = true\n\n[reader]\ntheme = "paper"\n',
        encoding="utf-8",
    )

    result = load_config(target)

    assert result.config.library.line_numbers == "absolute"
    assert result.warnings == ()


def test_invalid_toml_syntax_warns_and_falls_back_to_default(tmp_path: Path) -> None:
    """TOML 语法错误时返回中文告警并安全回退默认相对行号。"""
    target = tmp_path / "config.toml"
    target.write_text("[library\nline_numbers = 'absolute'\n", encoding="utf-8")

    result = load_config(target)

    assert result.config.library.line_numbers == "relative"
    assert len(result.warnings) == 1
    assert "配置" in result.warnings[0]


def test_invalid_section_type_warns_and_falls_back_to_default(tmp_path: Path) -> None:
    """[library] 节类型非法时返回中文告警并安全回退默认相对行号。"""
    target = tmp_path / "config.toml"
    target.write_text('library = "relative"\n', encoding="utf-8")

    result = load_config(target)

    assert result.config.library.line_numbers == "relative"
    assert len(result.warnings) == 1
    assert "library" in result.warnings[0]


@pytest.mark.parametrize(
    "toml_content", ['[library]\nline_numbers = "hybrid"\n', "[library]\nline_numbers = 123\n"]
)
def test_invalid_line_numbers_value_warns_and_falls_back_to_default(
    tmp_path: Path, toml_content: str
) -> None:
    """line_numbers 枚举值或类型非法时返回中文告警并安全回退默认相对行号。"""
    target = tmp_path / "config.toml"
    target.write_text(toml_content, encoding="utf-8")

    result = load_config(target)

    assert result.config.library.line_numbers == "relative"
    assert len(result.warnings) == 1
    assert "line_numbers" in result.warnings[0]


def test_load_config_uses_xdg_config_home_by_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """未显式传入路径时自动读取 XDG_CONFIG_HOME 下的 weread-cli/config.toml。"""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))
    target = config_path()
    target.parent.mkdir(parents=True)
    target.write_text('[library]\nline_numbers = "none"\n', encoding="utf-8")

    result = load_config()

    assert result.config.library.line_numbers == "none"
    assert result.warnings == ()


def test_reader_logging_and_rendering_config_parse_valid_values(tmp_path: Path) -> None:
    """合法的 [reader]、[logging] 与 [rendering] 配置应准确解析且无告警。"""
    target = tmp_path / "config.toml"
    target.write_text(
        "\n".join(
            [
                "[reader]",
                "font_scale = 1.2",
                "line_height = 1.8",
                "letter_spacing_scale = 0.0",
                "line_width = 40",
                'page_layout = " Center "',
                "margin_y = 30",
                "margin_x = 48",
                "font_family = \"'PingFang SC', sans-serif\"",
                "",
                "[logging]",
                'level = "INFO"',
                "",
                "[rendering]",
                'protocol = " Sixel "',
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    result = load_config(target)

    assert result.warnings == ()
    assert result.config == AppConfig(
        library=LibraryConfig(line_numbers="relative"),
        reader=ReaderConfig(
            font_scale=1.2,
            line_height=1.8,
            letter_spacing_scale=0.0,
            line_width=40,
            page_layout="center",
            margin_y=30,
            margin_x=48,
            font_family="'PingFang SC', sans-serif",
        ),
        logging=LoggingConfig(level="info"),
        rendering=RenderingConfig(protocol="sixel"),
    )


@pytest.mark.parametrize(
    ("toml_content", "expected_line_width", "expected_page_layout"),
    [
        ("[reader]\nline_width = 0\n", 0, "auto"),
        ("[reader]\nline_width = 20\n", 20, "auto"),
        ("[reader]\nline_width = 120\n", 120, "auto"),
        ('[reader]\npage_layout = "AUTO"\n', 36, "auto"),
        ('[reader]\npage_layout = "center"\n', 36, "center"),
        ('[reader]\npage_layout = "  FULL  "\n', 36, "full"),
    ],
)
def test_reader_line_width_and_page_layout_valid_boundaries(
    tmp_path: Path,
    toml_content: str,
    expected_line_width: int,
    expected_page_layout: str,
) -> None:
    """合法的 line_width 边界值（0、20、120）与 page_layout 枚举应无告警生效。"""
    target = tmp_path / "config.toml"
    target.write_text(toml_content, encoding="utf-8")

    result = load_config(target)

    assert result.warnings == ()
    assert result.config.reader.line_width == expected_line_width
    assert result.config.reader.page_layout == expected_page_layout


def test_reader_numeric_int_values_are_accepted_as_floats(tmp_path: Path) -> None:
    """字号、行距与字间距倍率支持在 TOML 中写整数并转换为浮点数。"""
    target = tmp_path / "config.toml"
    target.write_text(
        "[reader]\nfont_scale = 2\nline_height = 2\nletter_spacing_scale = 1\n",
        encoding="utf-8",
    )

    result = load_config(target)

    assert result.warnings == ()
    assert result.config.reader.font_scale == 2.0
    assert result.config.reader.line_height == 2.0
    assert result.config.reader.letter_spacing_scale == 1.0


@pytest.mark.parametrize(
    ("toml_content", "expected_key"),
    [
        ('reader = "bad"\n', "reader"),
        ("[reader]\nfont_scale = true\n", "font_scale"),
        ("[reader]\nfont_scale = 0.0\n", "font_scale"),
        ("[reader]\nfont_scale = 5.5\n", "font_scale"),
        ("[reader]\nfont_scale = nan\n", "font_scale"),
        ("[reader]\nline_height = 0.5\n", "line_height"),
        ("[reader]\nline_height = 6.0\n", "line_height"),
        ("[reader]\nletter_spacing_scale = -0.2\n", "letter_spacing_scale"),
        ("[reader]\nletter_spacing_scale = inf\n", "letter_spacing_scale"),
        ("[reader]\nmargin_y = -1\n", "margin_y"),
        ("[reader]\nmargin_y = 24.5\n", "margin_y"),
        ("[reader]\nmargin_y = true\n", "margin_y"),
        ("[reader]\nmargin_x = 201\n", "margin_x"),
        ("[reader]\nline_width = -1\n", "line_width"),
        ("[reader]\nline_width = 1\n", "line_width"),
        ("[reader]\nline_width = 19\n", "line_width"),
        ("[reader]\nline_width = 121\n", "line_width"),
        ("[reader]\nline_width = 36.5\n", "line_width"),
        ("[reader]\nline_width = true\n", "line_width"),
        ('[reader]\nline_width = "36"\n', "line_width"),
        ('[reader]\npage_layout = "spread"\n', "page_layout"),
        ("[reader]\npage_layout = 2\n", "page_layout"),
        ('[reader]\nfont_family = "   "\n', "font_family"),
        ('[reader]\nfont_family = "Songti SC; color: red"\n', "font_family"),
        ('[reader]\nfont_family = "Songti SC } body {"\n', "font_family"),
        ("[reader]\nfont_family = 123\n", "font_family"),
        ('logging = "debug"\n', "logging"),
        ('[logging]\nlevel = "verbose"\n', "logging.level"),
        ("[logging]\nlevel = 10\n", "logging.level"),
        ('rendering = "kitty"\n', "rendering"),
        ('[rendering]\nprotocol = "iterm2"\n', "rendering.protocol"),
        ("[rendering]\nprotocol = false\n", "rendering.protocol"),
    ],
)
def test_invalid_reader_logging_and_rendering_values_warn_and_fallback(
    tmp_path: Path, toml_content: str, expected_key: str
) -> None:
    """任意新配置段或字段非法时仅该项回退默认并返回包含键名的中文告警。"""
    target = tmp_path / "config.toml"
    target.write_text(toml_content, encoding="utf-8")

    result = load_config(target)

    assert result.config == AppConfig()
    assert len(result.warnings) == 1
    assert expected_key in result.warnings[0]


def test_single_invalid_field_preserves_other_valid_fields(tmp_path: Path) -> None:
    """同一配置段中单个字段非法时，同段其他合法字段仍正常生效。"""
    target = tmp_path / "config.toml"
    target.write_text(
        "[reader]\nfont_scale = 1.3\nline_height = -1\nmargin_x = 40\n",
        encoding="utf-8",
    )

    result = load_config(target)

    assert result.config.reader.font_scale == 1.3
    assert result.config.reader.line_height == 1.6
    assert result.config.reader.margin_x == 40
    assert len(result.warnings) == 1
    assert "line_height" in result.warnings[0]


def test_load_config_can_defer_diagnostic_logging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CLI 前置加载传入 emit_logs=False 时延迟记录日志，随后可手动补发脱敏日志。"""
    target = tmp_path / "config.toml"
    target.write_text('[rendering]\nprotocol = "bad"\n', encoding="utf-8")
    events: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(
        "weread_cli.core.config.warning",
        lambda event, **fields: events.append((event, fields)),
    )

    result = load_config(target, emit_logs=False)

    assert events == []
    assert len(result.warnings) == 1

    emit_config_diagnostics(result)

    assert events == [("config.invalid_value", {"key": "rendering.protocol"})]
    assert result.loaded_from_file is True


def test_readme_config_example_matches_code_defaults() -> None:
    """README.md 的 TOML 配置示例（含注释展示的默认字体）必须与代码内置默认值完全一致。"""
    import re
    import tomllib

    readme_path = Path(__file__).resolve().parents[2] / "README.md"
    readme_text = readme_path.read_text(encoding="utf-8")
    match = re.search(r"```toml\n(.*?)\n```", readme_text, flags=re.DOTALL)
    assert match is not None, "README.md 缺少 ```toml 配置示例代码块"

    # 取消默认字体示例行首注释，确保 font_family 也纳入默认值一致性校验。
    snippet = re.sub(r"^#\s*(font_family\s*=)", r"\1", match.group(1), flags=re.MULTILINE)
    parsed = tomllib.loads(snippet)
    defaults = AppConfig()

    assert parsed["library"] == {"line_numbers": defaults.library.line_numbers}
    assert parsed["reader"] == {
        "font_scale": defaults.reader.font_scale,
        "line_height": defaults.reader.line_height,
        "letter_spacing_scale": defaults.reader.letter_spacing_scale,
        "line_width": defaults.reader.line_width,
        "page_layout": defaults.reader.page_layout,
        "margin_y": defaults.reader.margin_y,
        "margin_x": defaults.reader.margin_x,
        "font_family": defaults.reader.font_family,
    }
    assert parsed["logging"] == {"level": defaults.logging.level}
    assert parsed["rendering"] == {"protocol": defaults.rendering.protocol}
