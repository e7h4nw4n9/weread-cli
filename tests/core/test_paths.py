"""验证应用统一标识与默认本机数据、日志及缓存路径。"""

from pathlib import Path

import pytest

from weread_cli.core.paths import (
    APP_NAME,
    cache_dir,
    log_dir,
    progress_db_path,
    resources_cache_dir,
)


def test_default_paths_use_weread_cli_under_home(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """所有默认本地目录与数据库路径均基于当前用户主目录与 weread-cli 标识解析。"""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    assert APP_NAME == "weread-cli"
    assert progress_db_path() == tmp_path / ".local/share/weread-cli/progress.sqlite3"
    assert log_dir() == tmp_path / ".local/state/weread-cli"
    assert cache_dir() == tmp_path / ".cache/weread-cli"
    assert resources_cache_dir() == tmp_path / ".cache/weread-cli/resources"
