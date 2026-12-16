"""验证离线锁定归档打包、哈希校验、安装与卸载脚本的核心契约。"""

from __future__ import annotations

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

import pytest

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
    fake_bin.mkdir(exist_ok=True)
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
