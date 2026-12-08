"""构建 macOS ARM64 Python 3.13 离线锁定发布归档及 SHA-256 校验文件。"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import zipfile
from email.parser import Parser
from pathlib import Path

PACKAGE_NAME = "weread-cli"
TARGET_PLATFORM = "macos-arm64"
TARGET_PYTHON_TAG = "3.13"


class BundleBuildError(RuntimeError):
    """构建发布归档过程中的校验或打包失败。"""


def normalize_package_name(name: str) -> str:
    """按 PEP 503 将包名规范化为小写连字符形式。"""
    return re.sub(r"[-_.]+", "-", name).lower()


def sha256_file(path: Path) -> str:
    """计算 path 对应文件的 SHA-256 十六进制摘要。"""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def read_project_version(project_root: Path) -> str:
    """从 pyproject.toml 读取项目声明版本号。"""
    pyproject_path = project_root / "pyproject.toml"
    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    project = data.get("project")
    if not isinstance(project, dict):
        raise BundleBuildError("pyproject.toml 缺少有效的 [project] 表。")
    version = project.get("version")
    if not isinstance(version, str):
        raise BundleBuildError("pyproject.toml 缺少有效的 [project].version 字段。")
    return version


def read_locked_project_version(project_root: Path, package_name: str = PACKAGE_NAME) -> str:
    """从 uv.lock 读取目标包 package_name 锁定的版本号。"""
    lock_path = project_root / "uv.lock"
    data = tomllib.loads(lock_path.read_text(encoding="utf-8"))
    packages = data.get("package")
    if not isinstance(packages, list):
        raise BundleBuildError("uv.lock 缺少有效的 package 列表。")
    target = normalize_package_name(package_name)
    for item in packages:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        version = item.get("version")
        if (
            isinstance(name, str)
            and normalize_package_name(name) == target
            and isinstance(version, str)
        ):
            return version
    raise BundleBuildError(f"uv.lock 中未找到包 {package_name} 的锁定版本。")


def ensure_version_alignment(project_root: Path, expected_version: str | None = None) -> str:
    """校验 pyproject.toml、uv.lock 与可选期望版本完全一致，返回统一版本号。"""
    project_version = read_project_version(project_root)
    locked_version = read_locked_project_version(project_root)
    if project_version != locked_version:
        raise BundleBuildError(
            f"pyproject.toml 版本（{project_version}）与 uv.lock 锁定版本（{locked_version}）不一致。"
        )
    if expected_version is not None and project_version != expected_version:
        raise BundleBuildError(
            f"项目版本（{project_version}）与期望版本（{expected_version}）不一致。"
        )
    return project_version


def parse_exported_hashes(requirements_text: str) -> dict[str, set[str]]:
    """解析 uv export 导出的 requirements 文本，返回规范化包名到 SHA-256 集合的映射。"""
    logical_lines: list[str] = []
    buffer = ""
    for raw_line in requirements_text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.endswith("\\"):
            buffer += stripped[:-1] + " "
            continue
        logical_lines.append((buffer + stripped).strip())
        buffer = ""
    if buffer.strip():
        logical_lines.append(buffer.strip())

    result: dict[str, set[str]] = {}
    for entry in logical_lines:
        hashes = set(re.findall(r"--hash=sha256:([0-9a-fA-F]+)", entry))
        head = entry.split("--hash=", maxsplit=1)[0].split(";", maxsplit=1)[0].strip()
        match = re.match(r"^([A-Za-z0-9._-]+)(?:\[[^\]]+\])?\s*==\s*([^\s]+)$", head)
        if not match or not hashes:
            continue
        normalized = normalize_package_name(match.group(1))
        result.setdefault(normalized, set()).update(item.lower() for item in hashes)
    return result


def read_wheel_metadata(wheel_path: Path) -> tuple[str, str]:
    """从 PEP 427 wheel 内部的 METADATA 提取 (Name, Version)。"""
    with zipfile.ZipFile(wheel_path, "r") as archive:
        metadata_names = [
            name for name in archive.namelist() if name.endswith(".dist-info/METADATA")
        ]
        if len(metadata_names) != 1:
            raise BundleBuildError(
                f"wheel 元数据异常（找到 {len(metadata_names)} 份 METADATA）：{wheel_path.name}"
            )
        raw_metadata = archive.read(metadata_names[0]).decode("utf-8")
    parsed = Parser().parsestr(raw_metadata)
    name = parsed.get("Name")
    version = parsed.get("Version")
    if not name or not version:
        raise BundleBuildError(f"wheel METADATA 缺少 Name 或 Version：{wheel_path.name}")
    return name.strip(), version.strip()


def generate_bundle_requirements(
    *,
    wheels_dir: Path,
    app_wheel: Path,
    exported_hashes: dict[str, set[str]],
) -> str:
    """校验 wheels_dir 仅含唯一且哈希匹配的二进制依赖 wheel，生成包含应用 wheel 的离线安装清单。"""
    seen_packages: dict[str, tuple[str, str, str]] = {}
    for item in sorted(wheels_dir.iterdir()):
        if not item.is_file():
            continue
        if item.suffix != ".whl":
            raise BundleBuildError(f"归档依赖目录包含非 wheel 文件（禁止源码包）：{item.name}")
        dist_name, dist_version = read_wheel_metadata(item)
        normalized = normalize_package_name(dist_name)
        if normalized in seen_packages:
            raise BundleBuildError(f"依赖包 {normalized} 存在重复 wheel：{item.name}")
        allowed_hashes = exported_hashes.get(normalized)
        actual_hash = sha256_file(item)
        if not allowed_hashes or actual_hash not in allowed_hashes:
            raise BundleBuildError(
                f"依赖 wheel 哈希未命中 uv.lock 导出清单：{item.name}（sha256={actual_hash}）"
            )
        seen_packages[normalized] = (dist_name, dist_version, actual_hash)

    if not seen_packages:
        raise BundleBuildError("未收集到任何运行时依赖 wheel。")

    app_name, app_version = read_wheel_metadata(app_wheel)
    app_normalized = normalize_package_name(app_name)
    if app_normalized in seen_packages:
        raise BundleBuildError(f"依赖目录不应包含应用自身 wheel：{app_wheel.name}")
    app_hash = sha256_file(app_wheel)
    seen_packages[app_normalized] = (app_name, app_version, app_hash)

    lines = [
        f"{dist_name}=={dist_version} --hash=sha256:{digest}"
        for _, (dist_name, dist_version, digest) in sorted(seen_packages.items())
    ]
    return "\n".join(lines) + "\n"


def _add_file_to_tar(
    archive: tarfile.TarFile,
    source: Path,
    arcname: str,
    *,
    mode: int,
) -> None:
    """将磁盘文件 source 以统一权限 mode 写入归档 archive。"""
    info = archive.gettarinfo(str(source), arcname=arcname)
    info.mode = mode
    info.uid = 0
    info.gid = 0
    info.uname = ""
    info.gname = ""
    with source.open("rb") as handle:
        archive.addfile(info, handle)


def _add_bytes_to_tar(
    archive: tarfile.TarFile,
    payload: bytes,
    arcname: str,
    *,
    mode: int,
) -> None:
    """将内存字节 payload 以统一权限 mode 写入归档 archive。"""
    info = tarfile.TarInfo(name=arcname)
    info.size = len(payload)
    info.mode = mode
    info.uid = 0
    info.gid = 0
    info.uname = ""
    info.gname = ""
    archive.addfile(info, io.BytesIO(payload))


def write_sha256_file(archive_path: Path) -> Path:
    """生成与 shasum -a 256 -c 兼容的 .sha256 校验文件。"""
    digest = sha256_file(archive_path)
    sha_path = archive_path.with_name(f"{archive_path.name}.sha256")
    sha_path.write_text(f"{digest}  {archive_path.name}\n", encoding="utf-8")
    return sha_path


def assemble_bundle_archive(
    *,
    version: str,
    commit_sha: str,
    wheels_dir: Path,
    app_wheel: Path,
    requirements_text: str,
    license_file: Path,
    install_script: Path,
    uninstall_script: Path,
    output_dir: Path,
) -> tuple[Path, Path]:
    """将全部离线安装产物打包为 .tar.gz 及 .sha256 文件并返回路径元组。"""
    output_dir.mkdir(parents=True, exist_ok=True)
    bundle_name = f"{PACKAGE_NAME}-{version}-{TARGET_PLATFORM}"
    archive_path = output_dir / f"{bundle_name}.tar.gz"
    wheel_files = sorted(path for path in wheels_dir.iterdir() if path.is_file())
    bundle_info = {
        "name": PACKAGE_NAME,
        "version": version,
        "platform": TARGET_PLATFORM,
        "python_version": TARGET_PYTHON_TAG,
        "commit_sha": commit_sha,
        "wheel_count": len(wheel_files) + 1,
    }

    with tarfile.open(archive_path, "w:gz") as archive:
        _add_file_to_tar(archive, license_file, f"{bundle_name}/LICENSE", mode=0o644)
        _add_bytes_to_tar(
            archive,
            requirements_text.encode("utf-8"),
            f"{bundle_name}/requirements.lock.txt",
            mode=0o644,
        )
        _add_bytes_to_tar(
            archive,
            (json.dumps(bundle_info, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
            f"{bundle_name}/BUNDLE_INFO.json",
            mode=0o644,
        )
        _add_file_to_tar(archive, install_script, f"{bundle_name}/install.sh", mode=0o755)
        _add_file_to_tar(archive, uninstall_script, f"{bundle_name}/uninstall.sh", mode=0o755)
        for wheel in wheel_files:
            _add_file_to_tar(archive, wheel, f"{bundle_name}/wheels/{wheel.name}", mode=0o644)
        _add_file_to_tar(archive, app_wheel, f"{bundle_name}/wheels/{app_wheel.name}", mode=0o644)

    sha_path = write_sha256_file(archive_path)
    return archive_path, sha_path


def _run_checked(command: list[str], *, cwd: Path, label: str) -> str:
    """执行外部命令，失败时输出清晰中文错误。"""
    result = subprocess.run(command, cwd=cwd, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise BundleBuildError(f"{label}失败（退出码 {result.returncode}）：{detail}")
    return result.stdout


def ensure_target_python(python_bin: Path) -> None:
    """校验 python_bin 确为目标 Python 3.13 解释器，防止收集错误 ABI 的依赖 wheel。"""
    output = _run_checked(
        [
            str(python_bin),
            "-c",
            "import sys; print(f'{sys.version_info[0]}.{sys.version_info[1]}')",
        ],
        cwd=python_bin.parent,
        label="检查目标 Python 版本",
    ).strip()
    if output != TARGET_PYTHON_TAG:
        raise BundleBuildError(
            f"目标构建解释器必须为 Python {TARGET_PYTHON_TAG}，实际为 {output}：{python_bin}"
        )


def _resolve_pip_command(python_bin: Path, scratch_dir: Path) -> list[str]:
    """返回可用的 Python 3.13 pip 命令；宿主机缺少 pip 时利用标准库 ensurepip 建立临时环境。"""
    probe = subprocess.run(
        [str(python_bin), "-m", "pip", "--version"],
        capture_output=True,
        text=True,
        check=False,
    )
    if probe.returncode == 0:
        return [str(python_bin), "-m", "pip"]

    helper_venv = scratch_dir / "pip-helper-venv"
    _run_checked(
        [str(python_bin), "-m", "venv", str(helper_venv)],
        cwd=scratch_dir,
        label="创建临时 pip 环境",
    )
    return [str(helper_venv / "bin" / "python"), "-m", "pip"]


def _resolve_commit_sha(project_root: Path, explicit_sha: str | None) -> str:
    """获取当前构建对应的 Git 提交 SHA。"""
    if explicit_sha:
        return explicit_sha
    result = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=project_root,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode == 0 and result.stdout.strip():
        return result.stdout.strip()
    return "unknown"


def build_bundle(
    *,
    project_root: Path,
    output_dir: Path,
    python_bin: Path,
    expected_version: str | None = None,
    commit_sha: str | None = None,
    wheels_source_dir: Path | None = None,
) -> tuple[Path, Path]:
    """执行完整版本校验、构建、依赖收集与离线归档打包。

    参数说明：
    - expected_version：可选期望版本号，用于发布前与 pyproject.toml/uv.lock 强比对；
    - commit_sha：可选写入 BUNDLE_INFO.json 的提交 SHA，缺省时读取 git HEAD；
    - wheels_source_dir：可选预下载依赖 wheel 目录，非空时跳过联网下载以便离线测试。
    """
    version = ensure_version_alignment(project_root, expected_version=expected_version)
    _run_checked(["uv", "lock", "--check"], cwd=project_root, label="uv.lock 一致性检查")
    if wheels_source_dir is None:
        ensure_target_python(python_bin)

    license_file = project_root / "LICENSE"
    install_script = project_root / "scripts" / "bundle" / "install.sh"
    uninstall_script = project_root / "scripts" / "bundle" / "uninstall.sh"
    for required in (license_file, install_script, uninstall_script):
        if not required.is_file():
            raise BundleBuildError(f"缺少打包必需文件：{required}")

    with tempfile.TemporaryDirectory(prefix="weread-bundle-build-") as temp_root_str:
        temp_root = Path(temp_root_str)
        app_dist_dir = temp_root / "app-dist"
        app_dist_dir.mkdir()
        _run_checked(
            ["uv", "build", "--wheel", "--out-dir", str(app_dist_dir)],
            cwd=project_root,
            label="构建应用 wheel",
        )
        app_wheels = sorted(app_dist_dir.glob("*.whl"))
        if len(app_wheels) != 1:
            raise BundleBuildError(f"期望构建出 1 个应用 wheel，实际为 {len(app_wheels)} 个。")
        app_wheel = app_wheels[0]
        _, wheel_version = read_wheel_metadata(app_wheel)
        if wheel_version != version:
            raise BundleBuildError(
                f"应用 wheel 版本（{wheel_version}）与项目版本（{version}）不一致。"
            )

        exported_path = temp_root / "exported-requirements.txt"
        _run_checked(
            [
                "uv",
                "export",
                "--format",
                "requirements.txt",
                "--locked",
                "--no-dev",
                "--no-emit-project",
                "--no-header",
                "--no-annotate",
                "--output-file",
                str(exported_path),
            ],
            cwd=project_root,
            label="导出锁定依赖清单",
        )
        exported_text = exported_path.read_text(encoding="utf-8")
        exported_hashes = parse_exported_hashes(exported_text)

        wheels_dir = temp_root / "wheels"
        wheels_dir.mkdir()
        if wheels_source_dir is not None:
            for item in sorted(wheels_source_dir.iterdir()):
                if item.is_file():
                    shutil.copy2(item, wheels_dir / item.name)
        else:
            pip_cmd = _resolve_pip_command(python_bin, temp_root)
            _run_checked(
                [
                    *pip_cmd,
                    "download",
                    "--only-binary=:all:",
                    "--no-deps",
                    "--require-hashes",
                    "-r",
                    str(exported_path),
                    "-d",
                    str(wheels_dir),
                ],
                cwd=project_root,
                label="下载锁定运行时依赖 wheel",
            )

        requirements_text = generate_bundle_requirements(
            wheels_dir=wheels_dir,
            app_wheel=app_wheel,
            exported_hashes=exported_hashes,
        )
        return assemble_bundle_archive(
            version=version,
            commit_sha=_resolve_commit_sha(project_root, commit_sha),
            wheels_dir=wheels_dir,
            app_wheel=app_wheel,
            requirements_text=requirements_text,
            license_file=license_file,
            install_script=install_script,
            uninstall_script=uninstall_script,
            output_dir=output_dir,
        )


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """解析命令行参数。"""
    parser = argparse.ArgumentParser(description="构建 macOS ARM64 离线锁定发布归档")
    parser.add_argument(
        "--project-root",
        type=Path,
        default=Path(__file__).resolve().parents[1],
        help="仓库根目录路径",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path(__file__).resolve().parents[1] / "dist",
        help="归档与校验文件输出目录",
    )
    parser.add_argument(
        "--python",
        type=Path,
        default=Path(sys.executable),
        help="用于下载目标平台 wheel 的 Python 3.13 解释器路径",
    )
    parser.add_argument(
        "--expected-version",
        type=str,
        default=None,
        help="可选期望版本号，用于发布前一致性强校验",
    )
    parser.add_argument(
        "--commit-sha",
        type=str,
        default=None,
        help="写入 BUNDLE_INFO.json 的提交 SHA（默认取 git rev-parse HEAD）",
    )
    parser.add_argument(
        "--wheels-source-dir",
        type=Path,
        default=None,
        help="可选本地预下载 wheel 目录（用于离线测试，跳过联网下载）",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """脚本主入口。"""
    args = _parse_args(argv)
    try:
        archive_path, sha_path = build_bundle(
            project_root=args.project_root.resolve(),
            output_dir=args.output_dir.resolve(),
            python_bin=args.python,
            expected_version=args.expected_version,
            commit_sha=args.commit_sha,
            wheels_source_dir=args.wheels_source_dir.resolve()
            if args.wheels_source_dir is not None
            else None,
        )
    except BundleBuildError as error:
        print(f"构建失败：{error}", file=sys.stderr)
        return 1
    print(f"归档已生成：{archive_path}")
    print(f"校验文件已生成：{sha_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
