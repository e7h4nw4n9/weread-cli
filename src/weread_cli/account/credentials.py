"""登录凭据与 macOS Keychain 存取。"""

import json
import sys
from dataclasses import dataclass, field
from threading import Lock

from keyring.backend import KeyringBackend
from keyring.errors import KeyringError

from weread_cli.account.web_session import WebSessionState
from weread_cli.core.paths import APP_NAME


@dataclass(repr=False)
class Credentials:
    """账号授权；vid 为账号标识，user_agent 为会话浏览器身份，其余为令牌与密钥。"""

    vid: str = ""
    skey: str = ""
    refresh_token: str = ""
    api_key: str = ""
    user_agent: str = ""
    cookies: list[dict[str, object]] = field(default_factory=list, repr=False)
    session: WebSessionState = field(default_factory=WebSessionState, repr=False, compare=False)

    def __post_init__(self) -> None:
        """旧凭据没有元数据时保持空列表，由实际响应补齐。"""
        if not self.session.account_id:
            self.session.account_id = self.vid
        if self.cookies and not self.session.cookies:
            self.session.cookies = self.cookies.copy()


class CredentialStore:
    """优先使用指定 Keychain 后端，失败时仅保留当前进程内存。"""

    def __init__(self, backend: KeyringBackend | None = None) -> None:
        """backend 为系统凭据后端；None 表示仅存内存。"""
        self._write_lock = Lock()
        self.backend = backend
        self.warning = "" if backend else "Keychain 不可用，凭据仅保留在本次会话。"
        self._credentials = Credentials()

    @classmethod
    def system(cls) -> "CredentialStore":
        """只启用 macOS Keychain，不选择文件存储后端。"""
        if sys.platform == "darwin":
            from keyring.backends.macOS import Keyring

            return cls(Keyring())  # type: ignore[no-untyped-call]  # 上游构造器未标注类型。
        return cls()

    def load(self) -> Credentials:
        """读取上次保存的凭据；无法读取时提示重新登录。"""
        if self.backend is not None:
            try:
                payload = self.backend.get_password(APP_NAME, "credentials")
                if payload:
                    self._credentials = Credentials(**json.loads(payload))
            except (KeyringError, ValueError, TypeError):
                self.warning = "无法读取 Keychain，请重新登录；凭据仅保留在本次会话。"
                self.backend = None
        return self._credentials

    def save(self, credentials: Credentials) -> None:
        """保存 credentials；Keychain 失败不丢失当前内存中的登录。"""
        with self._write_lock:
            if not credentials.session.active:
                return
            self._credentials = credentials
            if self.backend is not None:
                try:
                    self.backend.set_password(
                        APP_NAME,
                        "credentials",
                        json.dumps(
                            {
                                key: getattr(credentials, key)
                                for key in ("vid", "skey", "refresh_token", "api_key", "user_agent")
                            }
                            | {"cookies": credentials.session.cookies}
                        ),
                    )
                except KeyringError:
                    self.warning = "Keychain 保存失败，凭据仅保留在本次会话。"
                    self.backend = None

    def clear(self) -> None:
        """删除本应用授权，失败交由调用方报告，不更改阅读数据。"""
        with self._write_lock:
            if (
                self.backend is not None
                and self.backend.get_password(APP_NAME, "credentials") is not None
            ):
                self.backend.delete_password(APP_NAME, "credentials")
            self._credentials.session.active = False
            self._credentials.session.save = None
            self._credentials = Credentials()
