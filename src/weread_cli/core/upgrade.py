"""GitHub Releases 自升级核心逻辑：来源识别、版本解析、校验下载与安全安装。"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import sys
import tarfile
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as package_version
from pathlib import Path
from typing import Literal

import httpx

DEFAULT_GITHUB_REPO = "e7h4nw4n9/weread-cli"
_GITHUB_API_BASE = "https://api.github.com"
_PLATFORM_SUFFIX = "macos-arm64"
_REQUEST_TIMEOUT = httpx.Timeout(20.0, connect=10.0)
_DOWNLOAD_TIMEOUT = httpx.Timeout(120.0, connect=15.0)

InstallSource = Literal["bundle", "homebrew", "source"]

_SEMVER_RE = re.compile(r"^v?(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")


class UpgradeError(RuntimeError):
    """自升级过程中的可读中文错误。"""


@dataclass(frozen=True, slots=True)
class ReleaseAsset:
    """GitHub Release 单个附件的名称与 HTTPS 下载地址。"""

    name: str
    download_url: str


@dataclass(frozen=True, slots=True)
class ReleaseInfo:
    """已发布正式版 Release 的版本信息及归档/校验资产。"""

    version: str
    tag_name: str
    html_url: str
    archive: ReleaseAsset
    checksum: ReleaseAsset


def detect_install_source(
    env: Mapping[str, str] | None = None,
    executable: str | None = None,
) -> InstallSource:
    """根据运行环境变量 env 与可执行文件路径 executable 识别安装来源。"""
    active_env = os.environ if env is None else env
    declared = active_env.get("WEREAD_CLI_INSTALL_SOURCE", "").strip().lower()
    if declared == "bundle":
        return "bundle"
    if declared == "homebrew":
        return "homebrew"

    raw_exec = sys.executable if executable is None else executable
    try:
        resolved = str(Path(raw_exec).resolve())
    except OSError:
        resolved = raw_exec
    if "/Cellar/weread-cli/" in raw_exec or "/Cellar/weread-cli/" in resolved:
        return "homebrew"
    return "source"


def parse_semver(raw: str) -> tuple[int, int, int]:
    """严格解析 X.Y.Z（支持可选 v 前缀）为三元整数；非法格式抛出 UpgradeError。"""
    cleaned = raw.strip()
    match = _SEMVER_RE.fullmatch(cleaned)
    if match is None:
        raise UpgradeError(f"无效的版本号：{raw!r}（仅支持 X.Y.Z 正式版本号）。")
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def installed_version() -> str:
    """返回当前已安装的 weread-cli 版本号。"""
    try:
        return package_version("weread-cli")
    except PackageNotFoundError as error:
        raise UpgradeError("无法识别当前已安装的 weread-cli 版本。") from error


def _github_api_headers() -> dict[str, str]:
    """构造 GitHub Releases API 请求头，自动附加可选 Token（绝不记入日志）。"""
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "weread-cli",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    token = (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _bundle_dirname(version: str) -> str:
    """将语义化版本号 version 规范化并拼装当前平台归档目录名。"""
    major, minor, patch = parse_semver(version)
    return f"weread-cli-{major}.{minor}.{patch}-{_PLATFORM_SUFFIX}"


def _extract_asset(assets: object, expected_name: str) -> ReleaseAsset:
    """从 Release assets 列表中精确查找 expected_name 并校验 HTTPS 下载地址。"""
    if not isinstance(assets, list):
        raise UpgradeError(f"Release 响应缺少资产列表，无法定位 {expected_name}。")
    for item in assets:
        if not isinstance(item, dict):
            continue
        if item.get("name") != expected_name:
            continue
        url = item.get("browser_download_url")
        if not isinstance(url, str) or not url.startswith("https://"):
            raise UpgradeError(f"Release 资产 {expected_name} 缺少有效的 HTTPS 下载地址。")
        return ReleaseAsset(name=expected_name, download_url=url)
    raise UpgradeError(f"该 Release 缺少当前平台资产：{expected_name}。")


def fetch_release(
    target_version: str | None = None,
    *,
    client: httpx.Client | None = None,
    repo: str = DEFAULT_GITHUB_REPO,
) -> ReleaseInfo:
    """查询 GitHub Releases 最新正式版或指定 target_version 正式版元数据与资产。"""
    if target_version is None:
        endpoint = f"{_GITHUB_API_BASE}/repos/{repo}/releases/latest"
        target_label = "最新正式版"
    else:
        major, minor, patch = parse_semver(target_version)
        normalized_tag = f"v{major}.{minor}.{patch}"
        endpoint = f"{_GITHUB_API_BASE}/repos/{repo}/releases/tags/{normalized_tag}"
        target_label = normalized_tag

    owns_client = client is None
    http_client: httpx.Client = (
        httpx.Client(timeout=_REQUEST_TIMEOUT, follow_redirects=True) if client is None else client
    )
    try:
        try:
            response = http_client.get(endpoint, headers=_github_api_headers())
        except httpx.HTTPError as error:
            raise UpgradeError(
                f"无法连接 GitHub Releases（{error.__class__.__name__}）。"
            ) from error
    finally:
        if owns_client:
            http_client.close()

    if response.status_code == 404:
        raise UpgradeError(f"未找到目标发布版本：{target_label}。")
    if response.status_code == 403:
        if response.headers.get("X-RateLimit-Remaining") == "0":
            raise UpgradeError(
                "GitHub API 请求触发限流（HTTP 403），请稍后重试或设置 GITHUB_TOKEN。"
            )
        raise UpgradeError("GitHub API 拒绝访问（HTTP 403），请稍后重试或检查网络。")
    if response.status_code >= 400:
        raise UpgradeError(f"查询 GitHub Releases 失败（HTTP {response.status_code}）。")

    try:
        payload = response.json()
    except ValueError as error:
        raise UpgradeError("GitHub Releases 返回了无法解析的 JSON 响应。") from error
    if not isinstance(payload, dict):
        raise UpgradeError("GitHub Releases 响应格式异常。")

    if payload.get("draft") or payload.get("prerelease"):
        raise UpgradeError(f"目标发布 {target_label} 不是正式版本（draft/prerelease），已拒绝。")

    raw_tag = payload.get("tag_name")
    if not isinstance(raw_tag, str) or not raw_tag.strip():
        raise UpgradeError("Release 响应缺少有效的 tag_name。")
    major, minor, patch = parse_semver(raw_tag)
    normalized_version = f"{major}.{minor}.{patch}"

    archive_name = f"{_bundle_dirname(normalized_version)}.tar.gz"
    checksum_name = f"{archive_name}.sha256"
    archive = _extract_asset(payload.get("assets"), archive_name)
    checksum = _extract_asset(payload.get("assets"), checksum_name)

    html_url = payload.get("html_url")
    safe_html_url = (
        html_url
        if isinstance(html_url, str) and html_url.startswith("https://")
        else f"https://github.com/{repo}/releases/tag/{raw_tag.strip()}"
    )
    return ReleaseInfo(
        version=normalized_version,
        tag_name=raw_tag.strip(),
        html_url=safe_html_url,
        archive=archive,
        checksum=checksum,
    )


def parse_sha256_file(content: str, expected_filename: str) -> str:
    """解析 .sha256 文本 content，校验 64 位摘要格式并与 expected_filename 一致。"""
    lines = [line.strip() for line in content.splitlines() if line.strip()]
    if not lines:
        raise UpgradeError("SHA-256 校验文件为空。")
    parts = lines[0].split(None, 1)
    if len(parts) != 2:
        raise UpgradeError("SHA-256 校验文件格式异常。")
    digest, raw_name = parts[0], parts[1].strip()
    if _SHA256_HEX_RE.fullmatch(digest) is None:
        raise UpgradeError("SHA-256 校验文件中的摘要格式无效。")
    normalized_name = raw_name.lstrip("*")
    if normalized_name != expected_filename:
        raise UpgradeError(
            f"SHA-256 校验文件名不匹配（期望 {expected_filename}，实际 {normalized_name}）。"
        )
    return digest.lower()


def download_and_verify_bundle(
    release: ReleaseInfo,
    dest_dir: Path,
    *,
    client: httpx.Client | None = None,
) -> Path:
    """流式下载 release 的 .sha256 与 .tar.gz 到 dest_dir，强校验 SHA-256 后返回归档路径。"""
    dest_dir.mkdir(parents=True, exist_ok=True)
    archive_path = dest_dir / release.archive.name
    download_headers = {"User-Agent": "weread-cli"}

    owns_client = client is None
    http_client: httpx.Client = (
        httpx.Client(timeout=_DOWNLOAD_TIMEOUT, follow_redirects=True) if client is None else client
    )
    try:
        try:
            checksum_response = http_client.get(
                release.checksum.download_url, headers=download_headers
            )
        except httpx.HTTPError as error:
            raise UpgradeError(f"下载校验文件失败（{error.__class__.__name__}）。") from error
        if checksum_response.status_code >= 400:
            raise UpgradeError(f"下载校验文件失败（HTTP {checksum_response.status_code}）。")
        expected_digest = parse_sha256_file(checksum_response.text, release.archive.name)

        hasher = hashlib.sha256()
        try:
            with http_client.stream(
                "GET", release.archive.download_url, headers=download_headers
            ) as response:
                if response.status_code >= 400:
                    raise UpgradeError(f"下载安装包失败（HTTP {response.status_code}）。")
                with archive_path.open("wb") as handle:
                    for chunk in response.iter_bytes(chunk_size=65536):
                        if not chunk:
                            continue
                        hasher.update(chunk)
                        handle.write(chunk)
        except UpgradeError:
            archive_path.unlink(missing_ok=True)
            raise
        except httpx.HTTPError as error:
            archive_path.unlink(missing_ok=True)
            raise UpgradeError(f"下载安装包失败（{error.__class__.__name__}）。") from error
    finally:
        if owns_client:
            http_client.close()

    actual_digest = hasher.hexdigest().lower()
    if actual_digest != expected_digest:
        archive_path.unlink(missing_ok=True)
        raise UpgradeError("安装包 SHA-256 校验失败，已中止升级（文件可能被篡改或下载不完整）。")
    return archive_path


def _default_python313_base() -> str | None:
    """当前运行环境为 Python 3.13 时返回其基准解释器路径，避免切换解释器触发 Keychain 重复授权。"""
    if sys.version_info[:2] != (3, 13):
        return None
    base = getattr(sys, "_base_executable", sys.executable)
    if isinstance(base, str) and os.path.exists(base):
        return base
    return sys.executable if os.path.exists(sys.executable) else None


def extract_and_install(
    archive_path: Path,
    version: str,
    *,
    env: Mapping[str, str] | None = None,
) -> None:
    """使用 tarfile data 过滤器安全解压 archive_path 并执行对应 version 的 install.sh。"""
    bundle_dirname = _bundle_dirname(version)

    run_env = dict(os.environ if env is None else env)
    if not run_env.get("WEREAD_PYTHON"):
        base_python = _default_python313_base()
        if base_python is not None:
            run_env["WEREAD_PYTHON"] = base_python

    with tempfile.TemporaryDirectory(prefix="weread-upgrade-extract-") as tmp_dir:
        extract_dir = Path(tmp_dir)
        try:
            with tarfile.open(archive_path, "r:gz") as tar:
                tar.extractall(extract_dir, filter="data")
        except (tarfile.TarError, OSError) as error:
            raise UpgradeError(f"解压安装包失败：{error}") from error

        install_script = extract_dir / bundle_dirname / "install.sh"
        if not install_script.is_file() or install_script.is_symlink():
            raise UpgradeError(f"安装包结构不完整，缺少常规文件：{bundle_dirname}/install.sh。")

        # 所有依赖模块已在顶部导入完成，install.sh 原子替换 venv 后可安全返回并清理临时目录。
        try:
            completed = subprocess.run(
                ["bash", str(install_script)],
                env=run_env,
                capture_output=True,
                text=True,
                check=False,
            )
        except OSError as error:
            raise UpgradeError(f"执行安装脚本失败：{error}") from error

        if completed.returncode != 0:
            detail = (completed.stderr or completed.stdout or "").strip()
            suffix = f"：{detail}" if detail else f"（退出码 {completed.returncode}）"
            raise UpgradeError(f"安装新版本失败{suffix}")
