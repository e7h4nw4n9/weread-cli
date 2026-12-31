"""验证 pre-commit 共享 `.venv` 工具解析脚本在主仓与 git worktree 中的行为。"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
WRAPPER_SCRIPT = REPO_ROOT / "scripts" / "run_repo_venv_tool.py"
CLT_GIT = "/Library/Developer/CommandLineTools/usr/bin/git"


def _git_bin() -> str:
    """返回测试环境中可用的 git 可执行文件路径。"""
    if Path(CLT_GIT).is_file() and os.access(CLT_GIT, os.X_OK):
        return CLT_GIT
    resolved = shutil.which("git")
    assert resolved is not None, "测试环境缺少可用 git 可执行文件"
    return resolved


def _clean_git_env() -> dict[str, str]:
    """剥离父进程 GIT_* 环境变量，避免干扰临时仓库初始化与 worktree 解析。"""
    return {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}


def _run_git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """在 cwd 执行 git 命令并断言成功返回。"""
    return subprocess.run(
        [_git_bin(), *args],
        cwd=cwd,
        env=_clean_git_env(),
        capture_output=True,
        text=True,
        check=True,
    )


def _create_fake_venv_tool(repo_dir: Path, name: str) -> Path:
    """在 repo_dir/.venv/bin/ 下创建一个回显参数的可执行测试桩脚本。"""
    tool_path = repo_dir / ".venv" / "bin" / name
    tool_path.parent.mkdir(parents=True, exist_ok=True)
    tool_path.write_text("#!/bin/sh\nprintf 'ran:%s\\n' \"$*\"\n", encoding="utf-8")
    tool_path.chmod(tool_path.stat().st_mode | stat.S_IXUSR)
    return tool_path


def _run_wrapper(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """在指定目录 cwd 下执行包装脚本并返回结果。"""
    return subprocess.run(
        [sys.executable, str(WRAPPER_SCRIPT), *args],
        cwd=cwd,
        env=_clean_git_env(),
        capture_output=True,
        text=True,
        check=False,
    )


def test_runs_tool_from_current_repo_venv(tmp_path: Path) -> None:
    """主仓工作目录存在 .venv/bin/<tool> 时应直接执行并透传参数。"""
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    _create_fake_venv_tool(repo_dir, "demo-tool")

    result = _run_wrapper(repo_dir, "demo-tool", "--flag", "value")

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ran:--flag value"


def test_resolves_main_repo_venv_from_git_worktree(tmp_path: Path) -> None:
    """独立 git worktree 自身无 .venv 时，应通过 --git-common-dir 解析并执行主仓 .venv 工具。"""
    main_repo = tmp_path / "main_repo"
    main_repo.mkdir()
    _run_git(main_repo, "init", "-b", "dev")
    _run_git(main_repo, "config", "user.email", "test@example.com")
    _run_git(main_repo, "config", "user.name", "Test User")
    _run_git(main_repo, "commit", "--allow-empty", "-m", "chore: init")
    _create_fake_venv_tool(main_repo, "demo-tool")

    worktree_dir = tmp_path / "wt_feature"
    _run_git(main_repo, "worktree", "add", "-b", "feat/demo", str(worktree_dir))
    assert not (worktree_dir / ".venv").exists()

    result = _run_wrapper(worktree_dir, "demo-tool", "check", "src")

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ran:check src"


def test_missing_venv_tool_exits_nonzero_with_chinese_guidance(tmp_path: Path) -> None:
    """当前目录与主仓均缺少目标工具时返回退出码 1 并提示运行 uv sync --dev。"""
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()

    result = _run_wrapper(empty_dir, "missing-tool")

    assert result.returncode == 1
    assert "uv sync --dev" in result.stderr
    assert "missing-tool" in result.stderr
