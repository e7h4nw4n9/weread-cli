"""从网页响应到可见中文正文的完整图形阅读路径。"""

import asyncio
import io
import json
import zipfile
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image as PillowImage
from textual.app import App
from textual_image._terminal import CellSize, get_cell_size
from textual_image.renderable.tgp import Image as TGPRenderable

from weread_cli.account.account import AccountService
from weread_cli.account.credentials import Credentials, CredentialStore
from weread_cli.terminal import terminal
from weread_cli.ui.graphics_screen import GraphicsScreen
from weread_cli.ui.reader import ReaderScreen
from weread_cli.weread.chapter_protocol import encode_id
from weread_cli.weread.provider import Book, Chapter, WereadProvider


@pytest.fixture(autouse=True)
def graphical_terminal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """tmp_path/monkeypatch 仅隔离实际终端能力、单元格像素与用户缓存目录。"""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(terminal, "Image", TGPRenderable)
    monkeypatch.setattr(get_cell_size, "_result", CellSize(8, 16), raising=False)


def sample() -> dict[str, Any]:
    """读取自造固定章节样本，预期正文不由被测解码器生成。"""
    data: dict[str, Any] = json.loads(
        (Path(__file__).parents[1] / "fixtures/chapter.json").read_text()
    )
    return data


async def test_chinese_chapter_is_visible_and_original_is_preserved() -> None:
    """校验正文后直接生成中文图形页，原始 XHTML 与版本保持不变。"""
    fixture = sample()

    def respond(request: httpx.Request) -> httpx.Response:
        """按 request 返回同一章节的状态与三个正文分片。"""
        if request.method == "GET":
            state = {
                "reader": {
                    "psvts": "state",
                    "bookInfo": {"bookId": "1"},
                    "currentChapter": {"chapterUid": 2},
                }
            }
            return httpx.Response(
                200, text=f"<script>window.__INITIAL_STATE__={json.dumps(state)};</script>"
            )
        if request.url.path.endswith("/e_2"):
            return httpx.Response(200, json={})
        index = {"e_0": 0, "e_1": 1, "e_3": 2}[request.url.path.rsplit("/", 1)[1]]
        return httpx.Response(200, text=fixture["parts"][index])

    account = AccountService(CredentialStore(), transport=httpx.MockTransport(respond))
    credentials = Credentials(vid="reader", skey="session")
    provider = WereadProvider(credentials, account.transport)
    book, chapter = Book("reader", "1", "示例书"), Chapter("2", "示例章节")
    app = App[None]()
    async with app.run_test(size=(100, 40)) as pilot:
        screen = ReaderScreen(provider, account, book, chapter)
        await app.push_screen(screen)
        await pilot.pause()
        await asyncio.wait_for(app.workers.wait_for_complete(), 15)
        graphic = app.screen
        assert isinstance(graphic, GraphicsScreen) and graphic.picture.image is not None
        assert not app.query("#reading-content")
        assert screen.document is not None
        assert screen.document.source == fixture["source"]
        assert screen.document.revision == fixture["revision"]
        await pilot.press("escape")
        assert len(app.screen_stack) == 1


async def test_returning_to_catalogue_cancels_chapter_request() -> None:
    """请求仍在等待时返回，不让后台 HTTP 请求继续占用资源。"""
    pending, cancelled = asyncio.Event(), asyncio.Event()

    async def respond(request: httpx.Request) -> httpx.Response:
        """让 request 一直等待，以验证取消传播到 HTTP 边界。"""
        pending.set()
        try:
            await asyncio.Future[None]()
        finally:
            cancelled.set()
        raise AssertionError("请求应被取消")

    account = AccountService(CredentialStore(), transport=httpx.MockTransport(respond))
    provider = WereadProvider(Credentials(vid="reader", skey="session"), account.transport)
    app = App[None]()
    async with app.run_test(size=(100, 40)) as pilot:
        await app.push_screen(
            ReaderScreen(provider, account, Book("reader", "1", "书"), Chapter("2", "章"))
        )
        await asyncio.wait_for(pending.wait(), timeout=2)
        await pilot.press("escape")
        await asyncio.wait_for(cancelled.wait(), timeout=2)


@pytest.mark.macos_native
async def test_illustrated_chapter_displays_image_in_original_order(tmp_path: Path) -> None:
    """tmp_path 隔离缓存；正文图片从资源包参与真实排版，生成书页中能看到红色插图。"""
    fixture = json.loads(
        (Path(__file__).parents[1] / "fixtures/illustrated-chapter.json").read_text()
    )
    picture = io.BytesIO()
    PillowImage.new("RGB", (8, 8), "red").save(picture, format="PNG")
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("Images/picture-key", picture.getvalue())

    def respond(request: httpx.Request) -> httpx.Response:
        """按 request 提供真实解码路径所需的自造图文响应。"""
        if request.url.host == "res.weread.qq.com":
            return httpx.Response(200, content=archive.getvalue())
        if request.method == "GET":
            state = {
                "reader": {
                    "psvts": "state",
                    "bookInfo": {"bookId": "1"},
                    "currentChapter": {"chapterUid": 2},
                }
            }
            return httpx.Response(
                200, text=f"<script>window.__INITIAL_STATE__={json.dumps(state)};</script>"
            )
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
        if request.url.path.endswith("/e_2"):
            return httpx.Response(200, json={})
        index = {"e_0": 0, "e_1": 1, "e_3": 2}[request.url.path.rsplit("/", 1)[1]]
        return httpx.Response(200, text=fixture["parts"][index])

    account = AccountService(CredentialStore(), transport=httpx.MockTransport(respond))
    provider = WereadProvider(
        Credentials(vid="reader", skey="session"), account.transport, tmp_path
    )
    app = App[None]()
    async with app.run_test(size=(100, 40)) as pilot:
        screen = ReaderScreen(provider, account, Book("reader", "1", "书"), Chapter("2", "章"))
        await app.push_screen(screen)
        await pilot.pause()
        await asyncio.wait_for(app.workers.wait_for_complete(), 15)
        graphic = app.screen
        assert isinstance(graphic, GraphicsScreen)
        assert graphic.resources is not None and "Images/picture-key" in graphic.resources.paths
        assert isinstance(graphic.picture.image, Path)
        with PillowImage.open(graphic.picture.image) as page:
            rgb = page.convert("RGB")
            pixels = rgb.tobytes()
            rgb.close()
            assert any(
                red > 200 and green < 80 and blue < 80
                for red, green, blue in zip(pixels[0::3], pixels[1::3], pixels[2::3], strict=True)
            )
        await pilot.press("escape")
        assert graphic.picture.image is None


async def test_three_chapter_navigation_cancels_previous_images(tmp_path: Path) -> None:
    """tmp_path 隔离缓存；图片仍在下载时切章，旧图不得回写新章节。"""
    plain = sample()
    illustrated = json.loads(
        (Path(__file__).parents[1] / "fixtures/illustrated-chapter.json").read_text()
    )
    chapters = [Chapter(str(uid), f"第 {uid} 章") for uid in (2, 3, 4)]
    encoded_ids = {encode_id(chapter.uid): chapter.uid for chapter in chapters}
    pending, cancelled = asyncio.Event(), asyncio.Event()

    async def respond(request: httpx.Request) -> httpx.Response:
        """按 request 模拟首章慢图片与后两章正常正文。"""
        if request.url.host == "res.weread.qq.com":
            pending.set()
            try:
                await asyncio.Future[None]()
            finally:
                cancelled.set()
            raise AssertionError("旧图片请求应被取消")
        if request.method == "GET":
            uid = encoded_ids[request.url.path.rsplit("k", 1)[1]]
            state = {
                "reader": {
                    "psvts": "state",
                    "bookInfo": {"bookId": "1"},
                    "currentChapter": {"chapterUid": uid},
                }
            }
            return httpx.Response(
                200, text=f"<script>window.__INITIAL_STATE__={json.dumps(state)};</script>"
            )
        if request.url.path == "/web/book/chapterInfos":
            return httpx.Response(
                200,
                json=[
                    {
                        "bookId": "1",
                        "updated": [
                            {"chapterUid": 2, "tar": "https://res.weread.qq.com/slow-image"},
                        ],
                    }
                ],
            )
        if request.url.path.endswith("/e_2"):
            return httpx.Response(200, json={})
        uid = encoded_ids[json.loads(request.content)["c"]]
        fixture = illustrated if uid == "2" else plain
        if request.url.path.endswith("/e_2"):
            return httpx.Response(200, json={})
        index = {"e_0": 0, "e_1": 1, "e_3": 2}[request.url.path.rsplit("/", 1)[1]]
        return httpx.Response(200, text=fixture["parts"][index])

    account = AccountService(CredentialStore(), transport=httpx.MockTransport(respond))
    provider = WereadProvider(
        Credentials(vid="reader", skey="session"), account.transport, tmp_path
    )
    app = App[None]()
    async with app.run_test(size=(100, 40)) as pilot:
        screen = ReaderScreen(provider, account, Book("reader", "1", "书"), chapters[0], chapters)
        await app.push_screen(screen)
        await asyncio.wait_for(pending.wait(), timeout=2)
        old_graphic = app.screen
        assert isinstance(old_graphic, GraphicsScreen)
        await pilot.press("t")
        assert not app.screen.query("#toc-chapters")
        await pilot.press("]")
        await asyncio.wait_for(cancelled.wait(), timeout=3)
        await pilot.pause()
        await asyncio.wait_for(app.workers.wait_for_complete(), timeout=15)
        assert screen.document is not None and screen.document.chapter.uid == "3"
        graphic = app.screen
        assert isinstance(graphic, GraphicsScreen) and graphic.picture.image is not None
        assert old_graphic.picture.image is None and not old_graphic.session.directory.exists()
        await pilot.press("]")
        await pilot.pause()
        await asyncio.wait_for(app.workers.wait_for_complete(), timeout=15)
        assert screen.document is not None and screen.document.chapter.uid == "4"
