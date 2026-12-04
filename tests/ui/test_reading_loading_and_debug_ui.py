"""验证启动恢复、切章零空屏、图形页加载态替代浮层及底部调试栏。"""

import asyncio
import json
from pathlib import Path

import httpx
import pytest
from textual.widgets import Static
from textual_image._terminal import CellSize, get_cell_size
from textual_image.renderable.tgp import Image as TGPRenderable

from weread_cli.account.account import AccountService
from weread_cli.account.credentials import Credentials, CredentialStore
from weread_cli.core.models import Book, Chapter, ChapterDocument
from weread_cli.terminal import terminal
from weread_cli.terminal.terminal import TerminalCapabilities
from weread_cli.ui.app import WereadApp
from weread_cli.ui.graphics_screen import GraphicsScreen
from weread_cli.ui.library import LibraryScreen
from weread_cli.ui.loading import LoadingState
from weread_cli.ui.reader import ReaderScreen
from weread_cli.weread.chapter_protocol import encode_id
from weread_cli.weread.provider import WereadProvider


def _build_reading_app(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    chapters: list[dict[str, object]],
    debug_mode: bool,
) -> WereadApp:
    """构造隔离缓存与图形终端能力的测试应用，chapters 指定目录样本，debug_mode 控制调试栏。"""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(terminal, "Image", TGPRenderable)
    monkeypatch.setattr(get_cell_size, "_result", CellSize(8, 16), raising=False)
    fixture = json.loads((Path(__file__).parents[1] / "fixtures/chapter.json").read_text())
    uids = {encode_id(str(item["chapterUid"])): item["chapterUid"] for item in chapters}

    def respond(request: httpx.Request) -> httpx.Response:
        """按 request 返回测试账号、书架、目录与章节正文。"""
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
            return (
                httpx.Response(200, json={})
                if name == "e_2"
                else httpx.Response(200, text=fixture["parts"][("e_0", "e_1", "e_3").index(name)])
            )
        api = json.loads(request.content)["api_name"]
        if api == "/shelf/sync":
            return httpx.Response(200, json={"books": [{"bookId": "1", "title": "测试书"}]})
        if api == "/book/chapterinfo":
            return httpx.Response(200, json={"chapters": chapters})
        return httpx.Response(200, json={})

    store = CredentialStore()
    store.warning = ""
    store.save(Credentials(vid="reader", skey="session", api_key="wrk-test"))
    return WereadApp(AccountService(store, httpx.MockTransport(respond)), debug_mode=debug_mode)


async def test_app_restore_shows_centered_loading_without_top_right_toast() -> None:
    """启动恢复登录期间居中显示 loading，不弹右上角恢复中/已恢复卡片。"""
    started = asyncio.Event()
    release = asyncio.Event()

    async def respond(request: httpx.Request) -> httpx.Response:
        """按 request 挂起网页验证，完成后返回空书架。"""
        if request.url.path == "/api/userInfo":
            started.set()
            await release.wait()
            return httpx.Response(200, json={})
        return httpx.Response(200, json={"books": []})

    store = CredentialStore()
    store.warning = ""
    store.save(Credentials(vid="reader", skey="session", api_key="wrk-test"))
    app = WereadApp(AccountService(store, httpx.MockTransport(respond)), debug_mode=False)
    async with app.run_test(size=(80, 30)) as pilot:
        await asyncio.wait_for(started.wait(), timeout=2)
        await pilot.pause()
        loading = app.query_one("#app-loading", LoadingState)
        assert loading.display
        assert "正在恢复登录" in str(loading.query_one(".loading-label", Static).content)
        assert not app.query_one("#account-status").display
        assert not any(
            "正在恢复登录" in str(w.content)
            for w in app.screen.query("MessageHost Static").results(Static)
        )

        release.set()
        await pilot.pause()
        await asyncio.wait_for(app.workers.wait_for_complete(), timeout=5)
        assert isinstance(app.screen, LibraryScreen)
        assert not any(
            "登录状态已恢复" in str(w.content)
            for w in app.screen.query("MessageHost Static").results(Static)
        )


async def test_chapter_switch_shows_loading_immediately_while_fetching_uncached_chapter(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """切上下章加载未缓存目标章节时立刻展示居中『正在切换章节…』，无空屏等待。"""
    monkeypatch.setattr(ReaderScreen, "PREFETCH_DELAY_SECONDS", 5.0)
    app = _build_reading_app(
        tmp_path,
        monkeypatch,
        chapters=[{"chapterUid": 2, "title": "第一章"}, {"chapterUid": 3, "title": "第二章"}],
        debug_mode=False,
    )
    async with app.run_test(size=(100, 40)) as pilot:
        await pilot.pause()
        await pilot.press("enter")
        async with asyncio.timeout(15):
            while not (
                isinstance(app.screen, GraphicsScreen)
                and not app.screen.rendering
                and app.screen.picture.image is not None
            ):
                await pilot.pause(0.02)
        reader = next(screen for screen in app.screen_stack if isinstance(screen, ReaderScreen))
        entered = asyncio.Event()
        release = asyncio.Event()
        original_get_chapter = reader.provider.get_chapter

        async def slow_get_chapter(
            book: Book, chapter: Chapter, *, prefer_cache: bool = False
        ) -> ChapterDocument:
            """阻塞目标章正文拉取以验证切章首帧即显示 loading。"""
            if chapter.uid == "3":
                entered.set()
                await release.wait()
            return await original_get_chapter(book, chapter, prefer_cache=prefer_cache)

        monkeypatch.setattr(reader.provider, "get_chapter", slow_get_chapter)
        try:
            await pilot.press("]")
            await asyncio.wait_for(entered.wait(), timeout=3)
            await pilot.pause()
            assert app.screen_stack[-1] is reader
            loading = reader.query_one("#reader-loading", LoadingState)
            assert loading.display
            assert "正在切换章节" in str(loading.query_one(".loading-label", Static).content)
        finally:
            release.set()
        async with asyncio.timeout(15):
            while not (
                isinstance(app.screen, GraphicsScreen)
                and app.screen.document.chapter.uid == "3"
                and not app.screen.rendering
            ):
                await pilot.pause(0.02)


async def test_graphics_loading_replaces_toasts_and_docks_debug_bar_at_bottom(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """首次排版与重排均显示居中 loading 且不弹『正在排版…』/『书页已显示』，--debug 停靠底部。"""
    from weread_cli.weread.resources import ImageResources

    first_render_entered = asyncio.Event()
    first_render_release = asyncio.Event()
    original_get_images = WereadProvider.get_images

    async def gated_get_images(self: WereadProvider, document: ChapterDocument) -> ImageResources:
        """首次渲染时暂停图片资源拉取，以验证『正在加载书页…』加载态。"""
        if not first_render_entered.is_set():
            first_render_entered.set()
            await first_render_release.wait()
        return await original_get_images(self, document)

    monkeypatch.setattr(WereadProvider, "get_images", gated_get_images)
    app = _build_reading_app(
        tmp_path,
        monkeypatch,
        chapters=[{"chapterUid": 2, "title": "正文测试章"}],
        debug_mode=True,
    )
    async with app.run_test(size=(100, 40)) as pilot:
        await pilot.pause()
        await pilot.press("enter")
        try:
            await asyncio.wait_for(first_render_entered.wait(), timeout=5)
            await pilot.pause()
            assert isinstance(app.screen, GraphicsScreen)
            loading = app.screen.query_one("#graphics-loading", LoadingState)
            assert loading.display
            assert "正在加载书页" in str(loading.query_one(".loading-label", Static).content)
            initial_messages = [
                str(w.content) for w in app.screen.query("MessageHost Static").results(Static)
            ]
            assert not any("正在排版" in text for text in initial_messages)
        finally:
            first_render_release.set()

        async with asyncio.timeout(15):
            while not (
                isinstance(app.screen, GraphicsScreen)
                and not app.screen.rendering
                and app.screen.picture.image is not None
            ):
                await pilot.pause(0.02)
        screen = app.screen
        assert isinstance(screen, GraphicsScreen)
        loading = screen.query_one("#graphics-loading", LoadingState)
        assert not loading.display
        assert screen.pages.content_size.width > 0 and screen.pages.content_size.height > 0
        messages = [str(w.content) for w in screen.query("MessageHost Static").results(Static)]
        assert not any("正在排版" in text or "书页已显示" in text for text in messages)

        top_status = str(screen.query_one("#graphics-status", Static).content)
        assert "正文测试章" in top_status and "第 " in top_status and "有效" not in top_status
        debug_bar = screen.query_one("#debug-status", Static)
        assert debug_bar.display
        assert debug_bar.region.bottom == 40
        assert "有效 " in str(debug_bar.content)

        # 触发重排：立刻展示居中『正在重新排版…』且不弹右上角『正在排版…』
        screen.action_font(0.1)
        await pilot.pause()
        assert loading.display
        assert "正在重新排版" in str(loading.query_one(".loading-label", Static).content)
        assert screen.get_widget_at(50, 20)[0] in (loading, *loading.walk_children())
        reflow_messages = [
            str(w.content) for w in screen.query("MessageHost Static").results(Static)
        ]
        assert not any("正在排版" in text for text in reflow_messages)

        await asyncio.wait_for(app.workers.wait_for_complete(), timeout=15)
        await pilot.pause()
        assert not loading.display
        assert screen.get_widget_at(50, 20)[0] is not loading
        done_messages = [str(w.content) for w in screen.query("MessageHost Static").results(Static)]
        assert not any("书页已显示" in text for text in done_messages)


async def test_graphics_update_status_is_safe_when_unmounted_or_closing(tmp_path: Path) -> None:
    """卸载瞬间或未挂载时调用 update_status 不应抛出 NoMatches。"""
    provider = WereadProvider(
        Credentials(vid="reader", skey="session"),
        httpx.MockTransport(lambda r: httpx.Response(200, json={})),
        tmp_path,
    )
    document = ChapterDocument(Book("reader", "1", "书"), Chapter("2", "章"), "正文", "txt")
    screen = GraphicsScreen(provider, document, TerminalCapabilities(8, 16, True))
    screen.update_status()
    screen.closing = True
    screen.update_status()


async def test_debug_bar_uses_cached_time_summary_without_per_second_sqlite_scans(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--debug 调试栏每秒刷新只读内存缓存汇总，不扫 SQLite；初始化恢复、检查点与同步结算均及时更新。"""
    import sqlite3
    from dataclasses import replace

    from test_decoupled_reader_sync_ui import (
        MultiChapterSyncServer,
        _attach_clock,
        wait_for_chapter,
    )

    from weread_cli.storage.progress import ProgressStore
    from weread_cli.storage.reading_time import TimeInterval

    class DebugSyncServer(MultiChapterSyncServer):
        """在真实写回端点上支持注入写回中断（使区间落入待确认 unknown）。"""

        drop_read = False

        async def respond(self, request: httpx.Request) -> httpx.Response:
            """drop_read 为真时在 /web/book/read 抛出网络断开，验证待确认时长即时刷新。"""
            if request.url.path == "/web/book/read" and self.drop_read:
                raise httpx.ReadTimeout("timeout-after-intent", request=request)
            return await super().respond(request)

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(terminal, "Image", TGPRenderable)
    monkeypatch.setattr(get_cell_size, "_result", CellSize(8, 16), raising=False)
    monkeypatch.setattr(ReaderScreen, "PREFETCH_DELAY_SECONDS", 5.0)

    store = ProgressStore(tmp_path / "progress.sqlite3")
    # 预置历史 local/unknown 以及待开书恢复的旧会话 current(5s -> local) 与 intent(3s -> unknown)。
    store.time_checkpoints(
        "old-session",
        [
            TimeInterval("iv-local", "reader", "1", "2", 12.0, "", "local"),
            TimeInterval("iv-unknown", "reader", "1", "2", 7.0, "", "unknown"),
            TimeInterval("iv-old-current", "reader", "1", "2", 5.0, "", "current"),
            TimeInterval("iv-old-intent", "reader", "1", "2", 3.0, "", "intent"),
        ],
    )

    server = DebugSyncServer()
    credentials = CredentialStore()
    credentials.save(Credentials(vid="reader", skey="session", api_key="key"))
    app = WereadApp(
        AccountService(credentials, httpx.MockTransport(server.respond)),
        store,
        debug_mode=True,
    )
    async with app.run_test(size=(100, 40)) as pilot:
        await pilot.pause()
        await pilot.press("enter")
        page = await wait_for_chapter(app, pilot, "2")
        reader = next(screen for screen in app.screen_stack if isinstance(screen, ReaderScreen))
        debug_bar = page.query_one("#debug-status", Static)

        # 1. 开书初始化与恢复后，调试栏即显示准确汇总（local=12+5=17, unknown=7+3=10）。
        assert "本地保留 17秒 · 待确认 10秒" in str(debug_bar.content)

        # 2. 每秒刷新 4 次（未到 5 秒检查点）：仅更新有效秒数，绝不打开 SQLite 扫描时长表。
        now = _attach_clock(reader, page, 100.0)
        reader.time_saved_at = 100.0
        intervals_calls = 0
        connect_calls = 0
        original_time_intervals = store.time_intervals
        original_connect = sqlite3.connect

        def counted_time_intervals(account: str, book: str) -> list[TimeInterval]:
            """统计对 time_intervals 的扫描次数。"""
            nonlocal intervals_calls
            intervals_calls += 1
            return original_time_intervals(account, book)

        def counted_connect(database: str | Path, timeout: float = 5.0) -> sqlite3.Connection:
            """统计 sqlite3.connect 打开次数。"""
            nonlocal connect_calls
            connect_calls += 1
            return original_connect(database, timeout=timeout)

        monkeypatch.setattr(store, "time_intervals", counted_time_intervals)
        monkeypatch.setattr(sqlite3, "connect", counted_connect)

        for expected in (1, 2, 3, 4):
            now[0] += 1.0
            reader.tick_reading_time()
            assert f"有效 {expected}秒 · 本地保留 17秒 · 待确认 10秒" in str(debug_bar.content)
        assert intervals_calls == 0
        assert connect_calls == 0

        # 3. 切入离线阅读并在满 5 秒检查点落盘后，内存汇总即时刷新本地保留时长（17 + 6 = 23）。
        assert reader.document is not None
        online_doc = reader.document
        reader.document = replace(online_doc, from_cache=True)
        now[0] += 6.0
        reader.tick_reading_time()
        assert "有效 10秒 · 本地保留 23秒 · 待确认 10秒" in str(debug_bar.content)

        # 4. 切回在线阅读：先触发发送前失败滚回（不增加 local/unknown），再触发手动写回超时落入待确认（+60 -> 70）。
        reader.document = online_doc
        now[0] += 30.0
        reader.reading_clock.activity()
        now[0] += 26.0
        server.fail_sync_presend = True
        await reader.settle_current_time()
        assert "本地保留 23秒 · 待确认 10秒" in str(debug_bar.content)

        server.fail_sync_presend = False
        server.drop_read = True
        reader.retry_sync()
        await asyncio.wait_for(app.workers.wait_for_complete(), 10)
        assert "本地保留 23秒 · 待确认 70秒" in str(debug_bar.content)

        # 5. 离书前本地冻结新产生的 3 秒余量 -> 汇总即时刷新本地保留时长（23 + 3 = 26）。
        now[0] += 3.0
        reader.close_time_interval(local_only=True)
        assert "本地保留 26秒 · 待确认 70秒" in reader.reading_time_status()


async def test_debug_bar_reports_unreadable_under_sqlite_lock_and_recovers_after_unlock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """本地存储遇锁冲突时调试栏显示本地记录暂不可读，解锁后下次刷新自动恢复准确秒数。"""
    import sqlite3

    from test_decoupled_reader_sync_ui import (
        MultiChapterSyncServer,
        _attach_clock,
        wait_for_chapter,
    )

    from weread_cli.storage.progress import ProgressStore
    from weread_cli.storage.reading_time import TimeInterval

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(terminal, "Image", TGPRenderable)
    monkeypatch.setattr(get_cell_size, "_result", CellSize(8, 16), raising=False)
    monkeypatch.setattr(ReaderScreen, "PREFETCH_DELAY_SECONDS", 5.0)

    store = ProgressStore(tmp_path / "progress.sqlite3")
    store.time_checkpoints(
        "old-session",
        [
            TimeInterval("iv-local", "reader", "1", "2", 15.0, "", "local"),
            TimeInterval("iv-unknown", "reader", "1", "2", 4.0, "", "unknown"),
        ],
    )
    server = MultiChapterSyncServer()
    credentials = CredentialStore()
    credentials.save(Credentials(vid="reader", skey="session", api_key="key"))
    app = WereadApp(
        AccountService(credentials, httpx.MockTransport(server.respond)),
        store,
        debug_mode=True,
    )
    async with app.run_test(size=(100, 40)) as pilot:
        await pilot.pause()
        await pilot.press("enter")
        page = await wait_for_chapter(app, pilot, "2")
        reader = next(screen for screen in app.screen_stack if isinstance(screen, ReaderScreen))
        debug_bar = page.query_one("#debug-status", Static)
        assert "本地保留 15秒 · 待确认 4秒" in str(debug_bar.content)

        now = _attach_clock(reader, page, 100.0)
        reader.time_saved_at = 100.0

        # 外部独占锁期间触发检查点落盘 -> 调试栏切换为“本地记录暂不可读”且不崩溃。
        writer = sqlite3.connect(store.path)
        writer.execute("BEGIN EXCLUSIVE")
        try:
            now[0] += 5.0
            reader.tick_reading_time()
            assert "有效 5秒 · 本地记录暂不可读" in str(debug_bar.content)
            now[0] += 1.0
            reader.reading_clock.advance()
            assert "有效 6秒 · 本地记录暂不可读" in reader.reading_time_status()
        finally:
            writer.rollback()
            writer.close()

        # 锁释放后下次刷新重试落盘并刷新汇总 -> 调试栏自动恢复准确秒数。
        reader.tick_reading_time()
        assert "本地记录暂不可读" not in str(debug_bar.content)
        assert "有效 6秒 · 本地保留 15秒 · 待确认 4秒" in str(debug_bar.content)

        # 锁期间本地冻结产生的新本地保留区间，解锁后补写同样恢复为准确累计（15 + 6 = 21）。
        writer = sqlite3.connect(store.path)
        writer.execute("BEGIN EXCLUSIVE")
        try:
            assert reader.close_time_interval(local_only=True) is None
            assert "本地记录暂不可读" in str(debug_bar.content)
        finally:
            writer.rollback()
            writer.close()
        assert reader.flush_reading_time()
        assert "本地保留 21秒 · 待确认 4秒" in str(debug_bar.content)
