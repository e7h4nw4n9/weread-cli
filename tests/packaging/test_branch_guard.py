"""验证本地 main 分支提交守卫脚本的放行与拦截契约。"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
GUARD_SCRIPT = REPO_ROOT / "scripts" / "check_branch_guard.py"
CLT_GIT = "/Library/Developer/CommandLineTools/usr/bin/git"


def _git_bin() -> str:
    """返回测试环境中可用的 git 可执行文件路径。"""
    if Path(CLT_GIT).is_file() and os.access(CLT_GIT, os.X_OK):
        return CLT_GIT
    resolved = shutil.which("git")
    assert resolved is not None, "测试环境缺少可用 git 可执行文件"
    return resolved


def _clean_git_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """构造剥离外层 GIT_* 变量的子进程环境变量，避免受父仓库钩子环境干扰。"""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    if extra:
        env.update(extra)
    return env


def _run_git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """在指定目录执行 git 命令并断言成功返回。"""
    return subprocess.run(
        [_git_bin(), *args],
        cwd=cwd,
        env=_clean_git_env(),
        capture_output=True,
        text=True,
        check=True,
    )


def _init_repo_with_commit(repo_dir: Path, branch: str) -> None:
    """初始化包含一条空提交的临时 git 仓库并切至目标分支。"""
    repo_dir.mkdir(parents=True, exist_ok=True)
    _run_git(repo_dir, "init", "-b", branch)
    _run_git(repo_dir, "config", "user.email", "test@example.com")
    _run_git(repo_dir, "config", "user.name", "Test User")
    _run_git(repo_dir, "commit", "--allow-empty", "-m", "chore: init")


def _run_guard(
    cwd: Path, extra_env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    """在指定目录运行分支守卫脚本并返回执行结果。"""
    return subprocess.run(
        [sys.executable, str(GUARD_SCRIPT)],
        cwd=cwd,
        env=_clean_git_env(extra_env),
        capture_output=True,
        text=True,
        check=False,
    )


def test_allows_commit_on_dev_branch(tmp_path: Path) -> None:
    """在 dev 分支提交时守卫脚本应直接放行（退出码 0）。"""
    repo_dir = tmp_path / "repo"
    _init_repo_with_commit(repo_dir, "dev")

    result = _run_guard(repo_dir)

    assert result.returncode == 0, result.stderr


def test_blocks_direct_commit_on_main_branch(tmp_path: Path) -> None:
    """在 main 分支直接提交时应以退出码 1 拦截并输出中文操作指引。"""
    repo_dir = tmp_path / "repo"
    _init_repo_with_commit(repo_dir, "main")

    result = _run_guard(repo_dir)
    combined_output = result.stdout + result.stderr

    assert result.returncode == 1
    assert "main" in combined_output
    assert "dev" in combined_output
    assert "WEREAD_ALLOW_MAIN_COMMIT=1" in combined_output


def test_blocks_unborn_main_branch(tmp_path: Path) -> None:
    """尚未产生任何提交的 unborn main 分支也应被拦截。"""
    repo_dir = tmp_path / "unborn_repo"
    repo_dir.mkdir()
    _run_git(repo_dir, "init", "-b", "main")

    result = _run_guard(repo_dir)

    assert result.returncode == 1
    assert "main" in (result.stdout + result.stderr)


def test_allows_detached_head(tmp_path: Path) -> None:
    """处于 detached HEAD 状态时应放行（退出码 0）。"""
    repo_dir = tmp_path / "detached_repo"
    _init_repo_with_commit(repo_dir, "main")
    _run_git(repo_dir, "checkout", "--detach", "HEAD")

    result = _run_guard(repo_dir)

    assert result.returncode == 0, result.stderr


def test_allows_merge_commit_on_main_when_merge_head_exists(tmp_path: Path) -> None:
    """在 main 分支处于合并态（存在 MERGE_HEAD）时应正常放行。"""
    repo_dir = tmp_path / "merge_repo"
    _init_repo_with_commit(repo_dir, "main")
    _run_git(repo_dir, "checkout", "-b", "dev")
    (repo_dir / "feature.txt").write_text("feature\n", encoding="utf-8")
    _run_git(repo_dir, "add", "feature.txt")
    _run_git(repo_dir, "commit", "-m", "feat: add feature")
    _run_git(repo_dir, "checkout", "main")
    _run_git(repo_dir, "merge", "--no-ff", "--no-commit", "dev")

    result = _run_guard(repo_dir)

    assert result.returncode == 0, result.stderr


def test_supports_git_worktree_merge_head_resolution(tmp_path: Path) -> None:
    """在 git worktree 的 main 分支下应正确解析 worktree 独立 gitdir 中的 MERGE_HEAD。"""
    main_repo = tmp_path / "main_repo"
    _init_repo_with_commit(main_repo, "dev")
    (main_repo / "work.txt").write_text("dev\n", encoding="utf-8")
    _run_git(main_repo, "add", "work.txt")
    _run_git(main_repo, "commit", "-m", "feat: work")

    worktree_dir = tmp_path / "wt_main"
    # 基于初始提交创建位于 main 分支的独立 worktree
    _run_git(main_repo, "worktree", "add", "-b", "main", str(worktree_dir), "HEAD~1")

    blocked = _run_guard(worktree_dir)
    assert blocked.returncode == 1

    # 在主仓写入误导性的 .git/MERGE_HEAD，不应影响 worktree；随后在 worktree 触发真实合并态
    (main_repo / ".git" / "MERGE_HEAD").write_text("deadbeef\n", encoding="utf-8")
    still_blocked = _run_guard(worktree_dir)
    assert still_blocked.returncode == 1

    _run_git(worktree_dir, "merge", "--no-ff", "--no-commit", "dev")
    allowed = _run_guard(worktree_dir)
    assert allowed.returncode == 0, allowed.stderr


def test_allows_main_commit_with_escape_hatch_env(tmp_path: Path) -> None:
    """设置 WEREAD_ALLOW_MAIN_COMMIT=1 时应在 main 分支放行并输出提示。"""
    repo_dir = tmp_path / "escape_repo"
    _init_repo_with_commit(repo_dir, "main")

    result = _run_guard(repo_dir, {"WEREAD_ALLOW_MAIN_COMMIT": "1"})
    combined_output = result.stdout + result.stderr

    assert result.returncode == 0, result.stderr
    assert "WEREAD_ALLOW_MAIN_COMMIT=1" in combined_output
