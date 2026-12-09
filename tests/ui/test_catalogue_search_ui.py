"""验证目录弹窗 Vim 导航、顶部防抖忽略大小写搜索、按键隔离与选章跳转。"""

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
from textual.app import App
from textual.pilot import Pilot
from textual.widgets import Label, ListView, Static
from textual_image.renderable.tgp import Image as TGPRenderable

from weread_cli.account.account import AccountService
from weread_cli.account.credentials import Credentials, CredentialStore
from weread_cli.core.models import Chapter
from weread_cli.storage.progress import ProgressStore
from weread_cli.terminal import terminal
from weread_cli.ui.app import WereadApp
from weread_cli.ui.catalogue import CatalogueScreen
from weread_cli.ui.graphics_screen import GraphicsScreen
from weread_cli.ui.search import SearchBar
from weread_cli.weread.chapter_protocol import encode_id


async def _wait_for_page(app: WereadApp, pilot: Pilot[None]) -> GraphicsScreen:
    """等待 app 与 pilot 展示完成排版的图形书页。"""

    async def ready() -> GraphicsScreen:
        """轮询直至图形页图片就绪且不在重排。"""
        while True:
            screen = app.screen
            if (
                isinstance(screen, GraphicsScreen)
                and screen.picture.image is not None
                and not screen.rendering
            ):
                return screen
            await pilot.pause(0.02)

    return await asyncio.wait_for(ready(), 15)


@asynccontextmanager
async def _reading_app(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[tuple[WereadApp, Pilot[None], ProgressStore]]:
    """使用 tmp_path 与 monkeypatch 隔离环境，构造可打开图形页与目录的完整阅读应用。"""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(terminal, "Image", TGPRenderable)
    fixture = json.loads((Path(__file__).parents[1] / "fixtures/chapter.json").read_text())
    uids = {encode_id(str(uid)): uid for uid in (2, 3, 4)}

    async def respond(request: httpx.Request) -> httpx.Response:
        """按 request 返回最小只读书架、目录与章节样本。"""
        path = request.url.path
        if path == "/api/userInfo":
            return httpx.Response(200, json={})
        if path.startswith("/web/reader/"):
            uid = uids[path.rsplit("k", 1)[1]]
            return httpx.Response(
                200,
                text="window.__INITIAL_STATE__="
                + json.dumps(
                    {
                        "reader": {
                            "psvts": "state",
                            "bookInfo": {"bookId": "1"},
                            "currentChapter": {"chapterUid": uid},
                        }
                    }
                ),
            )
        if path.startswith("/web/book/chapter/"):
            name = path.rsplit("/", 1)[1]
            if name == "e_2":
                return httpx.Response(200, json={})
            return httpx.Response(200, text=fixture["parts"][("e_0", "e_1", "e_3").index(name)])
        payload = json.loads(request.content)
        api = payload["api_name"]
        if api == "/shelf/sync":
            return httpx.Response(200, json={"books": [{"bookId": "1", "title": "图形阅读测试书"}]})
        if api == "/book/chapterinfo":
            return httpx.Response(
                200,
                json={
                    "chapters": [
                        {"chapterUid": 2, "title": "第一部分", "level": 1},
                        {"chapterUid": 3, "title": "Chapter Alpha", "level": 2},
                        {"chapterUid": 4, "title": "尾声", "level": 1},
                    ]
                },
            )
        if api == "/book/getprogress":
            return httpx.Response(200, json={"bookId": "1", "book": {}})
        return httpx.Response(200, json={})

    credentials = CredentialStore()
    credentials.save(Credentials(vid="reader", skey="session", api_key="wrk-test"))
    store = ProgressStore(tmp_path / "progress.sqlite3")
    app = WereadApp(AccountService(credentials, httpx.MockTransport(respond)), store)
    async with app.run_test(size=(100, 40)) as pilot:
        await pilot.pause()
        await pilot.press("enter")
        yield app, pilot, store


async def test_catalogue_vim_paging_half_paging_and_top_bottom_navigation() -> None:
    """目录弹窗列表支持 Ctrl+f/b、PageDown/Up、Ctrl+d/u、G/End、gg/Home 且单按 g 不吞后续键。"""
    chapters = [
        Chapter(f"c{index:02d}", f"第 {index:02d} 章", level=1 + (index % 3)) for index in range(35)
    ]
    app = App[None]()
    async with app.run_test(size=(80, 18)) as pilot:
        modal = CatalogueScreen(chapters, "c00")
        await app.push_screen(modal)
        await pilot.pause()
        toc = modal.query_one("#toc-chapters", ListView)
        assert toc.index == 0
        page_step = max(1, toc.size.height - 1)
        half_step = max(1, toc.size.height // 2)

        await pilot.press("ctrl+f")
        await pilot.pause()
        assert toc.index == page_step

        await pilot.press("ctrl+b")
        await pilot.pause()
        assert toc.index == 0

        await pilot.press("pagedown")
        await pilot.pause()
        assert toc.index == page_step

        await pilot.press("pageup")
        await pilot.pause()
        assert toc.index == 0

        await pilot.press("ctrl+d")
        await pilot.pause()
        assert toc.index == half_step

        await pilot.press("ctrl+u")
        await pilot.pause()
        assert toc.index == 0

        await pilot.press("G")
        await pilot.pause()
        assert toc.index == 34

        await pilot.press("g", "g")
        await pilot.pause()
        assert toc.index == 0

        await pilot.press("end")
        await pilot.pause()
        assert toc.index == 34

        await pilot.press("home")
        await pilot.pause()
        assert toc.index == 0

        await pilot.press("ctrl+d")
        await pilot.pause()
        mid_index = toc.index
        assert mid_index == half_step
        await pilot.press("g", "j")
        await pilot.pause()
        assert toc.index == mid_index + 1

        await pilot.press("g", "G")
        await pilot.pause()
        assert toc.index == 34


async def test_catalogue_debounced_case_insensitive_search_preserves_indentation_and_isolates_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """目录弹窗按 / 顶部展开防抖搜索，保留缩进、隔离 q/g//、展示空态并支持 Esc 恢复当前章。"""
    monkeypatch.setattr(SearchBar, "DEBOUNCE_SECONDS", 0.08)
    chapters = [
        Chapter("c1", "第一部分 Python 基础", level=1),
        Chapter("c2", "python 语法详解", level=2),
        Chapter("c3", "进阶 Asyncio", level=3),
        Chapter("c4", "尾声", level=1),
    ]
    dismissed: list[Chapter | None] = []
    app = App[None]()
    async with app.run_test(size=(80, 24)) as pilot:
        modal = CatalogueScreen(chapters, "c2")
        app.push_screen(modal, callback=dismissed.append)
        await pilot.pause()

        toc = modal.query_one("#toc-chapters", ListView)
        search = modal.query_one("#catalogue-search", SearchBar)
        empty = modal.query_one("#catalogue-empty", Static)
        title = modal.query("#catalogue-dialog > Static").first(Static)

        assert not search.active
        assert not empty.display
        assert toc.display and toc.index == 1

        # 按 / 在标题下方展开并聚焦搜索框
        await pilot.press("/")
        await pilot.pause()
        assert search.active
        assert search.has_focus_within
        assert search.region.y >= title.region.bottom

        # 输入混合大小写关键字：防抖前列表不变，防抖后忽略大小写过滤并保留层级缩进
        await pilot.press(*"pYtHoN")
        assert [str(label.content) for label in toc.query(Label)] == [
            "第一部分 Python 基础",
            "  python 语法详解",
            "    进阶 Asyncio",
            "尾声",
        ]
        await pilot.pause(SearchBar.DEBOUNCE_SECONDS + 0.03)
        assert [str(label.content) for label in toc.query(Label)] == [
            "第一部分 Python 基础",
            "  python 语法详解",
        ]
        assert toc.display and not empty.display

        # 搜索框获焦时录入 q、g、/ 不关闭弹窗，正常写入输入框
        search.value = ""
        await pilot.pause(SearchBar.DEBOUNCE_SECONDS + 0.03)
        await pilot.press("q", "g", "/")
        await pilot.pause(SearchBar.DEBOUNCE_SECONDS + 0.03)
        assert app.screen is modal
        assert not dismissed
        assert search.value == "qg/"

        # 无匹配结果时隐藏列表并展示空态提示
        assert not toc.display
        assert empty.display
        assert str(empty.content) == "未找到匹配的章节。"

        # 搜索展开时按 Esc：清空关闭搜索框、恢复完整目录并重新高亮当前章、焦点回到列表且不关闭弹窗
        await pilot.press("escape")
        await pilot.pause()
        assert app.screen is modal
        assert not dismissed
        assert not search.active
        assert search.value == ""
        assert toc.display and not empty.display
        assert app.focused is toc
        assert toc.index == 1
        assert [str(label.content) for label in toc.query(Label)] == [
            "第一部分 Python 基础",
            "  python 语法详解",
            "    进阶 Asyncio",
            "尾声",
        ]

        # 搜索关闭时按 q 取消目录并返回 None
        await pilot.press("q")
        await pilot.pause()
        assert dismissed == [None]


async def test_catalogue_search_enter_and_down_jump_to_filtered_chapter_and_escape_preserves_position(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """阅读中搜索目录：Esc 取消不改变阅读位置，↓/Enter 切回过滤列表后回车跳到目标章首。"""
    monkeypatch.setattr(SearchBar, "DEBOUNCE_SECONDS", 0.08)
    async with _reading_app(tmp_path, monkeypatch) as (app, pilot, store):
        screen = await _wait_for_page(app, pilot)
        previous = store.load("reader", "1")
        picture = screen.picture.image

        # 打开目录后搜索并连续两次 Esc：先退出搜索再取消目录，原书页与进度不变
        await pilot.press("t")
        await pilot.pause()
        first_modal = app.screen
        assert isinstance(first_modal, CatalogueScreen)
        search = first_modal.query_one("#catalogue-search", SearchBar)
        toc = first_modal.query_one("#toc-chapters", ListView)
        await pilot.press("/")
        await pilot.press(*"aLpHa")
        await pilot.pause(SearchBar.DEBOUNCE_SECONDS + 0.03)
        assert [str(label.content) for label in toc.query(Label)] == ["  Chapter Alpha"]

        await pilot.press("escape")
        await pilot.pause()
        assert first_modal.is_current
        assert not search.active
        assert toc.index == 0
        assert [str(label.content) for label in toc.query(Label)] == [
            "第一部分",
            "  Chapter Alpha",
            "尾声",
        ]

        await pilot.press("escape")
        await pilot.pause()
        assert app.screen is screen
        assert screen.picture.image == picture
        assert store.load("reader", "1") == previous

        # 再次打开目录：用 ↓ 立即冲刷防抖切回过滤列表，再用 / + Enter 验证 Enter 切回列表，最后回车跳到目标章首
        await pilot.press("t")
        await pilot.pause()
        second_modal = app.screen
        assert isinstance(second_modal, CatalogueScreen)
        search = second_modal.query_one("#catalogue-search", SearchBar)
        toc = second_modal.query_one("#toc-chapters", ListView)
        await pilot.press("/")
        await pilot.press(*"alpha")
        await pilot.press("down")
        await pilot.pause()
        assert app.focused is toc
        assert [str(label.content) for label in toc.query(Label)] == ["  Chapter Alpha"]

        await pilot.press("/")
        await pilot.pause()
        assert search.has_focus_within
        await pilot.press("enter")
        await pilot.pause()
        assert app.focused is toc

        await pilot.press("enter")
        changed = await _wait_for_page(app, pilot)
        assert changed.document.chapter.uid == "3" and changed.current_page == 0
        saved = store.load("reader", "1")
        assert saved is not None and saved.chapter_uid == "3"
