"""验证书架与目录弹窗共享的 Vim {count} 数字前缀跳转、超时复位、三层 Esc 与右下角按需 showcmd。"""

import json

import httpx
import pytest
from support.fake_timer import ManualTimerController
from textual.app import App
from textual.widgets import ListView, Static

from weread_cli.account.account import AccountService
from weread_cli.account.credentials import Credentials, CredentialStore
from weread_cli.core.models import Chapter
from weread_cli.ui.app import WereadApp
from weread_cli.ui.catalogue import CatalogueScreen
from weread_cli.ui.keybindings import build_help_sections
from weread_cli.ui.library import LibraryScreen
from weread_cli.ui.navigation import NavigationList
from weread_cli.ui.search import SearchBar


def _books_app(count: int = 40, *, debug_mode: bool = False) -> WereadApp:
    books = [
        {"bookId": f"b{index}", "title": f"测试书籍 {index:02d}", "readUpdateTime": 1000 - index}
        for index in range(1, count + 1)
    ]

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/userInfo":
            return httpx.Response(200, json={})
        data = json.loads(request.content)
        if data["api_name"] == "/shelf/sync":
            return httpx.Response(200, json={"books": books})
        return httpx.Response(200, json={})

    store = CredentialStore()
    store.save(Credentials(vid="reader", skey="session", api_key="wrk-test"))
    return WereadApp(
        AccountService(store, httpx.MockTransport(respond)),
        debug_mode=debug_mode,
    )


async def test_bookshelf_count_relative_absolute_and_page_jumps() -> None:
    """书架支持 {count}j/k/↓/↑、{count}G/{count}gg 1-based 直达、越界钳制与倍数翻页。"""
    app = _books_app(40)
    async with app.run_test(size=(80, 12)) as pilot:
        await pilot.pause()
        library = app.screen
        assert isinstance(library, LibraryScreen)
        shelf = library.query_one("#books", ListView)
        assert shelf.index == 0

        # 5j -> 索引 5；3k -> 索引 2；4down -> 索引 6；2up -> 索引 4。
        await pilot.press("5", "j")
        assert shelf.index == 5
        await pilot.press("3", "k")
        assert shelf.index == 2
        await pilot.press("4", "down")
        assert shelf.index == 6
        await pilot.press("2", "up")
        assert shelf.index == 4

        # 12G -> 1-based 第 12 项（索引 11）；3gg -> 第 3 项（索引 2）。
        await pilot.press("1", "2", "G")
        assert shelf.index == 11
        await pilot.press("3", "g", "g")
        assert shelf.index == 2

        # 越界钳制：999G -> 末项 39；999k -> 首项 0。
        await pilot.press("9", "9", "9", "G")
        assert shelf.index == 39
        await pilot.press("9", "9", "9", "k")
        assert shelf.index == 0

        # 无前缀 G/gg/End/Home 保持原语义。
        await pilot.press("G")
        assert shelf.index == 39
        await pilot.press("g", "g")
        assert shelf.index == 0
        await pilot.press("end")
        assert shelf.index == 39
        await pilot.press("home")
        assert shelf.index == 0

        # 倍数半页与整页翻页。
        half_step = max(1, shelf.size.height // 2)
        await pilot.press("2", "ctrl+d")
        assert shelf.index == min(39, 2 * half_step)
        await pilot.press("2", "ctrl+u")
        assert shelf.index == 0

        page_step = max(1, shelf.size.height - 1)
        await pilot.press("2", "ctrl+f")
        assert shelf.index == min(39, 2 * page_step)
        await pilot.press("2", "ctrl+b")
        assert shelf.index == 0


async def test_leading_zero_digit_cap_non_motion_pass_through_and_deterministic_timeouts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """首位 0 不启计数、最多 4 位数字、非动作键清前缀不吞键、2.0s/0.6s 超时确定性复位。"""
    controller = ManualTimerController()
    monkeypatch.setattr(NavigationList, "set_timer", controller.schedule)

    app = _books_app(30)
    async with app.run_test(size=(80, 12)) as pilot:
        await pilot.pause()
        library = app.screen
        assert isinstance(library, LibraryScreen)
        shelf = library.query_one("#books", ListView)
        hint = library.query_one("#command-hint", Static)
        assert hint.display is False

        # 首位 0 不启动计数，随后 j 仍只移动 1 行。
        await pilot.press("0")
        await pilot.pause()
        assert hint.display is False
        await pilot.press("j")
        assert shelf.index == 1

        # 中间或末尾 0 正常累计：10j 从 1 跳至 11。
        await pilot.press("1", "0")
        await pilot.pause()
        assert hint.display is True
        assert str(hint.content) == "10"
        assert controller.pending[-1].delay == pytest.approx(2.0)
        await pilot.press("j")
        await pilot.pause()
        assert shelf.index == 11
        assert hint.display is False
        assert controller.pending == []

        # 连续超过 4 位数字截断至 4 位且不漏键。
        for ch in "12345":
            await pilot.press(ch)
        await pilot.pause()
        assert str(hint.content) == "1234"

        # 2.0s 计数超时复位。
        await controller.flush(pilot)
        assert hint.display is False
        await pilot.press("j")
        assert shelf.index == 12

        # {count}g 使用 0.6s 窗口且显示 "5g"，超时后全量复位。
        await pilot.press("5", "g")
        await pilot.pause()
        assert hint.display is True
        assert str(hint.content) == "5g"
        assert controller.pending[-1].delay == pytest.approx(0.6)
        await controller.flush(pilot)
        assert hint.display is False

        # 挂起数字后直接按非动作键 /，自动清前缀并立即展开搜索框不吞键。
        await pilot.press("7")
        await pilot.pause()
        assert hint.display is True
        await pilot.press("slash")
        await pilot.pause()
        assert hint.display is False
        assert library.query_one("#library-search", SearchBar).active is True


async def test_three_level_esc_priority_and_debug_showcmd_avoidance() -> None:
    """书架 Esc 严格三层优先级：取消前缀 -> 关闭搜索 -> 退出；--debug 下 showcmd 避让底栏。"""
    app = _books_app(20, debug_mode=True)
    async with app.run_test(size=(80, 14)) as pilot:
        await pilot.pause()
        library = app.screen
        assert isinstance(library, LibraryScreen)
        hint = library.query_one("#command-hint", Static)
        status = library.query_one("#library-status", Static)
        assert status.display is True
        assert hint.display is False

        # 展开搜索并回车切回列表，使搜索栏保持 active 且列表获焦。
        await pilot.press("slash")
        for ch in "测试":
            await pilot.press(ch)
        await pilot.press("enter")
        await pilot.pause()
        assert library.query_one("#library-search", SearchBar).active is True

        # 输入数字前缀，确认 showcmd 位于右下角且在底栏上方（不遮挡 #library-status）。
        await pilot.press("1", "2")
        await pilot.pause()
        assert hint.display is True
        assert str(hint.content) == "12"
        assert hint.region.y < status.region.y
        assert hint.region.right == library.size.width

        # 第 1 次 Esc：仅取消挂起前缀，搜索框保持打开且应用不退出。
        await pilot.press("escape")
        await pilot.pause()
        assert hint.display is False
        assert library.query_one("#library-search", SearchBar).active is True
        assert app.is_running

        # 第 2 次 Esc：清空并关闭搜索框，应用不退出。
        await pilot.press("escape")
        await pilot.pause()
        assert library.query_one("#library-search", SearchBar).active is False
        assert app.is_running

        # 第 3 次 Esc：退出应用。
        await pilot.press("escape")
        await pilot.pause()
        assert not app.is_running


async def test_catalogue_shares_count_jumps_showcmd_esc_priority_without_line_numbers() -> None:
    """目录弹窗共享 {count} 跳转、按需 showcmd 与三层 Esc，且不显示行号列。"""
    chapters = [Chapter(f"c{i}", f"第 {i} 章", level=1 if i % 2 else 2) for i in range(1, 25)]
    dismissed: list[Chapter | None] = []

    class _HostApp(App[None]):
        debug_mode = True

        def on_mount(self) -> None:
            self.push_screen(CatalogueScreen(chapters, "c1"), dismissed.append)

    app = _HostApp()
    async with app.run_test(size=(80, 20)) as pilot:
        await pilot.pause()
        screen = app.screen
        assert isinstance(screen, CatalogueScreen)
        toc = screen.query_one("#toc-chapters", ListView)
        hint = screen.query_one("#command-hint", Static)
        assert not screen.query(".book-lineno")
        assert hint.display is False

        # 5j -> 索引 5；12G -> 第 12 章（索引 11）。
        await pilot.press("5", "j")
        assert toc.index == 5
        await pilot.press("1", "2", "G")
        assert toc.index == 11

        # 展开搜索后切回目录列表，输入前缀验证三层 Esc。
        await pilot.press("slash")
        await pilot.press("enter")
        await pilot.pause()
        await pilot.press("4")
        await pilot.pause()
        assert hint.display is True
        assert str(hint.content) == "4"
        assert hint.region.y == screen.size.height - 2
        assert hint.region.right == screen.size.width

        await pilot.press("escape")
        await pilot.pause()
        assert hint.display is False
        assert screen.query_one("#catalogue-search", SearchBar).active is True
        assert dismissed == []

        await pilot.press("escape")
        await pilot.pause()
        assert screen.query_one("#catalogue-search", SearchBar).active is False
        assert dismissed == []

        await pilot.press("escape")
        await pilot.pause()
        assert dismissed == [None]


def test_help_sections_reflect_shift_r_count_navigation_and_esc_priority() -> None:
    """帮助弹窗单一数据源在书架模块展示 R/r，并在通用模块展示数字前缀与 Esc 三层取消说明。"""
    sections = {section.module_id: section for section in build_help_sections()}
    library_keys = {entry.key: entry.description for entry in sections["library"].entries}
    assert library_keys["R"] == "打开上次阅读的书"
    assert library_keys["r"] == "刷新书架"

    global_entries = {entry.key: entry.description for entry in sections["global"].entries}
    assert any("数字" in key or "数字" in desc for key, desc in global_entries.items())
    assert "前缀" in global_entries["Esc"]
