"""验证资源包、账号隔离缓存和不访问本地文件的资源解析。"""

import asyncio
import io
import tarfile
import zipfile
from pathlib import Path

import httpx
import pytest
from PIL import Image

from weread_cli.account.credentials import Credentials
from weread_cli.core.models import Book, Chapter, ChapterDocument
from weread_cli.weread.client import create_web_client
from weread_cli.weread.resources import load_images, verify_image


async def test_zip_images_are_cached_by_account_without_extracting_paths(tmp_path: Path) -> None:
    """tmp_path 为隔离缓存；归档路径不会作为本地路径解压。"""
    image = io.BytesIO()
    Image.new("RGB", (8, 8), "red").save(image, format="PNG")
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("../../picture-key", image.getvalue())
    downloads = 0

    def respond(request: httpx.Request) -> httpx.Response:
        """为 request 提供章节级资源地址及 ZIP 二进制。"""
        nonlocal downloads
        if request.url.path == "/web/book/chapterInfos":
            return httpx.Response(
                200,
                json=[
                    {
                        "bookId": "1",
                        "updated": [
                            {"chapterUid": 2, "tar": "https://res.weread.qq.com/chapter-assets"},
                        ],
                    }
                ],
            )
        assert request.url.host == "res.weread.qq.com"
        assert "x-skey" not in request.headers
        downloads += 1
        return httpx.Response(200, content=archive.getvalue())

    document = ChapterDocument(
        Book("reader", "1", "书"),
        Chapter("2", "章"),
        '<p>正文</p><img src="Images/picture-key">',
        "epub",
    )
    async with create_web_client(
        Credentials(vid="reader", skey="secret"), httpx.MockTransport(respond)
    ) as client:
        resources = await load_images(
            client, document, tmp_path, transport=httpx.MockTransport(respond)
        )
        cached = await load_images(
            client, document, tmp_path, transport=httpx.MockTransport(respond)
        )
    assert not resources.missing
    assert resources.paths["Images/picture-key"].is_relative_to(tmp_path)
    assert cached.paths == resources.paths
    assert downloads == 1
    assert not (tmp_path.parent / "picture-key").exists()


async def test_missing_images_do_not_trigger_local_or_arbitrary_network_access(
    tmp_path: Path,
) -> None:
    """tmp_path 是隔离缓存；正文不能指定任意主机或本地文件读取。"""

    def respond(request: httpx.Request) -> httpx.Response:
        """只允许 request 查询官方资源目录，其余访问使测试失败。"""
        assert request.url.path == "/web/book/chapterInfos"
        return httpx.Response(200, json=[{"bookId": "1", "updated": []}])

    document = ChapterDocument(
        Book("reader", "1", "书"),
        Chapter("2", "章"),
        '<img src="file:///etc/passwd"><img src="https://example.invalid/private">',
        "epub",
    )
    transport = httpx.MockTransport(respond)
    async with create_web_client(Credentials(vid="reader", skey="secret"), transport) as client:
        resources = await load_images(client, document, tmp_path, transport)
    assert len(resources.missing) == 2
    assert not resources.paths
    assert resources.warning


async def test_tar_picture_cache_is_not_shared_between_accounts(tmp_path: Path) -> None:
    """tmp_path 相同也不能让两个账号共用图片命名空间。"""
    image = io.BytesIO()
    Image.new("RGB", (8, 8), "blue").save(image, format="PNG")
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w") as bundle:
        member = tarfile.TarInfo("Images/picture-key")
        member.size = len(image.getvalue())
        bundle.addfile(member, io.BytesIO(image.getvalue()))

    def respond(request: httpx.Request) -> httpx.Response:
        """按 request 返回相同图包，缓存仍须保持账号隔离。"""
        if request.url.path == "/web/book/chapterInfos":
            return httpx.Response(
                200,
                json=[
                    {
                        "bookId": "1",
                        "updated": [
                            {"chapterUid": 2, "tar": "https://res.weread.qq.com/assets"},
                        ],
                    }
                ],
            )
        return httpx.Response(200, content=archive.getvalue())

    paths = []
    transport = httpx.MockTransport(respond)
    for account_id in ("first", "second"):
        document = ChapterDocument(
            Book(account_id, "1", "书"), Chapter("2", "章"), '<img src="picture-key">', "epub"
        )
        async with create_web_client(
            Credentials(vid=account_id, skey="secret"), transport
        ) as client:
            resources = await load_images(client, document, tmp_path, transport)
        paths.append(resources.paths["picture-key"])
    assert paths[0] != paths[1]


def test_truncated_jpeg_cannot_enter_image_cache() -> None:
    """仅头部可读但像素被截断的 JPEG 必须在缓存前失败。"""
    picture = io.BytesIO()
    Image.new("RGB", (100, 100), "red").save(picture, format="JPEG")
    with pytest.raises(OSError):
        verify_image(picture.getvalue()[:-100])


@pytest.mark.parametrize(
    "target",
    [
        "https://res.weread.qq.com/current-name.png",
        "https://wrco-40036.sh.gfp.tencent-cloud.com/current-name.png",
    ],
)
async def test_image_url_redirect_is_followed_without_auth_headers(
    tmp_path: Path, target: str
) -> None:
    """tmp_path 隔离缓存，target 覆盖同源及实际观察到的腾讯云重定向。"""
    picture = io.BytesIO()
    Image.new("RGB", (8, 8), "green").save(picture, format="PNG")
    reference = "https://res.weread.qq.com/old-name.png"
    requested: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """元数据无包，原始 request 重定向，新地址返回普通图片。"""
        if request.url.path == "/web/book/chapterInfos":
            return httpx.Response(200, json=[{"bookId": "1", "updated": []}])
        requested.append(request.url.path)
        assert "x-skey" not in request.headers
        assert "authorization" not in request.headers
        if request.url.path == "/old-name.png":
            return httpx.Response(302, headers={"Location": target})
        assert request.url.path == "/current-name.png"
        if request.url.host == "wrco-40036.sh.gfp.tencent-cloud.com":
            assert "cookie" not in request.headers
        return httpx.Response(200, content=picture.getvalue())

    transport = httpx.MockTransport(respond)
    document = ChapterDocument(
        Book("reader", "1", "书"), Chapter("2", "章"), f'<img src="{reference}">', "epub"
    )
    async with create_web_client(Credentials(vid="reader", skey="secret"), transport) as client:
        resources = await load_images(client, document, tmp_path, transport)
    assert not resources.missing
    assert resources.paths[reference].read_bytes() == picture.getvalue()
    assert requested == ["/old-name.png", "/current-name.png"]


async def test_image_redirect_cannot_request_an_unapproved_host(tmp_path: Path) -> None:
    """tmp_path 为隔离缓存；重定向不能扩大正文的资源访问范围。"""

    def respond(request: httpx.Request) -> httpx.Response:
        """原图 request 跳到非允许域，目标请求不应真正发生。"""
        assert request.url.host != "example.invalid"
        if request.url.path == "/web/book/chapterInfos":
            return httpx.Response(200, json=[{"bookId": "1", "updated": []}])
        return httpx.Response(302, headers={"Location": "https://example.invalid/private.png"})

    transport = httpx.MockTransport(respond)
    document = ChapterDocument(
        Book("reader", "1", "书"),
        Chapter("2", "章"),
        '<img src="https://res.weread.qq.com/redirect.png">',
        "epub",
    )
    async with create_web_client(Credentials(vid="reader", skey="secret"), transport) as client:
        resources = await load_images(client, document, tmp_path, transport)
    assert resources.missing
    assert "允许" in resources.warning


@pytest.mark.parametrize("code", [-2012, -2010, 401])
async def test_session_expiry_is_not_reported_as_missing_images(tmp_path: Path, code: int) -> None:
    """code 为真实业务错误，失效必须传递到登录恢复边界。"""
    from weread_cli.weread.web_reader import WebSessionExpired

    transport = httpx.MockTransport(
        lambda request: httpx.Response(401 if code == 401 else 200, json={"errCode": code})
    )
    document = ChapterDocument(
        Book("reader", "1", ""),
        Chapter("2", ""),
        '<img src="https://res.weread.qq.com/a.png">',
        "epub",
    )
    async with create_web_client(Credentials(vid="reader", skey="test"), transport) as client:
        with pytest.raises(WebSessionExpired):
            await load_images(client, document, tmp_path, transport)


async def test_image_loading_logs_levels_and_redacts_sensitive_urls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证 tar 失败、单图拒绝/HTTP/解码失败及缓存命中均按级记录且不泄露完整 URL 或文件名。"""
    import json

    from weread_cli.core import diagnostics

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    assert diagnostics.configure(level="debug")

    def respond(request: httpx.Request) -> httpx.Response:
        """提供损坏资源包与单图 HTTP 403/坏图响应，用于检查分级日志与脱敏。"""
        if request.url.path == "/web/book/chapterInfos":
            return httpx.Response(
                200,
                json=[
                    {
                        "bookId": "b1",
                        "updated": [
                            {
                                "chapterUid": 2,
                                "tar": "https://res.weread.qq.com/secret-archive-name.tar",
                            },
                        ],
                    }
                ],
            )
        if request.url.path.endswith(".tar"):
            return httpx.Response(200, content=b"not-a-valid-tar")
        if request.url.path.endswith("forbidden-secret.png"):
            return httpx.Response(403)
        return httpx.Response(200, content=b"corrupted-image-bytes")

    transport = httpx.MockTransport(respond)
    document = ChapterDocument(
        Book("reader", "b1", "机密书名"),
        Chapter("2", "机密章节"),
        '<img src="../Images/secret-note.png">'
        '<img src="https://res.weread.qq.com/private/forbidden-secret.png">'
        '<img src="https://res.weread.qq.com/private/broken-secret.jpg">',
        "epub",
    )
    async with create_web_client(
        Credentials(vid="reader", skey="cookie-secret"), transport
    ) as client:
        resources = await load_images(client, document, tmp_path / "cache", transport)
    assert len(resources.missing) == 3

    content = (tmp_path / ".local/state/weread-cli/weread.log").read_text()
    for sensitive in (
        "secret-archive-name",
        "secret-note",
        "forbidden-secret",
        "broken-secret",
        "机密书名",
        "机密章节",
        "cookie-secret",
    ):
        assert sensitive not in content
    entries = [
        (line.split(" ", 3)[2], json.loads(line.split(" ", 3)[3]))
        for line in content.splitlines()
        if line.strip()
    ]
    level_stages = {(level, record["stage"]) for level, record in entries}
    assert {
        ("DEBUG", "render.images.cache"),
        ("WARNING", "render.images.tar"),
        ("WARNING", "render.images.item"),
    } <= level_stages
    item_records = [
        record
        for level, record in entries
        if level == "WARNING" and record["stage"] == "render.images.item"
    ]
    assert len(item_records) == 3
    assert {record["reason"] for record in item_records} >= {"disallowed_host", "http", "decode"}
    assert any(
        record.get("status_code") == 403 and record.get("suffix") == ".png"
        for record in item_records
    )


async def test_image_fetch_failure_and_provider_fallbacks_are_logged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证 chapterInfos 故障、get_images 不可用降级、离线缓存回退及账号验证告警按级记录。"""
    import json

    from weread_cli.account.account import AccountService
    from weread_cli.account.credentials import CredentialStore
    from weread_cli.core import diagnostics
    from weread_cli.weread.provider import WereadProvider

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    assert diagnostics.configure(level="info")

    # 1. chapterInfos 返回 500 -> ERROR render.images.fetch
    fail_transport = httpx.MockTransport(
        lambda request: httpx.Response(500, text="secret-server-error")
    )
    document = ChapterDocument(
        Book("reader", "b1", "书"),
        Chapter("2", "章"),
        '<img src="https://res.weread.qq.com/x.png">',
        "epub",
    )
    async with create_web_client(
        Credentials(vid="reader", skey="skey-secret"), fail_transport
    ) as client:
        await load_images(client, document, tmp_path / "img1", fail_transport)

    # 2. provider.get_images 遇 ChapterUnavailable -> ERROR render.images.unavailable
    unavail_creds = Credentials(vid="reader", skey="skey-secret", api_key="key-secret")
    unavail_creds.session.active = False
    unavail_provider = WereadProvider(
        unavail_creds,
        httpx.MockTransport(lambda request: httpx.Response(200, json={"errCode": -2012})),
        tmp_path / "img2",
    )
    unavail_resources = await unavail_provider.get_images(document)
    assert unavail_resources.missing == ["https://res.weread.qq.com/x.png"]

    # 3. provider 离线缓存回退 -> WARNING cache.fallback
    online = True

    def shelf_respond(request: httpx.Request) -> httpx.Response:
        """首次返回书架写入缓存，第二次断网触发缓存回退。"""
        if not online:
            raise httpx.ConnectError("offline", request=request)
        return httpx.Response(200, json={"books": [{"bookId": "b1", "title": "示例书"}]})

    provider = WereadProvider(
        Credentials(vid="reader", skey="skey-secret", api_key="key-secret"),
        httpx.MockTransport(shelf_respond),
        tmp_path / "cache" / "resources",
        cache_reads=True,
    )
    await provider.get_bookshelf()
    online = False
    await provider.get_bookshelf()

    # 4. AccountService 恢复与网络验证失败 -> INFO account.restore & WARNING account.validate
    store = CredentialStore()
    store.save(Credentials(vid="reader", skey="skey-secret", api_key="key-secret"))
    account = AccountService(
        store,
        httpx.MockTransport(
            lambda request: (_ for _ in ()).throw(httpx.ConnectError("offline", request=request))
        ),
    )
    await account.restore()

    content = (tmp_path / ".local/state/weread-cli/weread.log").read_text()
    for sensitive in ("secret-server-error", "skey-secret", "key-secret", "示例书"):
        assert sensitive not in content
    level_stages = {
        (line.split(" ", 3)[2], json.loads(line.split(" ", 3)[3])["stage"])
        for line in content.splitlines()
        if line.strip()
    }
    assert {
        ("ERROR", "render.images.fetch"),
        ("ERROR", "render.images.unavailable"),
        ("WARNING", "cache.fallback"),
        ("WARNING", "account.validate"),
        ("INFO", "account.restore"),
    } <= level_stages


async def test_footnote_only_chapter_skips_network_and_reports_no_missing_images(
    tmp_path: Path,
) -> None:
    """tmp_path 隔离缓存；仅含 qqreader-footnote 的章节不发起网络请求且不产生缺图警告。"""

    def deny_network(request: httpx.Request) -> httpx.Response:
        """request 到达网络边界即直接失败。"""
        raise AssertionError("footnote marker should not trigger network request")

    transport = httpx.MockTransport(deny_network)
    document = ChapterDocument(
        Book("reader", "b1", "书"),
        Chapter("2", "章"),
        '<p>正文<img alt="详细注释" class="qqreader-footnote" src="../Images/note.png"/>续文</p>',
        "epub",
    )
    async with create_web_client(Credentials(vid="reader", skey="secret"), transport) as client:
        resources = await load_images(client, document, tmp_path, transport)
    assert resources.missing == []
    assert resources.warning == ""


async def test_mixed_chapter_downloads_only_real_images_and_ignores_footnotes(
    tmp_path: Path,
) -> None:
    """tmp_path 隔离缓存；同时含真实插图与脚注标记时只下载真实插图且无缺图告警。"""
    picture = io.BytesIO()
    Image.new("RGB", (8, 8), "green").save(picture, format="PNG")
    requested_paths: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """响应 request 的资源目录与真实插图，确认不请求 note.png。"""
        requested_paths.append(request.url.path)
        if request.url.path == "/web/book/chapterInfos":
            return httpx.Response(200, json=[{"bookId": "b1", "updated": []}])
        return httpx.Response(200, content=picture.getvalue())

    transport = httpx.MockTransport(respond)
    real_url = "https://res.weread.qq.com/real-figure.png"
    document = ChapterDocument(
        Book("reader", "b1", "书"),
        Chapter("2", "章"),
        f'<p>正文<img alt="脚注" class="qqreader-footnote" src="../Images/note.png"/></p><img src="{real_url}"/>',
        "epub",
    )
    async with create_web_client(Credentials(vid="reader", skey="secret"), transport) as client:
        resources = await load_images(client, document, tmp_path, transport)
    assert requested_paths == ["/web/book/chapterInfos", "/real-figure.png"]
    assert list(resources.paths) == [real_url]
    assert resources.missing == []
    assert resources.warning == ""


async def test_load_images_reuses_book_tar_cache_across_chapters(tmp_path: Path) -> None:
    """tmp_path 隔离缓存；同书多章缺图复用 tar_cache，只请求一次 chapterInfos。"""

    def make_archive(member_name: str, color: str) -> bytes:
        """构造含单张 PNG 成员 member_name 与颜色 color 的 ZIP 归档。"""
        picture = io.BytesIO()
        Image.new("RGB", (8, 8), color).save(picture, format="PNG")
        bundle_bytes = io.BytesIO()
        with zipfile.ZipFile(bundle_bytes, "w") as bundle:
            bundle.writestr(member_name, picture.getvalue())
        return bundle_bytes.getvalue()

    archive_ch2 = make_archive("Images/ch2.png", "red")
    archive_ch3 = make_archive("Images/ch3.png", "blue")
    chapter_infos_calls = 0

    def respond(request: httpx.Request) -> httpx.Response:
        """返回整书两章的 tar 索引及各自压缩包，统计 chapterInfos 调用次数。"""
        nonlocal chapter_infos_calls
        if request.url.path == "/web/book/chapterInfos":
            chapter_infos_calls += 1
            return httpx.Response(
                200,
                json=[
                    {
                        "bookId": "b1",
                        "updated": [
                            {"chapterUid": 2, "tar": "https://res.weread.qq.com/ch2.zip"},
                            {"chapterUid": 3, "tar": "https://res.weread.qq.com/ch3.zip"},
                        ],
                    }
                ],
            )
        if request.url.path == "/ch2.zip":
            assert "wr_skey=secret" in request.headers.get("cookie", "")
            assert "x-skey" not in request.headers
            return httpx.Response(200, content=archive_ch2)
        assert request.url.path == "/ch3.zip"
        assert "wr_skey=secret" in request.headers.get("cookie", "")
        assert "x-skey" not in request.headers
        return httpx.Response(200, content=archive_ch3)

    transport = httpx.MockTransport(respond)
    book = Book("reader", "b1", "书")
    doc2 = ChapterDocument(book, Chapter("2", "第二章"), '<img src="Images/ch2.png">', "epub")
    doc3 = ChapterDocument(book, Chapter("3", "第三章"), '<img src="Images/ch3.png">', "epub")
    tar_cache: dict[str, dict[str, str]] = {}

    async with (
        create_web_client(Credentials(vid="reader", skey="secret"), transport) as client,
        httpx.AsyncClient(
            transport=transport, timeout=20, headers={"User-Agent": client.headers["User-Agent"]}
        ) as downloader,
    ):
        res2 = await load_images(
            client, doc2, tmp_path, transport, tar_cache=tar_cache, downloader=downloader
        )
        res3 = await load_images(
            client, doc3, tmp_path, transport, tar_cache=tar_cache, downloader=downloader
        )

    assert chapter_infos_calls == 1
    assert not res2.missing and "Images/ch2.png" in res2.paths
    assert not res3.missing and "Images/ch3.png" in res3.paths


async def test_load_images_downloads_with_bounded_concurrency_and_isolates_external_hosts(
    tmp_path: Path,
) -> None:
    """tmp_path 隔离缓存；多张缺失独立图片按有界并发下载校验，单图失败隔离且外链不泄露 Cookie/认证头。"""
    picture = io.BytesIO()
    Image.new("RGB", (8, 8), "green").save(picture, format="PNG")
    png_bytes = picture.getvalue()
    in_flight = 0
    max_in_flight = 0
    reached_parallel = asyncio.Event()

    async def respond(request: httpx.Request) -> httpx.Response:
        """统计同时在途图片下载数，并校验外链域不携带任何 Cookie 或认证头。"""
        nonlocal in_flight, max_in_flight
        if request.url.path == "/web/book/chapterInfos":
            return httpx.Response(200, json=[{"bookId": "b1", "updated": []}])
        assert "x-skey" not in request.headers
        assert "x-vid" not in request.headers
        assert "authorization" not in request.headers
        if request.url.host == "wrco-40036.sh.gfp.tencent-cloud.com":
            assert "cookie" not in request.headers
        if request.url.path.endswith("bad.png"):
            return httpx.Response(403)
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        if in_flight >= 2:
            reached_parallel.set()
        try:
            await reached_parallel.wait()
            return httpx.Response(200, content=png_bytes)
        finally:
            in_flight -= 1

    urls = [
        "https://res.weread.qq.com/img-1.png",
        "https://wrco-40036.sh.gfp.tencent-cloud.com/img-2.png",
        "https://res.weread.qq.com/img-3.png",
        "https://wrco-40036.sh.gfp.tencent-cloud.com/img-4.png",
        "https://res.weread.qq.com/bad.png",
        "https://wrco-40036.sh.gfp.tencent-cloud.com/img-5.png",
        "https://res.weread.qq.com/img-6.png",
    ]
    source = "".join(f'<img src="{url}">' for url in urls)
    document = ChapterDocument(Book("reader", "b1", "书"), Chapter("2", "章"), source, "epub")
    transport = httpx.MockTransport(respond)

    async with (
        create_web_client(Credentials(vid="reader", skey="secret"), transport) as client,
        httpx.AsyncClient(
            transport=transport, timeout=20, headers={"User-Agent": client.headers["User-Agent"]}
        ) as downloader,
    ):
        resources = await load_images(client, document, tmp_path, transport, downloader=downloader)

    assert reached_parallel.is_set()
    assert 2 <= max_in_flight <= 4
    assert resources.missing == ["https://res.weread.qq.com/bad.png"]
    assert len(resources.paths) == 6
    assert "403" in resources.warning
