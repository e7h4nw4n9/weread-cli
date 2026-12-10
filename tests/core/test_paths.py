"""验证应用统一标识与默认本机数据、日志及缓存路径。"""

from pathlib import Path

import pytest

from weread_cli.core.paths import (
    APP_NAME,
    cache_dir,
    config_path,
    log_dir,
    progress_db_path,
    resources_cache_dir,
)


def test_default_paths_use_weread_cli_under_home(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """未设置 XDG 环境变量时，所有默认目录与配置/数据库路径均基于当前用户主目录与 weread-cli 标识解析。"""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for env_name in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME"):
        monkeypatch.delenv(env_name, raising=False)

    assert APP_NAME == "weread-cli"
    assert config_path() == tmp_path / ".config/weread-cli/config.toml"
    assert progress_db_path() == tmp_path / ".local/share/weread-cli/progress.sqlite3"
    assert log_dir() == tmp_path / ".local/state/weread-cli"
    assert cache_dir() == tmp_path / ".cache/weread-cli"
    assert resources_cache_dir() == tmp_path / ".cache/weread-cli/resources"


def test_xdg_env_vars_override_default_paths(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """设置 XDG 环境变量时优先使用对应覆写目录，空值回退默认。"""
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))

    assert config_path() == tmp_path / "config/weread-cli/config.toml"
    assert progress_db_path() == tmp_path / "data/weread-cli/progress.sqlite3"
    assert log_dir() == tmp_path / "state/weread-cli"
    assert cache_dir() == tmp_path / "cache/weread-cli"
    assert resources_cache_dir() == tmp_path / "cache/weread-cli/resources"

    monkeypatch.setenv("XDG_STATE_HOME", "   ")
    monkeypatch.setenv("XDG_CONFIG_HOME", "   ")
    assert log_dir() == tmp_path / "home/.local/state/weread-cli"
    assert config_path() == tmp_path / "home/.config/weread-cli/config.toml"
