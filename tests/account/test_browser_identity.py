"""浏览器元数据及会话标识在外部边界验证。"""

import json
import plistlib
import subprocess
from pathlib import Path

import httpx
import pytest
from keyring.errors import KeyringError
from test_credentials import MemoryKeyring
from typer.testing import CliRunner

from weread_cli.account.auth import LoginAttempt
from weread_cli.account.browser_identity import (
    FALLBACK_USER_AGENT,
    browser_user_agent,
    detect_browser_identity,
)
from weread_cli.account.credentials import Credentials, CredentialStore
from weread_cli.cli import app as cli
from weread_cli.weread.client import create_web_client


@pytest.mark.parametrize(
    "bundle,version,token",
    [
        ("com.google.Chrome", "158.0.8127.38", "Chrome/158.0.0.0"),
        ("com.apple.Safari", "27.2", "Version/27.2"),
    ],
)
def test_default_browser_metadata(
    monkeypatch: pytest.MonkeyPatch, bundle: str, version: str, token: str
) -> None:
    """bundle/version 来自系统进程边界，验证浏览器规范化。"""

    def query(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        """仅模拟系统查询返回，不启动浏览器。"""
        return subprocess.CompletedProcess([], 0, json.dumps({"id": bundle, "version": version}))

    monkeypatch.setattr(subprocess, "run", query)
    identity = detect_browser_identity()
    assert token in identity.user_agent and "Macintosh" in identity.user_agent
    assert not identity.warning


def test_browser_query_failure_falls_back(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """系统查询失败且无本地浏览器配置时回退至固定兼容标识，不读取宿主机真实安装信息。"""

    def fail(*args: object, **kwargs: object) -> None:
        """模拟系统接口不可用。"""
        raise OSError("unavailable")

    monkeypatch.setattr(subprocess, "run", fail)
    missing_plist = tmp_path / "missing-chrome-info.plist"
    identity = detect_browser_identity(chrome_plist=missing_plist)
    assert identity.user_agent == FALLBACK_USER_AGENT
    assert identity.warning

    custom_plist = tmp_path / "Info.plist"
    custom_plist.write_bytes(plistlib.dumps({"CFBundleShortVersionString": "142.0.7000.1"}))
    from_plist = detect_browser_identity(chrome_plist=custom_plist)
    assert "Chrome/142.0.0.0" in from_plist.user_agent
    assert from_plist.warning


async def test_login_and_restart_keep_the_same_identity() -> None:
    """生产客户端完成合成扫码后，保存并恢复相同身份。"""
    ua = browser_user_agent("com.apple.Safari", "27.2")

    def respond(request: httpx.Request) -> httpx.Response:
        """检查实际发送的 UA，而非仅测试模板字符串。"""
        assert request.headers["user-agent"] == ua
        if request.url.path.endswith("getLoginUid"):
            assert not request.url.query
            return httpx.Response(200, json={"uid": "test"})
        if request.url.path.endswith("getLoginInfo"):
            return httpx.Response(200, json={"webLoginVid": "reader", "accessToken": "test"})
        return httpx.Response(200)

    transport = httpx.MockTransport(respond)
    async with create_web_client(transport=transport, user_agent=ua) as client:
        attempt = LoginAttempt(client)
        await attempt.start()
        result = await attempt.poll()
    assert result.credentials is not None
    backend = MemoryKeyring()
    CredentialStore(backend).save(result.credentials)
    restored = CredentialStore(backend).load()
    async with create_web_client(restored, transport) as client:
        await client.get("/api/userInfo")
    CredentialStore(backend).clear()
    CredentialStore(backend).clear()
    assert CredentialStore(backend).load() == Credentials()


async def test_position_signature_uses_actual_http_identity() -> None:
    """实际客户端 UA 必须与进度 appId 的输入相同。"""
    from weread_cli.weread.write_context import position_context
    from weread_cli.weread.write_protocol import enter_payload, web_app_id

    ua = browser_user_agent("com.google.Chrome", "158.0.8127.38")

    def respond(request: httpx.Request) -> httpx.Response:
        """提供上下文所需的完整合成页面。"""
        assert request.headers["user-agent"] == ua
        state = {
            "reader": {
                "psvts": "test",
                "bookInfo": {"bookId": "1", "version": 1},
                "currentChapter": {"chapterUid": 2, "chapterIdx": 1},
            }
        }
        return httpx.Response(200, text="window.__INITIAL_STATE__=" + json.dumps(state))

    async with create_web_client(
        Credentials(vid="reader", skey="test", user_agent=ua), httpx.MockTransport(respond)
    ) as client:
        context = await position_context(client, "1", "2")
        assert enter_payload(context, 0, 0, 100)["appId"] == web_app_id(
            client.headers["user-agent"]
        )


def test_cli_logout_is_idempotent_without_startup(monkeypatch: pytest.MonkeyPatch) -> None:
    """真实CLI清除系统边界测试凭据，不检查图形环境。"""
    backend = MemoryKeyring()
    store = CredentialStore(backend)
    store.save(Credentials(vid="reader", skey="test", api_key="key"))
    monkeypatch.setattr(CredentialStore, "system", classmethod(lambda cls: store))
    runner = CliRunner()
    assert runner.invoke(cli, ["logout"]).exit_code == 0
    assert runner.invoke(cli, ["logout"]).exit_code == 0
    assert store.load() == Credentials()


def test_cli_reports_keychain_delete_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """拒绝删除不能被显示为成功。"""

    class Locked(MemoryKeyring):
        def delete_password(self, service: str, username: str) -> None:
            """模拟系统删除拒绝。"""
            raise KeyringError("locked")

    store = CredentialStore(Locked())
    store.save(Credentials(vid="reader", skey="test"))
    monkeypatch.setattr(CredentialStore, "system", classmethod(lambda cls: store))
    assert CliRunner().invoke(cli, ["logout"]).exit_code == 1
    assert store.load().vid == "reader"


@pytest.mark.parametrize(
    "metadata",
    [
        {"id": "org.mozilla.firefox", "version": "158.0"},
        {"id": "com.google.Chrome", "version": ""},
        {"id": "com.apple.Safari"},
    ],
)
def test_unsupported_or_incomplete_browser_metadata_falls_back(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, metadata: dict[str, str]
) -> None:
    """metadata 是系统边界返回；不可识别时注入缺失路径避免读取宿主机，明确提示并回退。"""

    def query(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        """模拟缺失字段或不支持的浏览器。"""
        return subprocess.CompletedProcess([], 0, json.dumps(metadata))

    monkeypatch.setattr(subprocess, "run", query)
    identity = detect_browser_identity(chrome_plist=tmp_path / "missing-chrome-info.plist")
    assert identity.warning and identity.user_agent == FALLBACK_USER_AGENT
