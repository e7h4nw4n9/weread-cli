"""本地提交前分支守卫：拦截直接向 main 分支提交，兼容合并提交与 git worktree。"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

# 沙盒内优先使用 CommandLineTools 的 git，避免 /usr/bin/git 触发 xcode-select 错误。
_CLT_GIT_PATH = Path("/Library/Developer/CommandLineTools/usr/bin/git")
_PROTECTED_BRANCH = "main"
_ALLOW_ENV_VAR = "WEREAD_ALLOW_MAIN_COMMIT"


def resolve_git_executable() -> str | None:
    """解析可用的 git 可执行文件路径；优先返回 CommandLineTools git，否则回退 PATH。"""
    if _CLT_GIT_PATH.is_file() and os.access(_CLT_GIT_PATH, os.X_OK):
        return str(_CLT_GIT_PATH)
    return shutil.which("git")


def _run_git(git_bin: str, args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    """在指定工作目录下执行只读 git 子命令并返回结果对象。

    参数：
    - git_bin：git 可执行文件路径。
    - args：传递给 git 的命令行参数列表。
    - cwd：git 命令的工作目录。
    """
    return subprocess.run(
        [git_bin, *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )


def _is_merge_in_progress(git_bin: str, cwd: Path) -> bool:
    """通过 git rev-parse --git-path MERGE_HEAD 判断当前工作区是否处于合并态。

    使用 --git-path 可兼容 git worktree，准确解析独立 worktree gitdir 下的 MERGE_HEAD。
    """
    result = _run_git(git_bin, ["rev-parse", "--git-path", "MERGE_HEAD"], cwd)
    if result.returncode != 0:
        return False
    raw_path = result.stdout.strip()
    if not raw_path:
        return False
    merge_head_path = Path(raw_path)
    if not merge_head_path.is_absolute():
        merge_head_path = cwd / merge_head_path
    return merge_head_path.is_file()


def main() -> int:
    """执行本地分支守卫检查；放行返回 0，拦截或环境异常返回 1。"""
    if os.environ.get(_ALLOW_ENV_VAR) == "1":
        print(f"提示：检测到 {_ALLOW_ENV_VAR}=1，本次跳过 main 分支直提交拦截。", file=sys.stderr)
        return 0

    cwd = Path.cwd()
    git_bin = resolve_git_executable()
    if git_bin is None:
        print("错误：未找到可用的 git 可执行文件，无法执行分支守卫检查。", file=sys.stderr)
        return 1

    branch_result = _run_git(git_bin, ["symbolic-ref", "--quiet", "--short", "HEAD"], cwd)
    if branch_result.returncode == 0:
        branch_name = branch_result.stdout.strip()
        if branch_name != _PROTECTED_BRANCH:
            return 0
    elif branch_result.returncode == 1:
        # 退出码 1 表示处于 detached HEAD（未指向任何分支），无需拦截。
        return 0
    else:
        detail = branch_result.stderr.strip() or f"exit={branch_result.returncode}"
        print(f"错误：读取当前 Git 分支失败（{detail}）。", file=sys.stderr)
        return 1

    if _is_merge_in_progress(git_bin, cwd):
        return 0

    print(
        f"错误：禁止直接向 {_PROTECTED_BRANCH} 分支提交代码。\n"
        "请先切换到开发分支再提交：\n"
        "  git switch dev\n"
        "如确需在极端场景（如紧急 revert / cherry-pick）提交至 main，"
        f"请显式设置环境变量 {_ALLOW_ENV_VAR}=1 后重试。",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
