"""在主仓或 git worktree 中统一解析并执行共享 `.venv/bin/<tool>` 的 pre-commit 包装脚本。"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

# 沙盒内优先使用 CommandLineTools 的 git，避免 /usr/bin/git 触发 xcode-select 错误。
_CLT_GIT_PATH = Path("/Library/Developer/CommandLineTools/usr/bin/git")


def resolve_git_executable() -> str | None:
    """解析可用的 git 可执行文件路径；优先返回 CommandLineTools git，否则回退 PATH。"""
    if _CLT_GIT_PATH.is_file() and os.access(_CLT_GIT_PATH, os.X_OK):
        return str(_CLT_GIT_PATH)
    return shutil.which("git")


def _resolve_git_common_root(cwd: Path) -> Path | None:
    """通过 git --git-common-dir 解析共享主仓根目录，兼容独立 git worktree。"""
    git_bin = resolve_git_executable()
    if git_bin is None:
        return None
    result = subprocess.run(
        [git_bin, "rev-parse", "--git-common-dir"],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return None
    raw_dir = result.stdout.strip()
    if not raw_dir:
        return None
    common_dir = Path(raw_dir)
    if not common_dir.is_absolute():
        common_dir = (cwd / common_dir).resolve()
    else:
        common_dir = common_dir.resolve()
    return common_dir.parent if common_dir.name == ".git" else None


def resolve_venv_tool(tool: str, cwd: Path | None = None) -> Path | None:
    """按当前工作目录优先、主仓公共目录回退的顺序查找 `.venv/bin/<tool>`。

    参数：
    - tool：虚拟环境 `bin/` 目录下的单个可执行文件名（不允许包含路径分隔符）。
    - cwd：起始解析目录，省略时使用当前进程工作目录。
    """
    if not tool or "/" in tool or "\\" in tool or tool in {".", ".."}:
        return None
    base_dir = Path.cwd() if cwd is None else cwd
    candidates: list[Path] = [base_dir / ".venv" / "bin" / tool]
    common_root = _resolve_git_common_root(base_dir)
    if common_root is not None and common_root != base_dir.resolve():
        candidates.append(common_root / ".venv" / "bin" / tool)
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    return None


def main(argv: list[str] | None = None) -> int:
    """转发执行共享 `.venv/bin/<tool>` 并透传退出码；缺失工具时输出中文提示。"""
    args = sys.argv[1:] if argv is None else argv
    if not args:
        print(
            "错误：用法为 python3 scripts/run_repo_venv_tool.py <tool> [args...]", file=sys.stderr
        )
        return 2
    tool, tool_args = args[0], args[1:]
    tool_path = resolve_venv_tool(tool)
    if tool_path is None:
        print(
            f"错误：未在当前目录或主仓 `.venv/bin/` 找到 `{tool}`，请先在主仓运行 `uv sync --dev`。",
            file=sys.stderr,
        )
        return 1
    completed = subprocess.run([str(tool_path), *tool_args], check=False)
    return completed.returncode


if __name__ == "__main__":
    raise SystemExit(main())
