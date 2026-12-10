"""验证轻量只读 TOML 配置文件解析、默认回退、容错告警与 XDG 隔离。"""

from pathlib import Path

import pytest

from weread_cli.core.config import AppConfig, LibraryConfig, load_config
from weread_cli.core.paths import config_path


def test_missing_config_returns_default_without_creating_file(tmp_path: Path) -> None:
    """配置文件缺失时静默返回默认相对行号，且绝不自动创建目录或文件。"""
    target = tmp_path / "missing" / "config.toml"

    result = load_config(target)

    assert result.config == AppConfig(library=LibraryConfig(line_numbers="relative"))
    assert result.warnings == ()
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
