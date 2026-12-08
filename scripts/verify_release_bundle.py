"""端到端验证离线锁定归档的校验、防篡改、安装、原生排版、原地升级与卸载闭环。"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path


class BundleVerifyError(RuntimeError):
    """归档端到端验收过程中发现的校验失败。"""


def _run(
    command: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    label: str,
) -> subprocess.CompletedProcess[str]:
    """执行验收子命令，失败时抛出带中文上下文的异常。"""
    result = subprocess.run(
        command,
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise BundleVerifyError(f"{label}失败（退出码 {result.returncode}）：{detail}")
    return result


def _extract_bundle(bundle_path: Path, target_dir: Path) -> Path:
    """安全解压归档到 target_dir 并返回唯一顶层目录路径。"""
    with tarfile.open(bundle_path, "r:gz") as archive:
        archive.extractall(target_dir, filter="data")
    dirs = [item for item in target_dir.iterdir() if item.is_dir()]
    if len(dirs) != 1:
        raise BundleVerifyError(f"期望归档含 1 个顶层目录，实际找到 {len(dirs)} 个。")
    return dirs[0]


def verify_bundle(
    *,
    bundle_path: Path,
    expected_version: str,
    python_bin: Path | None = None,
) -> None:
    """在隔离 HOME 中完成归档完整验收（含篡改负向测试、安装、排版、升级与卸载）。"""
    sha_path = bundle_path.with_name(f"{bundle_path.name}.sha256")
    if not bundle_path.is_file() or not sha_path.is_file():
        raise BundleVerifyError(f"缺少归档或校验文件：{bundle_path}")

    # 1. 验证 .sha256 校验文件
    _run(
        ["shasum", "-a", "256", "-c", sha_path.name],
        cwd=bundle_path.parent,
        label="归档 SHA-256 校验",
    )

    with tempfile.TemporaryDirectory(prefix="weread-bundle-verify-") as temp_root_str:
        temp_root = Path(temp_root_str)
        fake_home = temp_root / "home"
        fake_home.mkdir()
        extract_dir = temp_root / "extracted"
        extract_dir.mkdir()
        bundle_dir = _extract_bundle(bundle_path, extract_dir)

        base_env = os.environ.copy()
        base_env["HOME"] = str(fake_home)
        base_env["PATH"] = f"{fake_home / '.local' / 'bin'}:{base_env.get('PATH', '')}"
        if python_bin is not None:
            base_env["WEREAD_PYTHON"] = str(python_bin)

        # 2. 负面测试：篡改任一 wheel 字节后，install.sh 必须因哈希校验失败而退出
        tampered_dir = temp_root / "tampered"
        shutil.copytree(bundle_dir, tampered_dir)
        wheels = sorted((tampered_dir / "wheels").glob("*.whl"))
        if not wheels:
            raise BundleVerifyError("归档内未找到任何 wheel 文件。")
        with wheels[0].open("ab") as handle:
            handle.write(b"\x00tampered")
        tampered_result = subprocess.run(
            ["bash", str(tampered_dir / "install.sh")],
            env=base_env,
            capture_output=True,
            text=True,
            check=False,
        )
        if tampered_result.returncode == 0:
            raise BundleVerifyError("篡改 wheel 后 install.sh 意外成功，哈希校验未生效。")

        # 3. 干净离线安装
        _run(["bash", str(bundle_dir / "install.sh")], env=base_env, label="首次离线安装")

        weread_bin = fake_home / ".local" / "bin" / "weread"
        venv_python = fake_home / ".local" / "share" / "weread-cli" / "venv" / "bin" / "python"
        uninstall_copy = fake_home / ".local" / "share" / "weread-cli" / "uninstall.sh"
        if not weread_bin.is_file() or not venv_python.is_file() or not uninstall_copy.is_file():
            raise BundleVerifyError("安装完成后缺少预期入口、虚拟环境或卸载脚本副本。")

        version_out = _run(
            [str(weread_bin), "--version"], env=base_env, label="校验安装版本"
        ).stdout.strip()
        if version_out != f"weread-cli {expected_version}":
            raise BundleVerifyError(
                f"已安装版本输出不匹配：期望 weread-cli {expected_version}，实际 {version_out}"
            )

        _run([str(weread_bin), "--help"], env=base_env, label="校验帮助命令")

        # 3.1 校验安装后的隔离虚拟环境依赖完整性（pip check）
        venv_pip_probe = subprocess.run(
            [str(venv_python), "-m", "pip", "--version"],
            env=base_env,
            capture_output=True,
            text=True,
            check=False,
        )
        if venv_pip_probe.returncode == 0:
            _run(
                [str(venv_python), "-m", "pip", "check"],
                env=base_env,
                label="校验已安装虚拟环境依赖完整性",
            )
        elif python_bin is not None:
            _run(
                [str(python_bin), "-m", "pip", f"--python={venv_python}", "check"],
                env=base_env,
                label="校验已安装虚拟环境依赖完整性",
            )
        else:
            raise BundleVerifyError("已安装虚拟环境缺少 pip，无法执行依赖完整性检查。")

        # 4. 校验中文排版与 PDF 栅格化
        native_env = base_env.copy()
        native_env["DYLD_FALLBACK_LIBRARY_PATH"] = ":".join(
            path
            for path in (
                "/opt/homebrew/opt/pango/lib",
                "/opt/homebrew/lib",
                "/usr/local/lib",
                native_env.get("DYLD_FALLBACK_LIBRARY_PATH", ""),
            )
            if path and Path(path).is_dir()
        )
        native_out = _run(
            [str(venv_python), "-m", "weread_cli.rendering.native_check"],
            env=native_env,
            label="校验中文排版与 PDF 栅格化",
        ).stdout
        if '"ok": true' not in native_out:
            raise BundleVerifyError(f"中文排版原生检查未返回成功：{native_out}")

        # 5. 写入 SQLite 测试记录并执行原地升级，核实数据无损保留
        progress_db = fake_home / ".local" / "share" / "weread-cli" / "progress.sqlite3"
        _run(
            [
                str(venv_python),
                "-c",
                (
                    "from weread_cli.core.models import Book, Chapter, ChapterDocument; "
                    "from weread_cli.core.paths import progress_db_path; "
                    "from weread_cli.core.positions import ContentAnchor; "
                    "from weread_cli.storage.progress import ProgressStore; "
                    "store = ProgressStore(progress_db_path()); "
                    "doc = ChapterDocument(Book('u1', 'b1', '书名'), Chapter('c1', '第一章'), '<p>正文</p>', 'html'); "
                    "store.save(doc, ContentAnchor('r1', 3, 'rev1'), updated_at=100.0)"
                ),
            ],
            env=base_env,
            label="写入升级前测试进度记录",
        )
        if not progress_db.is_file():
            raise BundleVerifyError("测试进度数据库未写入预期路径。")

        _run(["bash", str(bundle_dir / "install.sh")], env=base_env, label="原地重复安装升级")
        _run(
            [
                str(venv_python),
                "-c",
                (
                    "from weread_cli.core.paths import progress_db_path; "
                    "from weread_cli.storage.progress import ProgressStore; "
                    "store = ProgressStore(progress_db_path()); "
                    "record = store.load('u1', 'b1'); "
                    "assert record is not None and record.anchor.run_id == 'r1' "
                    "and record.anchor.text_offset == 3, record"
                ),
            ],
            env=base_env,
            label="升级后复核测试进度记录",
        )

        # 6. 验证标准卸载（移除程序但保留进度库）
        _run(["bash", str(uninstall_copy)], env=base_env, label="执行标准卸载")
        if weread_bin.exists() or venv_python.exists() or uninstall_copy.exists():
            raise BundleVerifyError("标准卸载后仍残留入口、虚拟环境或卸载脚本。")
        if not progress_db.is_file():
            raise BundleVerifyError("标准卸载误删了用户阅读进度数据库。")

        # 7. 重新安装并验证 --purge-data --yes 彻底清理
        _run(["bash", str(bundle_dir / "install.sh")], env=base_env, label="彻底清理前重装")
        _run(
            ["bash", str(uninstall_copy), "--purge-data", "--yes"],
            env=base_env,
            label="执行 --purge-data 彻底清理",
        )
        for residual in (
            fake_home / ".local" / "share" / "weread-cli",
            fake_home / ".cache" / "weread-cli",
            fake_home / ".local" / "state" / "weread-cli",
            weread_bin,
        ):
            if residual.exists():
                raise BundleVerifyError(f"--purge-data 后仍存在残留路径：{residual}")


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """解析命令行参数。"""
    parser = argparse.ArgumentParser(description="在隔离 HOME 中端到端验收离线发布归档")
    parser.add_argument("--bundle", type=Path, required=True, help="待验收的 .tar.gz 归档路径")
    parser.add_argument("--expected-version", type=str, required=True, help="期望安装后的版本号")
    parser.add_argument(
        "--python",
        type=Path,
        default=None,
        help="可选覆盖 install.sh 使用的 Python 3.13 路径",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """脚本主入口。"""
    args = _parse_args(argv)
    try:
        verify_bundle(
            bundle_path=args.bundle.resolve(),
            expected_version=args.expected_version,
            python_bin=args.python,
        )
    except BundleVerifyError as error:
        print(f"验收失败：{error}", file=sys.stderr)
        return 1
    print(f"离线归档端到端验收全部通过：{args.bundle.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
