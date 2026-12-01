"""只查询 macOS 默认浏览器元数据，不启动浏览器。"""

import json
import subprocess
from dataclasses import dataclass

FALLBACK_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36"
)


@dataclass(frozen=True)
class BrowserIdentity:
    """user_agent 为本次扫码身份，warning 表示是否使用兼容身份。"""

    user_agent: str
    warning: str = ""


def browser_user_agent(bundle_id: str, version: str) -> str:
    """按 bundle_id/version 构造已核实的浏览器规范标识。"""
    if not version or not all(part.isdigit() for part in version.split(".")):
        raise ValueError("浏览器版本不可读")
    prefix = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    if bundle_id == "com.google.Chrome":
        return (
            prefix
            + f"AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{version.split('.')[0]}.0.0.0 Safari/537.36"
        )
    if bundle_id == "com.apple.Safari":
        return (
            prefix + f"AppleWebKit/605.1.15 (KHTML, like Gecko) Version/{version} Safari/605.1.15"
        )
    raise ValueError("默认浏览器暂不支持")


def detect_browser_identity() -> BrowserIdentity:
    """查询默认 HTTPS 应用，失败时读取本机 Chrome 版本或使用兼容标识。"""
    script = """ObjC.import('AppKit');
    var url = $.NSWorkspace.sharedWorkspace.URLForApplicationToOpenURL($.NSURL.URLWithString('https://weread.qq.com'));
    if (!url || url.isNil()) { throw Error('No default browser'); }
    var bundle = $.NSBundle.bundleWithURL(url);
    JSON.stringify({id: ObjC.unwrap(bundle.bundleIdentifier), version: ObjC.unwrap(bundle.objectForInfoDictionaryKey('CFBundleShortVersionString'))});"""
    try:
        result = subprocess.run(
            ["/usr/bin/osascript", "-l", "JavaScript", "-e", script],
            capture_output=True,
            text=True,
            timeout=2,
            check=True,
        )
        data = json.loads(result.stdout)
        return BrowserIdentity(browser_user_agent(data["id"], data["version"]))
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        import plistlib
        from pathlib import Path

        user_agent = FALLBACK_USER_AGENT
        try:
            data = plistlib.loads(
                Path("/Applications/Google Chrome.app/Contents/Info.plist").read_bytes()
            )
            user_agent = browser_user_agent("com.google.Chrome", data["CFBundleShortVersionString"])
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return BrowserIdentity(user_agent, "无法识别默认浏览器，使用 Chrome/macOS 兼容身份。")
