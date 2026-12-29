"""测试自升级核心模块的安装来源识别、版本解析、Release 查询、校验下载与安全安装。"""

from __future__ import annotations

import hashlib
import io
import tarfile
from pathlib import Path

import httpx
import pytest

from weread_cli.core import upgrade
from weread_cli.core.upgrade import (
    ReleaseAsset,
    ReleaseInfo,
    UpgradeError,
    detect_install_source,
    download_and_verify_bundle,
    extract_and_install,
    fetch_release,
    installed_version,
    parse_semver,
    parse_sha256_file,
)


@pytest.mark.parametrize(
    ("env", "executable", "expected"),
    [
        ({"WEREAD_CLI_INSTALL_SOURCE": "bundle"}, "/usr/bin/python3", "bundle"),
        ({"WEREAD_CLI_INSTALL_SOURCE": "homebrew"}, "/usr/bin/python3", "homebrew"),
        (
            {},
            "/opt/homebrew/Cellar/weread-cli/0.1.0/libexec/bin/python3.13",
            "homebrew",
        ),
        (
            {},
            "/usr/local/Cellar/weread-cli/0.1.0/libexec/bin/python3.13",
            "homebrew",
        ),
        ({}, "/Users/demo/repo/.venv/bin/python", "source"),
        ({"WEREAD_CLI_INSTALL_SOURCE": "other"}, "/Users/demo/repo/.venv/bin/python", "source"),
    ],
)
def test_detect_install_source_distinguishes_bundle_homebrew_and_source(
    env: dict[str, str],
    executable: str,
    expected: str,
) -> None:
    """detect_install_source 应准确区分 bundle、homebrew 与 source 三种运行来源。"""
    assert detect_install_source(env=env, executable=executable) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("0.1.0", (0, 1, 0)),
        ("v0.2.10", (0, 2, 10)),
        (" 1.0.0 ", (1, 0, 0)),
    ],
)
def test_parse_semver_parses_valid_versions(raw: str, expected: tuple[int, int, int]) -> None:
    """parse_semver 应支持 X.Y.Z 与可选 v 前缀，并按数值元组比较大小。"""
    assert parse_semver(raw) == expected
    assert parse_semver("0.2.0") > parse_semver("0.1.9")
    assert parse_semver("0.1.0") == parse_semver("v0.1.0")


@pytest.mark.parametrize("raw", ["", "0.1", "0.1.0-beta.1", "v1.2.3.4", "abc", "01.2.3"])
def test_parse_semver_rejects_invalid_versions(raw: str) -> None:
    """parse_semver 遇到非法版本号或预发布后缀时应抛出 UpgradeError。"""
    with pytest.raises(UpgradeError, match="版本号"):
        parse_semver(raw)


def test_installed_version_returns_valid_semver() -> None:
    """installed_version 应返回当前已安装包的合法语义化版本号。"""
    current = installed_version()
    assert parse_semver(current) >= (0, 1, 0)


def _release_payload(
    version: str = "0.2.0",
    *,
    draft: bool = False,
    prerelease: bool = False,
    archive_url: str | None = None,
    checksum_url: str | None = None,
    include_checksum: bool = True,
) -> dict[str, object]:
    """构造 GitHub Releases API 响应测试载荷。"""
    archive_name = f"weread-cli-{version}-macos-arm64.tar.gz"
    checksum_name = f"{archive_name}.sha256"
    assets: list[dict[str, object]] = [
        {
            "name": archive_name,
            "browser_download_url": archive_url
            or f"https://github.com/e7h4nw4n9/weread-cli/releases/download/v{version}/{archive_name}",
        }
    ]
    if include_checksum:
        assets.append(
            {
                "name": checksum_name,
                "browser_download_url": checksum_url
                or f"https://github.com/e7h4nw4n9/weread-cli/releases/download/v{version}/{checksum_name}",
            }
        )
    return {
        "tag_name": f"v{version}",
        "html_url": f"https://github.com/e7h4nw4n9/weread-cli/releases/tag/v{version}",
        "draft": draft,
        "prerelease": prerelease,
        "assets": assets,
    }


@pytest.mark.parametrize("token_env", ["GITHUB_TOKEN", "GH_TOKEN"])
def test_fetch_release_queries_latest_and_sends_optional_token(
    monkeypatch: pytest.MonkeyPatch,
    token_env: str,
) -> None:
    """未指定 target_version 时查询 latest，存在 GITHUB_TOKEN 或 GH_TOKEN 时自动附加 Bearer 头。"""
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.setenv(token_env, "secret-token-value")
    seen: list[tuple[str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((str(request.url), request.headers.get("Authorization")))
        return httpx.Response(200, json=_release_payload("0.2.0"))

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        info = fetch_release(client=client)

    assert seen == [
        (
            "https://api.github.com/repos/e7h4nw4n9/weread-cli/releases/latest",
            "Bearer secret-token-value",
        )
    ]
    assert info == ReleaseInfo(
        version="0.2.0",
        tag_name="v0.2.0",
        html_url="https://github.com/e7h4nw4n9/weread-cli/releases/tag/v0.2.0",
        archive=ReleaseAsset(
            name="weread-cli-0.2.0-macos-arm64.tar.gz",
            download_url="https://github.com/e7h4nw4n9/weread-cli/releases/download/v0.2.0/weread-cli-0.2.0-macos-arm64.tar.gz",
        ),
        checksum=ReleaseAsset(
            name="weread-cli-0.2.0-macos-arm64.tar.gz.sha256",
            download_url="https://github.com/e7h4nw4n9/weread-cli/releases/download/v0.2.0/weread-cli-0.2.0-macos-arm64.tar.gz.sha256",
        ),
    )


def test_fetch_release_queries_normalized_tag_when_target_version_given(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """指定 target_version 时应规范化为 tags/vX.Y.Z 请求。"""
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        return httpx.Response(200, json=_release_payload("0.3.1"))

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        info = fetch_release("0.3.1", client=client)

    assert seen_urls == ["https://api.github.com/repos/e7h4nw4n9/weread-cli/releases/tags/v0.3.1"]
    assert info.version == "0.3.1"
    assert info.tag_name == "v0.3.1"


@pytest.mark.parametrize(("draft", "prerelease"), [(True, False), (False, True)])
def test_fetch_release_rejects_draft_and_prerelease(draft: bool, prerelease: bool) -> None:
    """draft 或 prerelease 标记的 Release 必须被显式拒绝。"""

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json=_release_payload("0.2.0", draft=draft, prerelease=prerelease)
        )

    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as client,
        pytest.raises(UpgradeError, match="正式版本"),
    ):
        fetch_release("0.2.0", client=client)


def test_fetch_release_rejects_missing_assets_and_non_https_urls() -> None:
    """缺少归档或校验资产，或下载地址非 https 时必须拒绝。"""

    def missing_checksum(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_release_payload("0.2.0", include_checksum=False))

    with (
        httpx.Client(transport=httpx.MockTransport(missing_checksum)) as client,
        pytest.raises(UpgradeError, match="资产"),
    ):
        fetch_release("0.2.0", client=client)

    def insecure_url(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=_release_payload(
                "0.2.0",
                archive_url="http://example.com/weread-cli-0.2.0-macos-arm64.tar.gz",
            ),
        )

    with (
        httpx.Client(transport=httpx.MockTransport(insecure_url)) as client,
        pytest.raises(UpgradeError, match="HTTPS"),
    ):
        fetch_release("0.2.0", client=client)


@pytest.mark.parametrize(
    ("status_code", "headers", "expected_match"),
    [
        (404, {}, "未找到"),
        (403, {"X-RateLimit-Remaining": "0"}, "限流"),
        (500, {}, "500"),
    ],
)
def test_fetch_release_reports_http_errors_cleanly(
    status_code: int,
    headers: dict[str, str],
    expected_match: str,
) -> None:
    """404、403 限流与服务端异常应转化为可读中文 UpgradeError。"""

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, headers=headers, json={"message": "error"})

    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as client,
        pytest.raises(UpgradeError, match=expected_match),
    ):
        fetch_release("0.9.9", client=client)


def test_parse_sha256_file_validates_digest_and_filename() -> None:
    """parse_sha256_file 应校验 64 位十六进制摘要与归档文件名一致。"""
    digest = "a" * 64
    filename = "weread-cli-0.2.0-macos-arm64.tar.gz"
    assert parse_sha256_file(f"{digest}  {filename}\n", filename) == digest
    assert parse_sha256_file(f"{digest.upper()} *{filename}\n", filename) == digest

    with pytest.raises(UpgradeError, match="SHA-256"):
        parse_sha256_file(f"short  {filename}\n", filename)

    with pytest.raises(UpgradeError, match="文件名"):
        parse_sha256_file(f"{digest}  other.tar.gz\n", filename)


def test_download_and_verify_bundle_succeeds_and_rejects_tampering(tmp_path: Path) -> None:
    """正常归档应通过 SHA-256 校验落盘，字节被篡改时必须报错拦截并清理归档。"""
    archive_bytes = b"fake-tarball-content-for-upgrade"
    digest = hashlib.sha256(archive_bytes).hexdigest()
    archive_name = "weread-cli-0.2.0-macos-arm64.tar.gz"
    checksum_name = f"{archive_name}.sha256"
    release = ReleaseInfo(
        version="0.2.0",
        tag_name="v0.2.0",
        html_url="https://github.com/e7h4nw4n9/weread-cli/releases/tag/v0.2.0",
        archive=ReleaseAsset(
            name=archive_name,
            download_url=f"https://github.com/e7h4nw4n9/weread-cli/releases/download/v0.2.0/{archive_name}",
        ),
        checksum=ReleaseAsset(
            name=checksum_name,
            download_url=f"https://github.com/e7h4nw4n9/weread-cli/releases/download/v0.2.0/{checksum_name}",
        ),
    )

    def ok_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(".sha256"):
            return httpx.Response(200, text=f"{digest}  {archive_name}\n")
        return httpx.Response(200, content=archive_bytes)

    with httpx.Client(transport=httpx.MockTransport(ok_handler)) as client:
        archive_path = download_and_verify_bundle(release, tmp_path / "ok", client=client)

    assert archive_path.read_bytes() == archive_bytes

    def tampered_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(".sha256"):
            return httpx.Response(200, text=f"{digest}  {archive_name}\n")
        return httpx.Response(200, content=archive_bytes + b"tampered")

    tampered_dir = tmp_path / "tampered"
    with (
        httpx.Client(transport=httpx.MockTransport(tampered_handler)) as client,
        pytest.raises(UpgradeError, match="SHA-256"),
    ):
        download_and_verify_bundle(release, tampered_dir, client=client)

    assert not (tampered_dir / archive_name).exists()


def _build_tarball(archive_path: Path, files: dict[str, bytes]) -> None:
    """将 files 映射打包为 tar.gz 归档文件 archive_path。"""
    with tarfile.open(archive_path, "w:gz") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            info.mode = 0o755 if name.endswith(".sh") else 0o644
            tar.addfile(info, io.BytesIO(data))


def test_extract_and_install_runs_install_script_and_passes_python_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """安全解压后应执行 install.sh，并按探测替身或显式 env 决定 WEREAD_PYTHON 透传。"""
    marker = tmp_path / "installed.txt"
    archive = tmp_path / "weread-cli-0.2.0-macos-arm64.tar.gz"
    script = (
        f'#!/usr/bin/env bash\nset -euo pipefail\nprintf "%s" "${{WEREAD_PYTHON:-}}" > "{marker}"\n'
    ).encode()
    _build_tarball(archive, {"weread-cli-0.2.0-macos-arm64/install.sh": script})

    monkeypatch.setattr(upgrade, "_default_python313_base", lambda: "/detected/python3.13")
    extract_and_install(archive, "0.2.0", env={"PATH": "/usr/bin:/bin"})
    assert marker.read_text(encoding="utf-8") == "/detected/python3.13"

    monkeypatch.setattr(upgrade, "_default_python313_base", lambda: None)
    extract_and_install(archive, "0.2.0", env={"PATH": "/usr/bin:/bin"})
    assert marker.read_text(encoding="utf-8") == ""

    monkeypatch.setattr(upgrade, "_default_python313_base", lambda: "/detected/python3.13")
    extract_and_install(
        archive,
        "0.2.0",
        env={"PATH": "/usr/bin:/bin", "WEREAD_PYTHON": "/custom/python3.13"},
    )
    assert marker.read_text(encoding="utf-8") == "/custom/python3.13"


def test_extract_and_install_raises_on_nonzero_script_exit(tmp_path: Path) -> None:
    """install.sh 非零退出时必须抛出包含错误信息的 UpgradeError。"""
    archive = tmp_path / "weread-cli-0.2.0-macos-arm64.tar.gz"
    script = b"#!/usr/bin/env bash\necho 'install failed reason' >&2\nexit 1\n"
    _build_tarball(archive, {"weread-cli-0.2.0-macos-arm64/install.sh": script})

    with pytest.raises(UpgradeError, match="install failed reason"):
        extract_and_install(archive, "0.2.0", env={"PATH": "/usr/bin:/bin"})


def test_extract_and_install_blocks_path_traversal_members(tmp_path: Path) -> None:
    """包含路径穿越成员的归档必须在解压阶段被拦截并抛 UpgradeError。"""
    archive = tmp_path / "weread-cli-0.2.0-macos-arm64.tar.gz"
    _build_tarball(
        archive,
        {
            "../escape.txt": b"evil",
            "weread-cli-0.2.0-macos-arm64/install.sh": b"#!/usr/bin/env bash\nexit 0\n",
        },
    )

    with pytest.raises(UpgradeError, match="解压"):
        extract_and_install(archive, "0.2.0", env={"PATH": "/usr/bin:/bin"})


def test_extract_and_install_requires_regular_install_script(tmp_path: Path) -> None:
    """归档中缺少预期目录结构或 install.sh 时必须拒绝执行。"""
    archive = tmp_path / "weread-cli-0.2.0-macos-arm64.tar.gz"
    _build_tarball(archive, {"weread-cli-0.2.0-macos-arm64/README.txt": b"hi"})

    with pytest.raises(UpgradeError, match=r"install\.sh"):
        extract_and_install(archive, "0.2.0", env={"PATH": "/usr/bin:/bin"})
