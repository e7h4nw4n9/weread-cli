"""验证离线锁定归档打包、哈希校验、安装与卸载脚本的核心契约。"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tarfile
import textwrap
import zipfile
from pathlib import Path
from typing import Any

import pytest
import yaml  # type: ignore[import-untyped]

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = str(REPO_ROOT / "scripts")
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

import build_release_bundle as builder  # noqa: E402


def _make_wheel(
    directory: Path,
    dist_name: str,
    version: str,
    *,
    tag: str = "py3-none-any",
    extra_files: dict[str, str] | None = None,
) -> Path:
    """在 directory 内生成一个符合 PEP 427 的最小合法测试 wheel。"""
    normalized = dist_name.replace("-", "_")
    wheel_path = directory / f"{normalized}-{version}-{tag}.whl"
    dist_info = f"{normalized}-{version}.dist-info"
    with zipfile.ZipFile(wheel_path, "w") as archive:
        archive.writestr(
            f"{dist_info}/METADATA",
            f"Metadata-Version: 2.1\nName: {dist_name}\nVersion: {version}\n",
        )
        archive.writestr(
            f"{dist_info}/WHEEL",
            f"Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: {tag}\n",
        )
        archive.writestr(f"{dist_info}/RECORD", "")
        for rel_path, content in (extra_files or {}).items():
            archive.writestr(rel_path, content)
    return wheel_path


def _sha256(path: Path) -> str:
    """计算 path 的 SHA-256 十六进制摘要。"""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_version_alignment_detects_mismatch_between_pyproject_and_lock(tmp_path: Path) -> None:
    """pyproject.toml 与 uv.lock 版本不一致或与期望版本不符时必须报错。"""
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "weread-cli"\nversion = "0.2.0"\n', encoding="utf-8"
    )
    (tmp_path / "uv.lock").write_text(
        'version = 1\n\n[[package]]\nname = "weread-cli"\nversion = "0.2.0"\n',
        encoding="utf-8",
    )
    assert builder.ensure_version_alignment(tmp_path, expected_version="0.2.0") == "0.2.0"

    with pytest.raises(builder.BundleBuildError, match="期望版本"):
        builder.ensure_version_alignment(tmp_path, expected_version="0.3.0")

    (tmp_path / "uv.lock").write_text(
        'version = 1\n\n[[package]]\nname = "weread-cli"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    with pytest.raises(builder.BundleBuildError, match="不一致"):
        builder.ensure_version_alignment(tmp_path)


def test_ensure_target_python_rejects_non_313_interpreter(tmp_path: Path) -> None:
    """非 Python 3.13 解释器在构建依赖前必须被拒绝。"""
    fake_python = tmp_path / "python3.14"
    fake_python.write_text("#!/usr/bin/env bash\necho 3.14\n", encoding="utf-8")
    fake_python.chmod(0o755)
    with pytest.raises(builder.BundleBuildError, match=r"Python 3\.13"):
        builder.ensure_target_python(fake_python)


def test_parse_exported_hashes_handles_continuations_and_markers() -> None:
    """uv export 导出的续行、多哈希与环境 marker 应按规范化包名正确解析。"""
    text = """
# comment line
Font_Tools==4.68.0 ; sys_platform == 'darwin' \\
    --hash=sha256:aaaa1111 \\
    --hash=sha256:bbbb2222
pypdfium2==5.15.2 \\
    --hash=sha256:cccc3333
"""
    parsed = builder.parse_exported_hashes(text)
    assert parsed["font-tools"] == {"aaaa1111", "bbbb2222"}
    assert parsed["pypdfium2"] == {"cccc3333"}


def test_generate_bundle_requirements_enforces_binary_uniqueness_and_hashes(
    tmp_path: Path,
) -> None:
    """清单生成应拒绝源码包、重复 wheel 与哈希失配，正常时同时锁定依赖与应用 wheel。"""
    wheels_dir = tmp_path / "wheels"
    wheels_dir.mkdir()
    dep_wheel = _make_wheel(wheels_dir, "demo-dep", "1.2.3")
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    app_wheel = _make_wheel(app_dir, "weread-cli", "0.1.0")
    dep_hash = _sha256(dep_wheel)
    app_hash = _sha256(app_wheel)

    requirements = builder.generate_bundle_requirements(
        wheels_dir=wheels_dir,
        app_wheel=app_wheel,
        exported_hashes={"demo-dep": {dep_hash}},
    )
    assert f"demo-dep==1.2.3 --hash=sha256:{dep_hash}" in requirements
    assert f"weread-cli==0.1.0 --hash=sha256:{app_hash}" in requirements

    # 哈希失配必须报错
    with pytest.raises(builder.BundleBuildError, match="哈希"):
        builder.generate_bundle_requirements(
            wheels_dir=wheels_dir,
            app_wheel=app_wheel,
            exported_hashes={"demo-dep": {"0" * 64}},
        )

    # 重复同名 wheel（即使两者哈希都在 lock 中）必须报错
    dup_wheel = _make_wheel(wheels_dir, "demo-dep", "1.2.3", tag="cp313-cp313-macosx_11_0_arm64")
    with pytest.raises(builder.BundleBuildError, match="重复"):
        builder.generate_bundle_requirements(
            wheels_dir=wheels_dir,
            app_wheel=app_wheel,
            exported_hashes={"demo-dep": {dep_hash, _sha256(dup_wheel)}},
        )

    # 非 wheel 文件必须报错
    for file in wheels_dir.iterdir():
        file.unlink()
    _make_wheel(wheels_dir, "demo-dep", "1.2.3")
    (wheels_dir / "demo-dep-1.2.3.tar.gz").write_bytes(b"sdist")
    with pytest.raises(builder.BundleBuildError, match="非 wheel"):
        builder.generate_bundle_requirements(
            wheels_dir=wheels_dir,
            app_wheel=app_wheel,
            exported_hashes={"demo-dep": {dep_hash}},
        )


def test_assemble_bundle_archive_creates_verifiable_tarball_and_sha256(tmp_path: Path) -> None:
    """组装的归档应包含必需文件、可执行脚本及可通过 shasum 校验的 .sha256 文件。"""
    wheels_dir = tmp_path / "wheels"
    wheels_dir.mkdir()
    dep_wheel = _make_wheel(wheels_dir, "demo-dep", "1.0.0")
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    app_wheel = _make_wheel(app_dir, "weread-cli", "0.1.0")
    license_file = tmp_path / "LICENSE"
    license_file.write_text("GPLv3\n", encoding="utf-8")
    install_script = tmp_path / "install.sh"
    install_script.write_text("#!/usr/bin/env bash\necho install\n", encoding="utf-8")
    uninstall_script = tmp_path / "uninstall.sh"
    uninstall_script.write_text("#!/usr/bin/env bash\necho uninstall\n", encoding="utf-8")

    archive_path, sha_path = builder.assemble_bundle_archive(
        version="0.1.0",
        commit_sha="deadbeef",
        wheels_dir=wheels_dir,
        app_wheel=app_wheel,
        requirements_text=(
            f"demo-dep==1.0.0 --hash=sha256:{_sha256(dep_wheel)}\n"
            f"weread-cli==0.1.0 --hash=sha256:{_sha256(app_wheel)}\n"
        ),
        license_file=license_file,
        install_script=install_script,
        uninstall_script=uninstall_script,
        output_dir=tmp_path / "dist",
    )

    assert archive_path.name == "weread-cli-0.1.0-macos-arm64.tar.gz"
    assert sha_path.name == "weread-cli-0.1.0-macos-arm64.tar.gz.sha256"

    sha_line = sha_path.read_text(encoding="utf-8").strip()
    expected_digest, expected_name = sha_line.split(None, 1)
    assert expected_name.lstrip("*") == archive_path.name
    assert expected_digest == _sha256(archive_path)

    prefix = "weread-cli-0.1.0-macos-arm64"
    with tarfile.open(archive_path, "r:gz") as tar:
        members = {member.name: member for member in tar.getmembers()}
        assert f"{prefix}/LICENSE" in members
        assert f"{prefix}/requirements.lock.txt" in members
        assert f"{prefix}/install.sh" in members
        assert f"{prefix}/uninstall.sh" in members
        assert f"{prefix}/BUNDLE_INFO.json" in members
        assert f"{prefix}/wheels/{dep_wheel.name}" in members
        assert f"{prefix}/wheels/{app_wheel.name}" in members
        assert bool(members[f"{prefix}/install.sh"].mode & stat.S_IXUSR)
        assert bool(members[f"{prefix}/uninstall.sh"].mode & stat.S_IXUSR)
        info_file = tar.extractfile(f"{prefix}/BUNDLE_INFO.json")
        assert info_file is not None
        info = json.loads(info_file.read().decode("utf-8"))
        assert info["version"] == "0.1.0"
        assert info["commit_sha"] == "deadbeef"
        assert info["wheel_count"] == 2
        assert os.path.basename(archive_path) in sha_path.read_text(encoding="utf-8")


@pytest.mark.macos_native
def test_install_and_uninstall_scripts_end_to_end_offline(tmp_path: Path) -> None:
    """在隔离 HOME 中实测 install.sh / uninstall.sh 的离线安装、防篡改、保留数据与防误删边界。"""
    if sys.platform != "darwin":
        pytest.skip("离线安装包脚本仅针对 macOS ARM64")

    wheels_dir = tmp_path / "wheels"
    wheels_dir.mkdir()
    dep_wheel = _make_wheel(
        wheels_dir,
        "demo-dep",
        "1.0.0",
        extra_files={"demo_dep/__init__.py": "VALUE = 42\n"},
    )
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    app_wheel = _make_wheel(
        app_dir,
        "weread-cli",
        "0.1.0",
        extra_files={
            "weread_cli/__init__.py": "",
            "weread_cli/__main__.py": (
                "import os, sys\n"
                "if '--version' in sys.argv:\n"
                "    print('weread-cli 0.1.0')\n"
                "else:\n"
                "    print(os.environ.get('WEREAD_CLI_INSTALL_SOURCE', ''))\n"
            ),
        },
    )

    requirements = builder.generate_bundle_requirements(
        wheels_dir=wheels_dir,
        app_wheel=app_wheel,
        exported_hashes={"demo-dep": {_sha256(dep_wheel)}},
    )
    archive_path, _ = builder.assemble_bundle_archive(
        version="0.1.0",
        commit_sha="testsha",
        wheels_dir=wheels_dir,
        app_wheel=app_wheel,
        requirements_text=requirements,
        license_file=REPO_ROOT / "LICENSE",
        install_script=REPO_ROOT / "scripts" / "bundle" / "install.sh",
        uninstall_script=REPO_ROOT / "scripts" / "bundle" / "uninstall.sh",
        output_dir=tmp_path / "dist",
    )

    extract_dir = tmp_path / "extracted"
    extract_dir.mkdir()
    with tarfile.open(archive_path, "r:gz") as tar:
        tar.extractall(extract_dir, filter="data")
    bundle_dir = extract_dir / "weread-cli-0.1.0-macos-arm64"

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    env = {
        **os.environ,
        "HOME": str(fake_home),
        "WEREAD_PYTHON": sys.executable,
    }
    # 移除宿主机可能注入的 PYTHONPATH，避免隔离 venv 中的离线安装入口加载到外部源码目录
    env.pop("PYTHONPATH", None)

    # 1. 篡改 wheel 字节必须导致 install.sh 失败
    tampered_dir = tmp_path / "tampered"
    with tarfile.open(archive_path, "r:gz") as tar:
        tar.extractall(tampered_dir, filter="data")
    tampered_bundle = tampered_dir / "weread-cli-0.1.0-macos-arm64"
    with (tampered_bundle / "wheels" / dep_wheel.name).open("ab") as handle:
        handle.write(b"corrupted")
    bad_install = subprocess.run(
        ["bash", str(tampered_bundle / "install.sh")],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad_install.returncode != 0

    # 2. 正常离线安装并验证入口、来源标识与卸载副本
    good_install = subprocess.run(
        ["bash", str(bundle_dir / "install.sh")],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert good_install.returncode == 0, good_install.stderr + good_install.stdout
    weread_bin = fake_home / ".local" / "bin" / "weread"
    uninstall_copy = fake_home / ".local" / "share" / "weread-cli" / "uninstall.sh"
    assert weread_bin.is_file() and uninstall_copy.is_file()

    source_out = subprocess.run(
        [str(weread_bin)], env=env, capture_output=True, text=True, check=False
    )
    assert source_out.returncode == 0
    assert source_out.stdout.strip() == "bundle"

    # 3. 写入模拟用户进度与缓存，再执行标准卸载，须保留用户数据
    progress_file = fake_home / ".local" / "share" / "weread-cli" / "progress.sqlite3"
    progress_file.write_text("dummy-db", encoding="utf-8")
    cache_dir = fake_home / ".cache" / "weread-cli"
    cache_dir.mkdir(parents=True)
    (cache_dir / "sample").write_text("cached", encoding="utf-8")

    std_uninstall = subprocess.run(
        ["bash", str(uninstall_copy)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert std_uninstall.returncode == 0, std_uninstall.stderr
    assert not weread_bin.exists()
    assert not (fake_home / ".local" / "share" / "weread-cli" / "venv").exists()
    assert progress_file.read_text(encoding="utf-8") == "dummy-db"
    assert (cache_dir / "sample").read_text(encoding="utf-8") == "cached"

    # 4. 非受管 ~/.local/bin/weread（含普通文件或符号链接）不得被 install.sh 覆盖或 uninstall.sh 误删
    weread_bin.write_text("#!/usr/bin/env bash\necho custom\n", encoding="utf-8")
    refuse_overwrite = subprocess.run(
        ["bash", str(bundle_dir / "install.sh")],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert refuse_overwrite.returncode != 0
    assert "拒绝覆盖" in refuse_overwrite.stderr
    assert weread_bin.read_text(encoding="utf-8") == "#!/usr/bin/env bash\necho custom\n"

    preserve_check = subprocess.run(
        ["bash", str(bundle_dir / "uninstall.sh")],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert preserve_check.returncode == 0
    assert weread_bin.read_text(encoding="utf-8") == "#!/usr/bin/env bash\necho custom\n"

    # 5. 非交互执行 --purge-data 未传 --yes 必须拒绝，传入 --yes 后彻底清理数据目录
    refuse_purge = subprocess.run(
        ["bash", str(bundle_dir / "uninstall.sh"), "--purge-data"],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )
    assert refuse_purge.returncode != 0
    assert progress_file.exists()

    confirm_purge = subprocess.run(
        ["bash", str(bundle_dir / "uninstall.sh"), "--purge-data", "--yes"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert confirm_purge.returncode == 0, confirm_purge.stderr
    assert not (fake_home / ".local" / "share" / "weread-cli").exists()
    assert not cache_dir.exists()
    assert weread_bin.exists()


def test_release_workflow_patch_preserves_tag_name() -> None:
    """upload-draft-assets 更新 Draft Release 时必须显式传入并校验 tag_name，防止重置为 untagged。"""
    workflow_text = (REPO_ROOT / ".github" / "workflows" / "release.yml").read_text(
        encoding="utf-8"
    )
    assert "TARGET_TAG: ${{ needs.resolve-target.outputs.tag_name }}" in workflow_text
    assert '"tag_name": target_tag' in workflow_text
    assert 'patched.get("tag_name") != target_tag' in workflow_text


def _extract_check_pr_script(workflow_text: str) -> str:
    """从 release.yml 的 check_pr 步骤提取内嵌 Python 分支解析脚本。"""
    step_match = re.search(
        r"id:\s*check_pr\b(.*?)(?=\n\s*-\s+name:|\Z)",
        workflow_text,
        flags=re.DOTALL,
    )
    assert step_match is not None, "release.yml 缺少 id: check_pr 步骤"
    script_match = re.search(
        r"python3\s+-\s+<<'PY'\n(.*?)\n[ \t]*PY\b",
        step_match.group(1),
        flags=re.DOTALL,
    )
    assert script_match is not None, "check_pr 步骤缺少内嵌 python3 脚本"
    return textwrap.dedent(script_match.group(1))


def _run_check_pr_script(
    tmp_path: Path,
    *,
    rp_pr: str = "",
    rp_prs: str = "",
    gh_stdout: str = "[]",
) -> tuple[subprocess.CompletedProcess[str], dict[str, str], Path]:
    """在隔离环境和伪造 gh CLI 下执行 release.yml 的 check_pr 解析脚本。"""
    workflow_text = (REPO_ROOT / ".github" / "workflows" / "release.yml").read_text(
        encoding="utf-8"
    )
    script = _extract_check_pr_script(workflow_text)

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir(parents=True, exist_ok=True)
    gh_args_log = tmp_path / "gh_args.json"
    gh_payload = tmp_path / "gh_stdout.json"
    gh_payload.write_text(gh_stdout, encoding="utf-8")

    # 构造伪造 gh 可执行脚本，记录调用参数并输出预设 JSON
    fake_gh = fake_bin / "gh"
    fake_gh.write_text(
        f"#!{sys.executable}\n"
        "import json, pathlib, sys\n"
        f"pathlib.Path({str(gh_args_log)!r}).write_text("
        "json.dumps(sys.argv[1:]), encoding='utf-8')\n"
        f"sys.stdout.write(pathlib.Path({str(gh_payload)!r}).read_text(encoding='utf-8'))\n",
        encoding="utf-8",
    )
    fake_gh.chmod(fake_gh.stat().st_mode | stat.S_IXUSR)

    output_file = tmp_path / "github_output.txt"
    output_file.write_text("", encoding="utf-8")

    env = os.environ.copy()
    env.update(
        {
            "PATH": f"{fake_bin}{os.pathsep}{env.get('PATH', '')}",
            "GITHUB_OUTPUT": str(output_file),
            "REPO": "e7h4nw4n9/weread-cli",
            "RP_PR": rp_pr,
            "RP_PRS": rp_prs,
        }
    )

    result = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    outputs: dict[str, str] = {}
    for line in output_file.read_text(encoding="utf-8").splitlines():
        if "=" in line:
            key, value = line.split("=", maxsplit=1)
            outputs[key] = value
    return result, outputs, gh_args_log


def test_release_workflow_check_pr_avoids_hardcoded_branch_and_shell_interpolation() -> None:
    """check_pr 步骤不得硬编码单一分支名，且 release-please 输出必须经 env 安全传参。"""
    workflow_text = (REPO_ROOT / ".github" / "workflows" / "release.yml").read_text(
        encoding="utf-8"
    )
    assert 'PR_BRANCH="release-please--branches--main"' not in workflow_text
    assert "RP_PR: ${{ steps.release.outputs.pr }}" in workflow_text
    assert "RP_PRS: ${{ steps.release.outputs.prs }}" in workflow_text
    assert "uv lock --check" in workflow_text
    check_pr_script = _extract_check_pr_script(workflow_text)
    assert "${{ steps.release.outputs.pr" not in check_pr_script


def test_release_workflow_check_pr_uses_component_branch_from_pr_output(tmp_path: Path) -> None:
    """release-please 返回带组件后缀的 pr 输出时应直接提取分支且无需调用 gh 回退。"""
    rp_pr = json.dumps(
        {
            "headBranchName": "release-please--branches--main--components--weread-cli",
            "baseBranchName": "main",
            "number": 42,
        }
    )
    result, outputs, gh_args_log = _run_check_pr_script(tmp_path, rp_pr=rp_pr)
    assert result.returncode == 0, result.stderr
    assert outputs == {
        "exists": "true",
        "branch": "release-please--branches--main--components--weread-cli",
    }
    assert not gh_args_log.exists()


def test_release_workflow_check_pr_extracts_branch_from_prs_array_and_ignores_non_main(
    tmp_path: Path,
) -> None:
    """仅提供 prs 数组输出时应提取 baseBranchName 为 main 的分支并忽略其他基线分支。"""
    rp_prs = json.dumps(
        [
            {
                "headBranchName": "release-please--branches--dev--components--weread-cli",
                "baseBranchName": "dev",
            },
            {
                "headBranchName": "release-please--branches--main--components--weread-cli",
                "baseBranchName": "main",
            },
        ]
    )
    result, outputs, gh_args_log = _run_check_pr_script(tmp_path, rp_prs=rp_prs)
    assert result.returncode == 0, result.stderr
    assert outputs == {
        "exists": "true",
        "branch": "release-please--branches--main--components--weread-cli",
    }
    assert not gh_args_log.exists()


def test_release_workflow_check_pr_falls_back_to_gh_open_release_pr(tmp_path: Path) -> None:
    """当本次提交未触发 release-please 更新 PR 时应通过 gh 查询开放的待合并 Release PR。"""
    gh_stdout = json.dumps(
        [
            {
                "number": 18,
                "headRefName": "release-please--branches--main--components--weread-cli",
            },
            {
                "number": 19,
                "headRefName": "feat/unrelated-pr",
            },
        ]
    )
    result, outputs, gh_args_log = _run_check_pr_script(tmp_path, gh_stdout=gh_stdout)
    assert result.returncode == 0, result.stderr
    assert outputs == {
        "exists": "true",
        "branch": "release-please--branches--main--components--weread-cli",
    }
    gh_args = json.loads(gh_args_log.read_text(encoding="utf-8"))
    assert "--label" in gh_args
    assert "autorelease: pending" in gh_args


def test_release_workflow_check_pr_reports_false_when_no_matching_pr(tmp_path: Path) -> None:
    """无输出且开放 PR 中不存在匹配前缀分支时应输出 exists=false。"""
    gh_stdout = json.dumps([{"number": 21, "headRefName": "feat/not-a-release-pr"}])
    result, outputs, _ = _run_check_pr_script(tmp_path, gh_stdout=gh_stdout)
    assert result.returncode == 0, result.stderr
    assert outputs == {"exists": "false"}


def test_release_workflow_check_pr_ignores_non_main_pr_output_and_falls_back(
    tmp_path: Path,
) -> None:
    """baseBranchName 非 main 的 pr 输出应被忽略，并按预期回退查询 main 基线的开放 PR。"""
    rp_pr = json.dumps(
        {
            "headBranchName": "release-please--branches--dev--components--weread-cli",
            "baseBranchName": "dev",
        }
    )
    result, outputs, gh_args_log = _run_check_pr_script(tmp_path, rp_pr=rp_pr, gh_stdout="[]")
    assert result.returncode == 0, result.stderr
    assert outputs == {"exists": "false"}
    assert gh_args_log.exists()


def test_release_workflow_check_pr_fails_loudly_on_multiple_candidate_branches(
    tmp_path: Path,
) -> None:
    """命中多个候选 Release PR 分支时必须显式报错退出，防止误推送。"""
    gh_stdout = json.dumps(
        [
            {"number": 10, "headRefName": "release-please--branches--main"},
            {
                "number": 11,
                "headRefName": "release-please--branches--main--components--weread-cli",
            },
        ]
    )
    result, outputs, _ = _run_check_pr_script(tmp_path, gh_stdout=gh_stdout)
    assert result.returncode != 0
    assert "多个" in result.stderr
    assert outputs == {}


def _load_workflow(filename: str) -> dict[str, Any]:
    """解析 .github/workflows 下的 YAML 文件并返回顶层映射。"""
    workflow_path = REPO_ROOT / ".github" / "workflows" / filename
    loaded = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict), f"{filename} 顶层必须是 YAML 映射"
    return loaded


def _workflow_jobs(workflow: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """提取工作流中的 jobs 映射并校验结构类型。"""
    jobs = workflow.get("jobs")
    assert isinstance(jobs, dict), "工作流缺少有效的 jobs 映射"
    result: dict[str, dict[str, Any]] = {}
    for job_id, job_data in jobs.items():
        assert isinstance(job_id, str) and isinstance(job_data, dict)
        result[job_id] = job_data
    return result


def _job_steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    """提取单个作业中的 steps 列表并校验元素为映射。"""
    steps = job.get("steps")
    assert isinstance(steps, list), "作业缺少有效的 steps 列表"
    result: list[dict[str, Any]] = []
    for step in steps:
        assert isinstance(step, dict)
        result.append(step)
    return result


def _effective_step_env(
    workflow: dict[str, Any],
    job: dict[str, Any],
    step: dict[str, Any],
) -> dict[str, str]:
    """合并工作流、作业与步骤三级 env，返回字符串键值字典。"""
    merged: dict[str, str] = {}
    for scope in (workflow, job, step):
        raw_env = scope.get("env")
        if isinstance(raw_env, dict):
            for key, value in raw_env.items():
                merged[str(key)] = str(value)
    return merged


def _parse_semver_tuple(version: str) -> tuple[int, int, int]:
    """将形如 '0.12.18' 的版本号解析为三元组，便于比较最低兼容版本。"""
    match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", version.strip())
    assert match is not None, f"无效的 uv 版本号：{version!r}"
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def test_workflows_pin_consistent_uv_version_and_enable_cache() -> None:
    """ci.yml 与 release.yml 中所有 setup-uv@v5 必须锁定一致版本（>=0.12.18）并开启缓存，且 resolve-target 使用 uv 调度 Python 3.13。"""
    pinned_versions: set[str] = set()
    uv_step_count = 0

    for filename in ("ci.yml", "release.yml"):
        workflow = _load_workflow(filename)
        for job_id, job in _workflow_jobs(workflow).items():
            for step in _job_steps(job):
                uses = step.get("uses")
                if not isinstance(uses, str) or not uses.startswith("astral-sh/setup-uv@"):
                    continue
                uv_step_count += 1
                assert uses == "astral-sh/setup-uv@v5", f"{filename}:{job_id} 应使用 setup-uv@v5"
                with_cfg = step.get("with")
                assert isinstance(with_cfg, dict), f"{filename}:{job_id} setup-uv 缺少 with 配置"
                version = with_cfg.get("version")
                assert isinstance(version, str) and version.strip(), (
                    f"{filename}:{job_id} setup-uv 必须显式锁定 version"
                )
                assert _parse_semver_tuple(version) >= (0, 12, 18), (
                    f"{filename}:{job_id} uv 版本 {version} 不兼容 uv.lock revision 5"
                )
                assert with_cfg.get("enable-cache") is True, (
                    f"{filename}:{job_id} setup-uv 必须开启 enable-cache: true"
                )
                pinned_versions.add(version.strip())

    assert uv_step_count >= 5
    assert len(pinned_versions) == 1, f"跨工作流 uv 锁定版本不一致：{pinned_versions}"

    release_workflow = _load_workflow("release.yml")
    resolve_steps = _job_steps(_workflow_jobs(release_workflow)["resolve-target"])
    assert any(
        isinstance(step.get("uses"), str) and step["uses"] == "astral-sh/setup-uv@v5"
        for step in resolve_steps
    ), "resolve-target 必须安装锁定版本的 uv"
    target_step = next((step for step in resolve_steps if step.get("id") == "target"), None)
    assert target_step is not None, "resolve-target 缺少 id: target 步骤"
    target_run = str(target_step.get("run", ""))
    assert "uv run --no-project --python 3.13" in target_run, (
        "resolve-target 必须通过 uv run --no-project --python 3.13 执行脚本，避免系统 Python 3.12 漂移"
    )


def test_workflows_disable_homebrew_auto_update() -> None:
    """ci.yml 与 release.yml 中所有 brew install 步骤均必须禁用 Homebrew 自动更新。"""
    brew_steps = 0
    for filename in ("ci.yml", "release.yml"):
        workflow = _load_workflow(filename)
        for job_id, job in _workflow_jobs(workflow).items():
            for step in _job_steps(job):
                run_cmd = str(step.get("run", ""))
                if "brew install" not in run_cmd:
                    continue
                brew_steps += 1
                env = _effective_step_env(workflow, job, step)
                assert env.get("HOMEBREW_NO_AUTO_UPDATE") == "1", (
                    f"{filename}:{job_id} 的 brew install 步骤必须设置 HOMEBREW_NO_AUTO_UPDATE='1'"
                )

    assert brew_steps >= 2


def test_ci_workflow_macos_dual_track_and_no_release_commit_skip() -> None:
    """ci.yml 在普通 PR 跑 macOS 原生快检，在 main 推送或 Release PR 跑全量单测，且不做发布提交跳过特判。"""
    workflow_text = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "chore(main): release" not in workflow_text

    workflow = _load_workflow("ci.yml")
    macos_job = _workflow_jobs(workflow)["verify-macos-native"]
    assert macos_job.get("runs-on") == "macos-15"
    assert "if" not in macos_job, "verify-macos-native 不得通过作业级 if 跳过发布提交"

    steps = _job_steps(macos_job)
    full_step = next(
        (
            step
            for step in steps
            if ".venv/bin/pytest -q" in str(step.get("run", ""))
            and "-m macos_native" not in str(step.get("run", ""))
        ),
        None,
    )
    native_step = next(
        (
            step
            for step in steps
            if ".venv/bin/pytest -q -m macos_native" in str(step.get("run", ""))
        ),
        None,
    )
    assert full_step is not None, "verify-macos-native 缺少全量 pytest -q 步骤"
    assert native_step is not None, "verify-macos-native 缺少普通 PR 原生专项测试步骤"

    full_if = str(full_step.get("if", ""))
    native_if = str(native_step.get("if", ""))
    assert "github.event_name == 'push'" in full_if
    assert "github.ref == 'refs/heads/main'" in full_if
    assert "github.event_name == 'pull_request'" in full_if
    assert "startsWith(github.head_ref, 'release-please--branches--main')" in full_if
    assert native_if.strip().startswith("!")
    assert "release-please--branches--main" in native_if


def test_ci_workflow_runs_single_macos_job_with_conditional_bundle_verification() -> None:
    """ci.yml 只能声明单个 macos-15 作业，并在 detect-bundle-changes 命中时顺序执行离线归档验证。"""
    workflow = _load_workflow("ci.yml")
    jobs = _workflow_jobs(workflow)

    macos_jobs = [job_id for job_id, job in jobs.items() if job.get("runs-on") == "macos-15"]
    assert macos_jobs == ["verify-macos-native"], (
        f"ci.yml 应仅保留单个 macos-15 作业以避免并发排队抢占，实际：{macos_jobs}"
    )
    assert "verify-macos-bundle" not in jobs, (
        "不得保留独立 verify-macos-bundle 作业并发申请 macOS Runner"
    )

    macos_job = jobs["verify-macos-native"]
    needs = macos_job.get("needs")
    assert needs == "detect-bundle-changes" or needs == ["detect-bundle-changes"], (
        "verify-macos-native 必须依赖 detect-bundle-changes 以决定是否执行归档验证步骤"
    )
    timeout_minutes = macos_job.get("timeout-minutes")
    assert isinstance(timeout_minutes, int) and timeout_minutes >= 30, (
        "合并归档验证后的 verify-macos-native 超时预算应不少于 30 分钟"
    )

    steps = _job_steps(macos_job)
    bundle_step_index = next(
        (
            index
            for index, step in enumerate(steps)
            if "scripts/build_release_bundle.py" in str(step.get("run", ""))
            and "scripts/verify_release_bundle.py" in str(step.get("run", ""))
        ),
        None,
    )
    assert bundle_step_index is not None, "verify-macos-native 缺少离线归档试打包与端到端验证步骤"
    bundle_step = steps[bundle_step_index]
    assert "needs.detect-bundle-changes.outputs.run_bundle == 'true'" in str(
        bundle_step.get("if", "")
    ), "离线归档验证步骤必须受 detect-bundle-changes 输出门控"

    last_pytest_index = max(
        index
        for index, step in enumerate(steps)
        if ".venv/bin/pytest -q" in str(step.get("run", ""))
    )
    assert bundle_step_index > last_pytest_index, "离线归档验证步骤应排在单元测试步骤之后"


def test_release_please_config_forces_tag_creation_and_updates_uv_lock_atomically() -> None:
    """release-please-config.json 必须开启 force-tag-creation 并通过 extra-files 原子更新 uv.lock。"""
    config = json.loads((REPO_ROOT / "release-please-config.json").read_text(encoding="utf-8"))
    assert config.get("draft") is True
    assert config.get("force-tag-creation") is True, (
        "draft 模式下必须开启 force-tag-creation: true，避免合并 Release PR 后因无实体 tag 误开重复 PR"
    )

    root_package = config["packages"]["."]
    extra_files = root_package.get("extra-files")
    assert isinstance(extra_files, list), "packages['.'] 必须配置 extra-files 以原子更新 uv.lock"
    expected_entry = {
        "type": "toml",
        "path": "uv.lock",
        "jsonpath": "$.package[?(@.name.value=='weread-cli')].version",
    }
    assert expected_entry in extra_files, (
        f"release-please-config.json 缺少针对 uv.lock 的 TOML extra-files 配置：{expected_entry}"
    )


def test_ci_workflow_ubuntu_stress_tests_core_async_ui_suites() -> None:
    """ci.yml 的 Ubuntu 跨平台作业必须以 2ms 线程池延迟压测核心异步界面套件。"""
    workflow = _load_workflow("ci.yml")
    ubuntu_job = _workflow_jobs(workflow)["verify-cross-platform"]
    assert ubuntu_job.get("runs-on") == "ubuntu-latest"

    stress_steps = [
        step
        for step in _job_steps(ubuntu_job)
        if _effective_step_env(workflow, ubuntu_job, step).get("WEREAD_TEST_STRESS_THREAD_DELAY_MS")
        == "2"
        or "WEREAD_TEST_STRESS_THREAD_DELAY_MS=2" in str(step.get("run", ""))
    ]
    assert len(stress_steps) == 1, "verify-cross-platform 必须包含慢调度压测步骤"
    run_cmd = str(stress_steps[0].get("run", ""))
    assert ".venv/bin/pytest -q" in run_cmd
    for suite in (
        "tests/ui/test_session_recovery.py",
        "tests/ui/test_exit_sync_queue_ui.py",
        "tests/ui/test_login_ui.py",
        "tests/ui/test_home.py",
    ):
        assert suite in run_cmd, f"慢调度压测缺少核心异步套件：{suite}"


def _run_detect_bundle_changes_script(
    tmp_path: Path,
    *,
    event_name: str,
    changed_files: list[str] | None = None,
    git_exit_code: int = 0,
) -> tuple[subprocess.CompletedProcess[str], dict[str, str]]:
    """在隔离环境和伪造 git 下执行 ci.yml 的 detect-bundle-changes 判定脚本。"""
    workflow = _load_workflow("ci.yml")
    detect_job = _workflow_jobs(workflow)["detect-bundle-changes"]
    check_step = next(
        (step for step in _job_steps(detect_job) if step.get("id") == "check"),
        None,
    )
    assert check_step is not None, "detect-bundle-changes 缺少 id: check 步骤"
    script = str(check_step.get("run", ""))

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir(parents=True, exist_ok=True)
    diff_stdout_file = tmp_path / "git_diff_stdout.txt"
    diff_stdout_file.write_text(
        "\n".join(changed_files or []) + ("\n" if changed_files else ""), encoding="utf-8"
    )

    fake_git = fake_bin / "git"
    if git_exit_code != 0:
        fake_git.write_text(
            f"#!/bin/sh\necho 'fatal: bad revision' >&2\nexit {git_exit_code}\n",
            encoding="utf-8",
        )
    else:
        fake_git.write_text(
            f"#!/bin/sh\ncat '{diff_stdout_file}'\n",
            encoding="utf-8",
        )
    fake_git.chmod(fake_git.stat().st_mode | stat.S_IXUSR)

    output_file = tmp_path / "github_output.txt"
    output_file.write_text("", encoding="utf-8")

    env = os.environ.copy()
    env.update(
        {
            "PATH": f"{fake_bin}{os.pathsep}{env.get('PATH', '')}",
            "GITHUB_OUTPUT": str(output_file),
            "EVENT_NAME": event_name,
            "BASE_SHA": "0000000000000000000000000000000000000000",
        }
    )

    result = subprocess.run(
        ["bash", "-c", script],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    outputs: dict[str, str] = {}
    for line in output_file.read_text(encoding="utf-8").splitlines():
        if "=" in line:
            key, value = line.split("=", maxsplit=1)
            outputs[key] = value
    return result, outputs


def test_ci_detect_bundle_changes_covers_coupled_paths_and_fails_loudly_on_git_error(
    tmp_path: Path,
) -> None:
    """detect-bundle-changes 必须覆盖全部强耦合路径、过滤无关路径，且 git diff 报错时不得静默吞错。"""
    workflow = _load_workflow("ci.yml")
    detect_job = _workflow_jobs(workflow)["detect-bundle-changes"]
    check_step = next(step for step in _job_steps(detect_job) if step.get("id") == "check")
    check_script = str(check_step.get("run", ""))
    assert not re.search(r"if\s+git\s+diff\b.*\|", check_script), (
        "detect-bundle-changes 禁止使用 `if git diff ... | grep` 管道以免静默吞掉 git 报错"
    )

    # 1. push 事件始终触发
    push_result, push_outputs = _run_detect_bundle_changes_script(
        tmp_path / "push", event_name="push"
    )
    assert push_result.returncode == 0, push_result.stderr
    assert push_outputs == {"run_bundle": "true"}

    # 2. 所有与离线归档打包/安装/原生依赖校验/入口/升级迁移强耦合的路径均必须触发
    coupled_paths = [
        "pyproject.toml",
        "uv.lock",
        "LICENSE",
        "README.md",
        "release-please-config.json",
        ".release-please-manifest.json",
        "scripts/build_release_bundle.py",
        ".github/workflows/ci.yml",
        "tests/packaging/test_release_bundle.py",
        "src/weread_cli/__main__.py",
        "src/weread_cli/cli.py",
        "src/weread_cli/rendering/native_check.py",
        "src/weread_cli/rendering/graphics_render.py",
        "src/weread_cli/terminal/startup.py",
        "src/weread_cli/core/upgrade.py",
        "src/weread_cli/core/paths.py",
        "src/weread_cli/core/models.py",
        "src/weread_cli/core/positions.py",
        "src/weread_cli/storage/progress.py",
    ]
    for index, rel_path in enumerate(coupled_paths):
        run_dir = tmp_path / f"coupled_{index}"
        run_dir.mkdir()
        result, outputs = _run_detect_bundle_changes_script(
            run_dir, event_name="pull_request", changed_files=[rel_path]
        )
        assert result.returncode == 0, f"{rel_path}: {result.stderr}"
        assert outputs == {"run_bundle": "true"}, f"强耦合路径未触发离线归档验证：{rel_path}"

    # 3. 无关路径不触发
    unrelated_dir = tmp_path / "unrelated"
    unrelated_dir.mkdir()
    unrelated_result, unrelated_outputs = _run_detect_bundle_changes_script(
        unrelated_dir,
        event_name="pull_request",
        changed_files=[
            "src/weread_cli/ui/home.py",
            "docs/adr/0019-render-worker-seam-and-native-test-boundary.md",
        ],
    )
    assert unrelated_result.returncode == 0, unrelated_result.stderr
    assert unrelated_outputs == {"run_bundle": "false"}

    # 4. git diff 失败时必须非零退出，不得静默输出 run_bundle=false
    error_dir = tmp_path / "git_error"
    error_dir.mkdir()
    error_result, error_outputs = _run_detect_bundle_changes_script(
        error_dir, event_name="pull_request", git_exit_code=128
    )
    assert error_result.returncode != 0
    assert error_outputs == {}


def test_release_workflow_verifies_release_pr_in_isolated_readonly_job() -> None:
    """release.yml 必须保持零自定义密钥与最小权限隔离，在独立只读作业 verify-release-pr 中校验 Release PR。"""
    workflow_text = (REPO_ROOT / ".github" / "workflows" / "release.yml").read_text(
        encoding="utf-8"
    )
    assert "secrets." not in workflow_text, (
        "发版工作流必须保持零外部密钥模式（仅用内置 github.token）"
    )

    workflow = _load_workflow("release.yml")
    jobs = _workflow_jobs(workflow)

    # 1. 写权限 release-please 仅输出待检 PR 状态，不得执行二次 git push、应用依赖同步或测试
    rp_job = jobs["release-please"]
    rp_outputs = rp_job.get("outputs")
    assert isinstance(rp_outputs, dict)
    assert rp_outputs.get("pr_exists") == "${{ steps.check_pr.outputs.exists }}"
    assert rp_outputs.get("pr_branch") == "${{ steps.check_pr.outputs.branch }}"
    rp_steps = _job_steps(rp_job)
    rp_runs = "\n".join(str(step.get("run", "")) for step in rp_steps)
    assert "uv sync" not in rp_runs, "写权限 release-please 作业禁止直接安装项目依赖或运行测试"
    assert "pytest" not in rp_runs
    assert "git push" not in rp_runs, (
        "uv.lock 已由 extra-files 原子更新，禁止 release-please 作业二次推送"
    )
    assert "uv lock" not in rp_runs, "写权限 release-please 作业不得再执行 uv lock 改写分支"
    assert not any(
        str(step.get("uses", "")).startswith("actions/checkout@") for step in rp_steps
    ), "写权限 release-please 作业无需检出 Release PR 分支"

    # 2. 独立只读下游作业 verify-release-pr 执行完整静态/类型检查与跨平台单测
    assert "verify-release-pr" in jobs, "release.yml 缺少独立只读下游作业 verify-release-pr"
    verify_job = jobs["verify-release-pr"]
    assert verify_job.get("needs") == "release-please" or verify_job.get("needs") == [
        "release-please"
    ]
    verify_if = str(verify_job.get("if", ""))
    assert "needs.release-please.result == 'success'" in verify_if
    assert "needs.release-please.outputs.pr_exists == 'true'" in verify_if
    assert verify_job.get("runs-on") == "ubuntu-latest"
    assert verify_job.get("permissions") == {"contents": "read"}, (
        "verify-release-pr 必须严格限定为 contents: read 只读权限"
    )

    verify_steps = _job_steps(verify_job)
    checkout_step = next(
        (
            step
            for step in verify_steps
            if str(step.get("uses", "")).startswith("actions/checkout@")
        ),
        None,
    )
    assert checkout_step is not None
    checkout_with = checkout_step.get("with")
    assert isinstance(checkout_with, dict)
    assert checkout_with.get("ref") == "${{ needs.release-please.outputs.pr_branch }}"

    verify_runs = "\n".join(str(step.get("run", "")) for step in verify_steps)
    for expected_cmd in (
        "uv lock --check",
        "uv sync --locked --dev --python 3.13",
        ".venv/bin/ruff check .",
        ".venv/bin/ruff format --check .",
        ".venv/bin/mypy",
        '.venv/bin/pytest -q -m "not macos_native"',
    ):
        assert expected_cmd in verify_runs, f"verify-release-pr 缺少校验命令：{expected_cmd}"

    lock_check_index = next(
        index
        for index, step in enumerate(verify_steps)
        if "uv lock --check" in str(step.get("run", ""))
    )
    sync_index = next(
        index
        for index, step in enumerate(verify_steps)
        if "uv sync --locked --dev --python 3.13" in str(step.get("run", ""))
    )
    assert lock_check_index < sync_index, (
        "verify-release-pr 必须在 uv sync --locked 前先执行 uv lock --check"
    )


def _extract_embedded_python_script(step_run: str) -> str:
    """从步骤的 run 脚本中提取 heredoc 内嵌 Python 源码。"""
    match = re.search(
        r"(?:python3|python)\s+-\s+<<'PY'\n(.*?)\n[ \t]*PY\b",
        step_run,
        flags=re.DOTALL,
    )
    assert match is not None, "步骤缺少内嵌 Python heredoc 脚本"
    return textwrap.dedent(match.group(1))


def _install_fake_release_gh(
    fake_bin: Path,
    state_file: Path,
    events_log: Path,
) -> None:
    """在 fake_bin 中安装伪造 gh 可执行脚本，记录 API 调用并按 state_file 构造响应。"""
    fake_gh = fake_bin / "gh"
    fake_gh.write_text(
        f"#!{sys.executable}\n"
        "import json, pathlib, sys\n"
        f"state = json.loads(pathlib.Path({str(state_file)!r}).read_text(encoding='utf-8'))\n"
        f"log_path = pathlib.Path({str(events_log)!r})\n"
        "args = sys.argv[1:]\n"
        "method = 'GET'\n"
        "if '--method' in args:\n"
        "    method = args[args.index('--method') + 1]\n"
        "endpoint = next((a for a in args if a.startswith('/repos/')), '')\n"
        "stdin_body = sys.stdin.read() if '--input' in args else ''\n"
        "payload = json.loads(stdin_body) if stdin_body.strip() else None\n"
        "with log_path.open('a', encoding='utf-8') as f:\n"
        "    f.write(json.dumps({'tool': 'gh', 'method': method, 'endpoint': endpoint, 'payload': payload}) + '\\n')\n"
        "if method == 'GET' and endpoint.endswith('/assets?per_page=100'):\n"
        "    print(json.dumps(state.get('assets', [])))\n"
        "elif method == 'GET':\n"
        "    print(json.dumps(state['release']))\n"
        "elif method == 'DELETE':\n"
        "    print('{}')\n"
        "elif method == 'PATCH':\n"
        "    resp = dict(payload or {})\n"
        "    if state.get('patch_response_draft') is None:\n"
        "        resp['draft'] = state['release'].get('draft', True)\n"
        "    else:\n"
        "        resp['draft'] = state['patch_response_draft']\n"
        "    if state.get('patch_response_tag') is not None:\n"
        "        resp['tag_name'] = state['patch_response_tag']\n"
        "    print(json.dumps(resp))\n",
        encoding="utf-8",
    )
    fake_gh.chmod(fake_gh.stat().st_mode | stat.S_IXUSR)


def _read_jsonl_events(events_log: Path) -> list[dict[str, Any]]:
    """读取伪造 CLI 写入的 JSONL 调用事件日志。"""
    return [
        json.loads(line)
        for line in events_log.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _run_upload_draft_assets_script(
    tmp_path: Path,
    *,
    release_payload: dict[str, Any],
    existing_assets: list[dict[str, Any]] | None = None,
    curl_exit_code: int = 0,
    patch_response_tag: str | None = None,
    patch_response_draft: bool | None = None,
) -> tuple[subprocess.CompletedProcess[str], list[dict[str, Any]]]:
    """在隔离环境和伪造 gh/curl 下执行 upload-draft-assets 的内嵌 Python 上传与写回脚本。"""
    workflow = _load_workflow("release.yml")
    upload_job = _workflow_jobs(workflow)["upload-draft-assets"]
    upload_step = next(
        (step for step in _job_steps(upload_job) if "sha256sum" in str(step.get("run", ""))),
        None,
    )
    assert upload_step is not None, "upload-draft-assets 缺少校验上传步骤"
    script = _extract_embedded_python_script(str(upload_step.get("run", "")))

    work_dir = tmp_path / "work"
    dist_dir = work_dir / "dist"
    dist_dir.mkdir(parents=True, exist_ok=True)
    archive_name = "weread-cli-0.2.0-macos-arm64.tar.gz"
    sha_name = f"{archive_name}.sha256"
    (dist_dir / archive_name).write_bytes(b"fake-tarball")
    (dist_dir / sha_name).write_text(f"{'a' * 64}  {archive_name}\n", encoding="utf-8")

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir(parents=True, exist_ok=True)
    events_log = tmp_path / "events.jsonl"
    events_log.write_text("", encoding="utf-8")
    state_file = tmp_path / "mock_state.json"
    state_file.write_text(
        json.dumps(
            {
                "release": release_payload,
                "assets": existing_assets or [],
                "patch_response_tag": patch_response_tag,
                "patch_response_draft": patch_response_draft,
                "curl_exit_code": curl_exit_code,
            }
        ),
        encoding="utf-8",
    )

    _install_fake_release_gh(fake_bin, state_file, events_log)

    fake_curl = fake_bin / "curl"
    fake_curl.write_text(
        f"#!{sys.executable}\n"
        "import json, pathlib, sys\n"
        f"state = json.loads(pathlib.Path({str(state_file)!r}).read_text(encoding='utf-8'))\n"
        f"log_path = pathlib.Path({str(events_log)!r})\n"
        "args = sys.argv[1:]\n"
        "url = args[-1] if args else ''\n"
        "with log_path.open('a', encoding='utf-8') as f:\n"
        "    f.write(json.dumps({'tool': 'curl', 'url': url}) + '\\n')\n"
        "if state['curl_exit_code'] != 0:\n"
        "    sys.stderr.write('curl: upload failed\\n')\n"
        "    sys.exit(state['curl_exit_code'])\n",
        encoding="utf-8",
    )
    fake_curl.chmod(fake_curl.stat().st_mode | stat.S_IXUSR)

    env = os.environ.copy()
    env.update(
        {
            "PATH": f"{fake_bin}{os.pathsep}{env.get('PATH', '')}",
            "GH_TOKEN": "fake-token",
            "REPO": "e7h4nw4n9/weread-cli",
            "RELEASE_ID": "999",
            "TARGET_TAG": "v0.2.0",
            "TARGET_VERSION": "0.2.0",
            "TARGET_SHA": "deadbeef1234",
        }
    )

    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=work_dir,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    return result, _read_jsonl_events(events_log)


def test_release_upload_draft_assets_uploads_before_patch_and_heals_failed_markers(
    tmp_path: Path,
) -> None:
    """upload-draft-assets 必须先清旧资产并完成全部上传，最后一步再 PATCH 且幂等清除失败前缀与警示块。"""
    dirty_body = (
        "<!-- release-build-status:start -->\n"
        "> [!CAUTION]\n"
        "> 旧失败警示\n"
        "<!-- release-build-status:end -->\n\n"
        "## [0.2.0]\n\n维护者手写说明。\n\n"
        "<!-- release-bundle-metadata:start -->\n"
        "旧元数据\n"
        "<!-- release-bundle-metadata:end -->"
    )
    draft_release = {
        "id": 999,
        "draft": True,
        "tag_name": "v0.2.0",
        "name": "[BUILD FAILED - DO NOT PUBLISH] [BUILD FAILED - DO NOT PUBLISH] weread-cli v0.2.0",
        "body": dirty_body,
        "upload_url": "https://uploads.github.com/repos/e7h4nw4n9/weread-cli/releases/999/assets{?name,label}",
    }
    existing_assets = [
        {"id": 101, "name": "weread-cli-0.2.0-macos-arm64.tar.gz"},
        {"id": 102, "name": "weread-cli-0.2.0-macos-arm64.tar.gz.sha256"},
        {"id": 103, "name": "other-asset.txt"},
    ]

    # 1. 成功路径：必须先 DELETE 旧资产 -> curl 上传全部资产 -> 最后 PATCH，并自愈标题和正文
    ok_result, ok_events = _run_upload_draft_assets_script(
        tmp_path / "ok",
        release_payload=draft_release,
        existing_assets=existing_assets,
    )
    assert ok_result.returncode == 0, ok_result.stderr

    delete_indices = [
        idx for idx, ev in enumerate(ok_events) if ev["tool"] == "gh" and ev["method"] == "DELETE"
    ]
    upload_indices = [idx for idx, ev in enumerate(ok_events) if ev["tool"] == "curl"]
    patch_indices = [
        idx for idx, ev in enumerate(ok_events) if ev["tool"] == "gh" and ev["method"] == "PATCH"
    ]
    assert len(delete_indices) == 2
    assert len(upload_indices) == 2
    assert len(patch_indices) == 1
    assert max(delete_indices) < min(upload_indices), "必须先删除同名旧资产再上传新资产"
    assert max(upload_indices) < patch_indices[0], "必须完成全部资产上传后再 PATCH 更新草稿"

    patch_payload = ok_events[patch_indices[0]]["payload"]
    assert patch_payload["tag_name"] == "v0.2.0"
    assert patch_payload["target_commitish"] == "deadbeef1234"
    assert patch_payload["name"] == "weread-cli v0.2.0"
    assert "[BUILD FAILED - DO NOT PUBLISH]" not in patch_payload["name"]
    assert "<!-- release-build-status:start -->" not in patch_payload["body"]
    assert "<!-- release-build-status:end -->" not in patch_payload["body"]
    assert "## [0.2.0]" in patch_payload["body"]
    assert "维护者手写说明。" in patch_payload["body"]
    assert "<!-- release-bundle-metadata:start -->" in patch_payload["body"]
    assert "deadbeef1234" in patch_payload["body"]
    assert "a" * 64 in patch_payload["body"]

    # 2. 上传失败路径：curl 失败后严禁执行 PATCH（避免写回成功元数据或清除失败标记）
    fail_result, fail_events = _run_upload_draft_assets_script(
        tmp_path / "curl_fail",
        release_payload=draft_release,
        existing_assets=existing_assets,
        curl_exit_code=22,
    )
    assert fail_result.returncode != 0
    assert not any(ev["tool"] == "gh" and ev["method"] == "PATCH" for ev in fail_events)

    # 3. 非草稿态护栏：已公开 Release 必须立即拒绝，不得删资产、上传或 PATCH
    published_release = {**draft_release, "draft": False}
    pub_result, pub_events = _run_upload_draft_assets_script(
        tmp_path / "published",
        release_payload=published_release,
        existing_assets=existing_assets,
    )
    assert pub_result.returncode != 0
    assert len(pub_events) == 1 and pub_events[0]["method"] == "GET"

    # 4. tag_name 漂移护栏：PATCH 返回的 tag_name 异常时必须报错
    drift_result, _ = _run_upload_draft_assets_script(
        tmp_path / "drift",
        release_payload=draft_release,
        existing_assets=existing_assets,
        patch_response_tag="untagged-999",
    )
    assert drift_result.returncode != 0

    # 5. PATCH 返回态非草稿双保险：若返回 draft!=True 必须明确报错
    non_draft_patch_result, _ = _run_upload_draft_assets_script(
        tmp_path / "patch_non_draft",
        release_payload=draft_release,
        existing_assets=existing_assets,
        patch_response_draft=False,
    )
    assert non_draft_patch_result.returncode != 0
    assert "非草稿态" in non_draft_patch_result.stderr


def _run_mark_draft_failed_script(
    tmp_path: Path,
    *,
    release_payload: dict[str, Any],
    run_url: str = "https://github.com/e7h4nw4n9/weread-cli/actions/runs/12345",
    patch_response_tag: str | None = None,
    patch_response_draft: bool | None = None,
) -> tuple[subprocess.CompletedProcess[str], list[dict[str, Any]]]:
    """在隔离环境和伪造 gh 下执行 mark-draft-failed 的内嵌 Python 标记脚本。"""
    workflow = _load_workflow("release.yml")
    jobs = _workflow_jobs(workflow)
    assert "mark-draft-failed" in jobs, "release.yml 缺少 mark-draft-failed 作业"
    mark_job = jobs["mark-draft-failed"]
    steps = _job_steps(mark_job)
    mark_step = next(
        (step for step in steps if "python3 - <<'PY'" in str(step.get("run", ""))),
        None,
    )
    assert mark_step is not None, "mark-draft-failed 缺少内嵌 Python 标记步骤"
    script = _extract_embedded_python_script(str(mark_step.get("run", "")))

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir(parents=True, exist_ok=True)
    events_log = tmp_path / "events.jsonl"
    events_log.write_text("", encoding="utf-8")
    state_file = tmp_path / "mock_state.json"
    state_file.write_text(
        json.dumps(
            {
                "release": release_payload,
                "patch_response_tag": patch_response_tag,
                "patch_response_draft": patch_response_draft,
            }
        ),
        encoding="utf-8",
    )

    _install_fake_release_gh(fake_bin, state_file, events_log)

    env = os.environ.copy()
    env.update(
        {
            "PATH": f"{fake_bin}{os.pathsep}{env.get('PATH', '')}",
            "GH_TOKEN": "fake-token",
            "REPO": "e7h4nw4n9/weread-cli",
            "RELEASE_ID": "999",
            "TARGET_TAG": "v0.2.0",
            "TARGET_SHA": "deadbeef1234",
            "RUN_URL": run_url,
            "BUILD_RESULT": "failure",
            "UPLOAD_RESULT": "skipped",
        }
    )

    result = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    return result, _read_jsonl_events(events_log)


def test_release_mark_draft_failed_job_contract_and_idempotent_behavior(tmp_path: Path) -> None:
    """mark-draft-failed 必须具备严格触发条件与权限，并能幂等写入失败前缀与警示块且保护 draft 与 tag_name。"""
    workflow = _load_workflow("release.yml")
    jobs = _workflow_jobs(workflow)
    assert "mark-draft-failed" in jobs, "release.yml 缺少 mark-draft-failed 作业"
    mark_job = jobs["mark-draft-failed"]

    needs = mark_job.get("needs")
    assert isinstance(needs, list)
    assert set(needs) == {"resolve-target", "build-and-verify", "upload-draft-assets"}
    mark_if = str(mark_job.get("if", ""))
    assert "!cancelled()" in mark_if
    assert "needs.resolve-target.result == 'success'" in mark_if
    assert "needs.build-and-verify.result == 'failure'" in mark_if
    assert "needs.upload-draft-assets.result == 'failure'" in mark_if
    assert mark_job.get("runs-on") == "ubuntu-latest"
    assert mark_job.get("permissions") == {"contents": "write"}

    # 1. 首次失败标注：添加单次前缀，在正文顶部插入带运行链接的警示锚点块，保留原正文与 tag_name
    clean_draft = {
        "id": 999,
        "draft": True,
        "tag_name": "v0.2.0",
        "name": "weread-cli v0.2.0",
        "body": "## [0.2.0]\n\n正式发布说明。",
    }
    first_result, first_events = _run_mark_draft_failed_script(
        tmp_path / "first",
        release_payload=clean_draft,
        run_url="https://github.com/e7h4nw4n9/weread-cli/actions/runs/1001",
    )
    assert first_result.returncode == 0, first_result.stderr
    assert [ev["method"] for ev in first_events] == ["GET", "PATCH"]
    first_patch = first_events[1]["payload"]
    assert first_patch["tag_name"] == "v0.2.0"
    assert first_patch["target_commitish"] == "deadbeef1234"
    assert first_patch["name"] == "[BUILD FAILED - DO NOT PUBLISH] weread-cli v0.2.0"
    assert first_patch["body"].startswith("<!-- release-build-status:start -->")
    assert "<!-- release-build-status:end -->" in first_patch["body"]
    assert "https://github.com/e7h4nw4n9/weread-cli/actions/runs/1001" in first_patch["body"]
    assert "## [0.2.0]\n\n正式发布说明。" in first_patch["body"]

    # 2. 二次连续失败标注：前缀不得重复叠加，顶部警示块幂等替换为最新运行链接
    second_draft = {
        **clean_draft,
        "name": first_patch["name"],
        "body": first_patch["body"],
    }
    second_result, second_events = _run_mark_draft_failed_script(
        tmp_path / "second",
        release_payload=second_draft,
        run_url="https://github.com/e7h4nw4n9/weread-cli/actions/runs/1002",
    )
    assert second_result.returncode == 0, second_result.stderr
    second_patch = second_events[1]["payload"]
    assert second_patch["name"] == "[BUILD FAILED - DO NOT PUBLISH] weread-cli v0.2.0"
    assert second_patch["body"].count("<!-- release-build-status:start -->") == 1
    assert second_patch["body"].count("<!-- release-build-status:end -->") == 1
    assert "runs/1002" in second_patch["body"]
    assert "runs/1001" not in second_patch["body"]
    assert "## [0.2.0]\n\n正式发布说明。" in second_patch["body"]

    # 3. 非草稿态强校验：draft != True 必须直接失败且严禁 PATCH
    non_draft_result, non_draft_events = _run_mark_draft_failed_script(
        tmp_path / "non_draft",
        release_payload={**clean_draft, "draft": False},
    )
    assert non_draft_result.returncode != 0
    assert [ev["method"] for ev in non_draft_events] == ["GET"]

    # 4. tag_name 漂移校验：返回 tag_name 不一致必须报错
    drift_result, _ = _run_mark_draft_failed_script(
        tmp_path / "drift",
        release_payload=clean_draft,
        patch_response_tag="untagged-abc",
    )
    assert drift_result.returncode != 0

    # 5. PATCH 返回态非草稿双保险：若返回 draft!=True 必须明确报错
    non_draft_patch_result, _ = _run_mark_draft_failed_script(
        tmp_path / "patch_non_draft",
        release_payload=clean_draft,
        patch_response_draft=False,
    )
    assert non_draft_patch_result.returncode != 0
    assert "非草稿态" in non_draft_patch_result.stderr


def test_release_workflow_embedded_python_scripts_have_valid_syntax() -> None:
    """release.yml 中全部内嵌 Python heredoc 脚本必须均能通过 AST 语法解析。"""
    workflow = _load_workflow("release.yml")
    script_count = 0
    for job_id, job in _workflow_jobs(workflow).items():
        for step in _job_steps(job):
            run_cmd = str(step.get("run", ""))
            if "<<'PY'" not in run_cmd:
                continue
            script = _extract_embedded_python_script(run_cmd)
            ast.parse(script, filename=f"release.yml:{job_id}")
            script_count += 1
    assert script_count == 4
