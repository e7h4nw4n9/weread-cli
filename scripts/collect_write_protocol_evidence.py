"""只下载官网公共脚本，为云端写回协议验证保留第一方证据。"""

import argparse
import json
import re
from hashlib import sha256
from pathlib import Path
from urllib.parse import urljoin

import httpx

PUBLIC_ROOT = "https://weread.qq.com/"
ASSET_ROOT = "https://cdn.weread.qq.com/web/wrwebnjlogic/js/"
REFERENCE_ASSETS = (
    "app.d51b45eb.js",
    "9.625560b7.js",
    "utils.2f050835.js",
    "10.e8f29f0a.js",
    "common.8e608efa.js",
    "2.21e0ad32.js",
)
OUTPUT = Path(__file__).resolve().parents[1] / ".scratch/weread-tui-interaction/public-script-cache"


def collect() -> None:
    """采集匿名官网入口和公共脚本，不读取 Keychain、私人正文或执行下载的代码。"""
    OUTPUT.mkdir(parents=True, exist_ok=True)
    manifest: list[dict[str, str | int]] = []
    # 不复用应用账号客户端；这里只建立无登录凭据的公共资源连接。
    with httpx.Client(timeout=30, follow_redirects=True) as client:
        entry = client.get(PUBLIC_ROOT)
        entry.raise_for_status()
        entry_path = OUTPUT / "public-entry.html"
        entry_path.write_bytes(entry.content)
        manifest.append(
            {
                "url": PUBLIC_ROOT,
                "file": entry_path.name,
                "sha256": sha256(entry.content).hexdigest(),
                "bytes": len(entry.content),
            }
        )
        sources = re.findall(
            r"<script\b[^>]*\bsrc\s*=\s*['\"]([^'\"]+)['\"]", entry.text, re.IGNORECASE
        )
        urls = {ASSET_ROOT + name for name in REFERENCE_ASSETS}
        urls.update(
            url
            for source in sources
            if (url := urljoin(PUBLIC_ROOT, source)).startswith(ASSET_ROOT)
        )
        for url in sorted(urls):
            response = client.get(url)
            response.raise_for_status()
            path = OUTPUT / url.rsplit("/", 1)[1]
            path.write_bytes(response.content)
            digest = sha256(response.content).hexdigest()
            manifest.append(
                {"url": url, "file": path.name, "sha256": digest, "bytes": len(response.content)}
            )
            print(f"已保存 {path.name} · SHA-256 {digest}")
    (OUTPUT / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"采集完成：{OUTPUT}")
    print("仅保存匿名公共资源，未读取凭据、私人正文或账号进度，未执行脚本或写入云端。")


def main() -> None:
    """提供帮助与明确的采集失败提示，不打印响应正文。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    try:
        collect()
    except (httpx.HTTPError, OSError) as error:
        parser.exit(1, f"公共脚本采集未完成：{error}\n可联网后重新执行；尚未生成完整采集清单。\n")


if __name__ == "__main__":
    main()
