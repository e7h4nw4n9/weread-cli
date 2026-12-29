"""通过 Textual Pilot 与 FakeRenderWorker 验证自适应行宽、单栏居中、宽屏双页对开、缓存复用与双页注释交互。"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from support.fake_render_worker import FakeRenderWorker
from support.ui_harness import wait_for_render_settled, wait_until
from textual.app import App, ComposeResult
from textual.pilot import Pilot
from textual.widgets import Static
from textual_image.renderable.tgp import Image as TGPRenderable

from weread_cli.account.account import AccountService
from weread_cli.account.credentials import Credentials, CredentialStore
from weread_cli.core.config import ReaderConfig
from weread_cli.core.models import Book, Chapter, ChapterDocument
from weread_cli.reading.navigation import ChapterTarget
from weread_cli.rendering.session_render_cache import SessionRenderWorkspace
from weread_cli.storage.progress import ProgressStore
from weread_cli.terminal import terminal
from weread_cli.terminal.terminal import TerminalCapabilities
from weread_cli.ui.graphics_screen import (
    GraphicsRenderOptions,
    GraphicsScreen,
    GraphicsSessionOptions,
)
from weread_cli.ui.reader import ReaderScreen
from weread_cli.weread.resources import ImageResources


def _multi_page_html(paragraph_count: int = 18) -> str:
    """构造可稳定产生多页的章节 XHTML。"""
    paragraphs = [f"<p>第{index + 1}段：" + "汉" * 72 + "</p>" for index in range(paragraph_count)]
    return f"<html><body>{''.join(paragraphs)}</body></html>"


def _spread_annotations_html() -> str:
    """构造明确跨第 1 页（左页）、第 2 页（右页）与第 4 页（跳转落点）的注释测试章节。"""
    return (
        "<html><body>"
        '<p>左页正文<img alt="左页弹窗注释内容" class="qqreader-footnote" src="../Images/note.png"/>尾文。</p>'
        '<div style="page-break-before: always;"></div>'
        '<p>右页正文<a href="#target-end"><sup>[2]</sup></a>续文。</p>'
        '<div style="page-break-before: always;"></div>'
        "<p>第三页正文内容。</p>"
        '<div style="page-break-before: always;"></div>'
        '<p id="target-end">第四页目标注释正文。</p>'
        "</body></html>"
    )


class _StubProvider:
    """仅返回内存章节正文与空样式表的最小只读提供者。"""

    def __init__(self, cache_root: Path) -> None:
        self.cache_root = cache_root
        self.cache_root.mkdir(parents=True, exist_ok=True)

    async def get_images(self, _document: ChapterDocument) -> ImageResources:
        return ImageResources({}, [])

    async def get_stylesheet(self, _document: ChapterDocument, *, prefer_cache: bool = True) -> str:
        _ = prefer_cache
        return ""


class _ScreenHost(App[object]):
    """直接挂载单个 GraphicsScreen 的轻量宿主应用。"""

    def __init__(self, screen: GraphicsScreen) -> None:
        super().__init__()
        self._target_screen = screen
        self.dismissed: list[object] = []

    def compose(self) -> ComposeResult:
        return ()

    def on_mount(self) -> None:
        self.push_screen(self._target_screen, self.dismissed.append)


@asynccontextmanager
async def _mount_graphics(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    size: tuple[int, int],
    reader_config: ReaderConfig | None = None,
    html: str | None = None,
    landing: str = "start",
    with_workspace: bool = False,
    progress: ProgressStore | None = None,
) -> AsyncIterator[tuple[_ScreenHost, GraphicsScreen, Pilot[Any], FakeRenderWorker]]:
    """按指定终端网格 size、阅读配置与章节 HTML 启动图形书页测试会话。"""
    monkeypatch.setattr(terminal, "Image", TGPRenderable)
    caps = TerminalCapabilities(
        cell_width=10,
        cell_height=20,
        graphics=True,
        foreground="#d0d0d0",
        background="#1a1b26",
    )
    monkeypatch.setattr(
        "weread_cli.ui.graphics_screen.refresh_terminal_capabilities",
        lambda *_args, **_kwargs: caps,
    )
    book = Book("acc-1", "book-1", "测试书")
    chapters = [Chapter("1", "第一章"), Chapter("2", "第二章"), Chapter("3", "第三章")]
    document = ChapterDocument(book, chapters[1], html or _multi_page_html(), "xhtml")
    provider = _StubProvider(tmp_path / "cache" / "reading")
    worker = FakeRenderWorker()
    workspace = (
        SessionRenderWorkspace(tmp_path / "render-ws", worker=worker) if with_workspace else None
    )
    screen = GraphicsScreen(
        provider,  # type: ignore[arg-type]
        document,
        caps,
        session=GraphicsSessionOptions(
            progress=progress,
            chapters=chapters,
            landing="end" if landing == "end" else "start",
            reader_config=reader_config or ReaderConfig(),
        ),
        render=GraphicsRenderOptions(
            worker=worker if workspace is None else None,
            workspace=workspace,
            reflow_debounce=0.01,
            size_poll_interval=60.0,
        ),
    )
    host = _ScreenHost(screen)
    try:
        async with host.run_test(size=size) as pilot:
            await wait_for_render_settled(screen, pilot, require_frame=True)
            yield host, screen, pilot, worker
    finally:
        if workspace is not None:
            await workspace.close()


async def test_wide_screen_auto_spread_paging_status_and_chapter_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """宽屏 auto 模式自动进入双页对开并居中，按对开翻页、末页奇数留白，并在边界切章。"""
    # size=(200, 14), cell_width=10, line_width=36 -> page_cols=82, gutter=2, left_pad=17。
    async with _mount_graphics(tmp_path, monkeypatch, size=(200, 14)) as (
        host,
        screen,
        pilot,
        worker,
    ):
        assert screen.pages.page_columns == 2
        assert screen.pages.page_cols == 82
        assert screen.session.page_count >= 5
        # 奇数总页数才能验证章末单页留白；若非奇数则断言通用行为。
        left_image = screen.pages.images[0]
        right_image = screen.pages.images[1]
        assert left_image.styles.width is not None and left_image.styles.width.value == 82
        assert right_image.styles.width is not None and right_image.styles.width.value == 82
        assert left_image.styles.offset.x.value == 17
        assert right_image.styles.offset.x.value == 101
        assert left_image.styles.offset.y.value == 0
        assert right_image.styles.offset.y.value == 0

        status = str(screen.query_one("#graphics-status", Static).render())
        assert f"第 1-2/{screen.session.page_count} 页" in status

        # 翻到下一个对开（第 3-4 页）。
        await pilot.press("l")
        await wait_until(
            pilot,
            lambda: screen.current_page == 2 and not screen.rendering,
            description="翻到第 3-4 页对开",
        )
        assert screen.current_page == 2
        status_next = str(screen.query_one("#graphics-status", Static).render())
        assert f"第 3-4/{screen.session.page_count} 页" in status_next

        # 一直翻到末对开，验证最后再按一次 l 切向下一章。
        total_spreads = screen.pages.spread_count(screen.session.page_count)
        for spread_idx in range(2, total_spreads):
            expected_first = spread_idx * 2

            def _at_spread(target: int = expected_first) -> bool:
                """判断当前对开页码已落点至 target 且渲染完成。"""
                return screen.current_page == target and not screen.rendering

            await pilot.press("l")
            await wait_until(
                pilot,
                _at_spread,
                description=f"翻到第 {spread_idx + 1} 对开",
            )
        last_spread_first = (total_spreads - 1) * 2
        assert screen.current_page == last_spread_first
        last_status = str(screen.query_one("#graphics-status", Static).render())
        if screen.session.page_count % 2 == 1:
            assert f"第 {screen.session.page_count}/{screen.session.page_count} 页" in last_status
        else:
            assert (
                f"第 {last_spread_first + 1}-{screen.session.page_count}/{screen.session.page_count} 页"
                in last_status
            )

        await pilot.press("l")
        await wait_until(
            pilot,
            lambda: len(host.dismissed) == 1,
            description="末对开继续翻页切向下一章",
        )
        assert len(host.dismissed) == 1
        target = host.dismissed[0]
        assert isinstance(target, ChapterTarget)
        assert target.chapter.uid == "3"
        assert target.landing == "start"
        assert any(
            job.get("action") == "paginate" and job.get("width") == 820 for job in worker.jobs
        )


async def test_wide_screen_odd_last_spread_and_backward_landing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """奇数总页数（5 页）反向进入章末时落在末对开（第 5/5 页），右侧留白且向前翻返回第 3-4 页。"""
    odd_html = (
        "<html><body>"
        + '<div style="page-break-before: always;"></div>'.join(
            f"<p>第{index}页正文内容。</p>" for index in range(1, 6)
        )
        + "</body></html>"
    )
    async with _mount_graphics(
        tmp_path, monkeypatch, size=(200, 14), html=odd_html, landing="end"
    ) as (_host, screen, pilot, _worker):
        assert screen.pages.page_columns == 2
        assert screen.session.page_count == 5
        assert screen.current_page == 4
        assert set(
            screen.pages.visible_pages(screen.pages.displayed_row, screen.pages.page_rows, 5)
        ) == {4}
        assert screen.pages.images[4].styles.offset.x.value == 17
        assert "第 5/5 页" in str(screen.query_one("#graphics-status", Static).render())

        await pilot.press("h")
        await wait_until(
            pilot,
            lambda: screen.current_page == 2 and not screen.rendering,
            description="向前翻返回第 3-4 页对开",
        )
        assert screen.current_page == 2
        assert "第 3-4/5 页" in str(screen.query_one("#graphics-status", Static).render())


async def test_center_to_spread_resize_reuses_session_cache_and_keeps_anchor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """从中屏单栏居中拉宽为双页对开时直接复用会话渲染缓存，且保留精确阅读锚点与阅读时间。"""
    progress = ProgressStore(tmp_path / "progress.sqlite3")
    async with _mount_graphics(
        tmp_path,
        monkeypatch,
        size=(120, 14),
        with_workspace=True,
        progress=progress,
    ) as (_host, screen, pilot, worker):
        assert screen.pages.page_columns == 1
        assert screen.pages.page_cols == 82
        assert screen.pages.images[0].styles.offset.x.value == 19

        # 先翻到第 2 页（索引 1）记录阅读锚点与更新时间。
        await pilot.press("l")
        await wait_until(
            pilot,
            lambda: (
                screen.current_page == 1
                and not screen.rendering
                and progress.load("acc-1", "book-1", "2") is not None
            ),
            description="翻到第 2 页并落盘阅读锚点",
        )
        assert screen.current_page == 1
        saved_before = progress.load("acc-1", "book-1", "2")
        assert saved_before is not None
        anchor_before = screen.reading_anchor
        paginate_before = sum(1 for job in worker.jobs if job.get("action") == "paginate")

        # 拉宽到 200 列进入双页对开，单页宽仍为 820px，应命中缓存零重排。
        await pilot.resize_terminal(200, 14)
        await wait_for_render_settled(screen, pilot, require_frame=True)

        paginate_after = sum(1 for job in worker.jobs if job.get("action") == "paginate")
        assert paginate_after == paginate_before
        assert screen.session.cache_hit is True
        assert int(screen.pages.page_columns) == 2
        assert screen.reading_anchor == anchor_before
        assert screen.current_page == 0  # 页索引 1 位于第 1-2 页对开中（右页）
        saved_after = progress.load("acc-1", "book-1", "2")
        assert saved_after is not None
        assert saved_after.updated_at == saved_before.updated_at


async def test_page_layout_center_full_and_line_width_zero_configs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """center 强制单栏居中，full 与 line_width=0 在宽屏下恢复整屏单栏铺满。"""
    async with _mount_graphics(
        tmp_path,
        monkeypatch,
        size=(200, 14),
        reader_config=ReaderConfig(line_width=36, page_layout="center"),
    ) as (_host, screen, _pilot, _worker):
        assert screen.pages.page_columns == 1
        assert screen.pages.page_cols == 82
        assert screen.pages.images[0].styles.offset.x.value == 59

    async with _mount_graphics(
        tmp_path,
        monkeypatch,
        size=(200, 14),
        reader_config=ReaderConfig(line_width=36, page_layout="full"),
    ) as (_host, screen, _pilot, _worker):
        assert screen.pages.page_columns == 1
        assert screen.pages.page_cols == 200
        assert screen.pages.images[0].styles.offset.x.value == 0

    async with _mount_graphics(
        tmp_path,
        monkeypatch,
        size=(200, 14),
        reader_config=ReaderConfig(line_width=0, page_layout="auto"),
    ) as (_host, screen, _pilot, _worker):
        assert screen.pages.page_columns == 1
        assert screen.pages.page_cols == 200
        assert screen.pages.images[0].styles.offset.x.value == 0


async def test_dual_spread_annotation_hints_cover_both_pages_and_jump_aligns_spread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """双页对开下按 c 同时覆盖左右两页注释并按各自槽位叠印角标，跳转与返回对齐完整对开且不改写阅读更新时间。"""
    html = _spread_annotations_html()
    progress = ProgressStore(tmp_path / "progress.sqlite3")
    async with _mount_graphics(
        tmp_path, monkeypatch, size=(200, 14), html=html, progress=progress
    ) as (
        _host,
        screen,
        pilot,
        _worker,
    ):
        assert screen.pages.page_columns == 2
        saved_before = progress.load("acc-1", "book-1", "2")
        assert saved_before is not None

        await pilot.press("c")
        await wait_until(
            pilot,
            lambda: (
                screen.hint_active
                and len([slot for slot in screen.pages.hint_overlay.slots if slot.display]) == 2
            ),
            description="双页对开激活左右两页注释角标",
        )

        assert screen.hint_active is True
        target_pages = {item.page for item in screen.hint_targets.values()}
        assert target_pages == {0, 1}
        active_slots = [slot for slot in screen.pages.hint_overlay.slots if slot.display]
        assert len(active_slots) == 2
        slot_offsets = sorted(slot.styles.offset.x.value for slot in active_slots)
        assert slot_offsets == [17, 101]
        assert all(
            slot.styles.width is not None and slot.styles.width.value == 82 for slot in active_slots
        )

        # 触发右页的章内跳末注（落于第 4 页即索引 3，属于第 3-4 页对开），再按 Ctrl+o 返回首对开。
        jump_label = next(
            label for label, item in screen.hint_targets.items() if item.kind == "jump"
        )
        await pilot.press(jump_label)
        await wait_until(
            pilot,
            lambda: screen.current_page == 2 and not screen.rendering,
            description="跳转到第 3-4 页对开末注",
        )
        assert screen.current_page == 2
        assert screen.pages.displayed_row == screen.pages.page_rows
        saved_after_jump = progress.load("acc-1", "book-1", "2")
        assert saved_after_jump is not None
        assert saved_after_jump.updated_at == saved_before.updated_at
        assert saved_after_jump.anchor == saved_before.anchor

        await pilot.press("ctrl+o")
        await wait_until(
            pilot,
            lambda: screen.current_page == 0 and not screen.rendering,
            description="按 Ctrl+o 返回首对开",
        )
        assert screen.current_page == 0
        assert screen.pages.displayed_row == 0
        saved_after_return = progress.load("acc-1", "book-1", "2")
        assert saved_after_return is not None
        assert saved_after_return.updated_at == saved_before.updated_at
        assert saved_after_return.anchor == saved_before.anchor


class _MultiChapterPrerenderProvider(_StubProvider):
    """为阅读控制器提供两章可缓存正文，用于验证宽屏双页后台预渲染与切章缓存命中。"""

    def __init__(self, cache_root: Path, book: Book, chapters: list[Chapter]) -> None:
        super().__init__(cache_root)
        self.book = book
        self.chapters = chapters
        self.documents = {
            chapter.uid: ChapterDocument(book, chapter, _multi_page_html(10), "xhtml")
            for chapter in chapters
        }
        self.prefetched: set[str] = set()

    async def get_chapters(self, _book: Book) -> list[Chapter]:
        return list(self.chapters)

    async def get_progress(self, _book: Book) -> None:
        return None

    async def get_chapter(
        self, _book: Book, chapter: Chapter, *, prefer_cache: bool = True
    ) -> ChapterDocument:
        _ = prefer_cache
        return self.documents[chapter.uid]

    async def prefetch_chapter(self, _book: Book, chapter: Chapter) -> bool:
        self.prefetched.add(chapter.uid)
        return True

    def load_cached_chapter_bundle(
        self, _book: Book, chapter: Chapter
    ) -> tuple[ChapterDocument, str, dict[str, Path]] | None:
        if chapter.uid not in self.prefetched:
            return None
        return self.documents[chapter.uid], "", {}


class _ReaderHost(App[object]):
    """直接挂载 ReaderScreen 控制器以验证宽屏双页预渲染与切章缓存闭环。"""

    def __init__(self, screen: ReaderScreen) -> None:
        super().__init__()
        self._reader = screen

    def compose(self) -> ComposeResult:
        return ()

    def on_mount(self) -> None:
        self.push_screen(self._reader)


async def test_reader_controller_dual_spread_prerender_hits_cache_on_next_chapter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """宽屏双页下阅读控制器按单页宽预渲染下一章前两页，切至下一章直接命中会话渲染缓存并展示首对开。"""
    monkeypatch.setattr(terminal, "Image", TGPRenderable)
    caps = TerminalCapabilities(
        cell_width=10,
        cell_height=20,
        graphics=True,
        foreground="#d0d0d0",
        background="#1a1b26",
    )
    monkeypatch.setattr("weread_cli.ui.reader.terminal_capabilities", lambda: caps)
    monkeypatch.setattr(
        "weread_cli.ui.graphics_screen.refresh_terminal_capabilities",
        lambda *_args, **_kwargs: caps,
    )

    book = Book("acc-1", "book-1", "测试书")
    chapters = [Chapter("1", "第一章"), Chapter("2", "第二章")]
    provider = _MultiChapterPrerenderProvider(tmp_path / "cache" / "reading", book, chapters)
    credentials = CredentialStore()
    credentials.save(Credentials(vid="acc-1", skey="session", api_key="wrk-test"))
    account = AccountService(
        credentials,
        httpx.MockTransport(lambda _request: httpx.Response(200, json={})),
    )
    worker = FakeRenderWorker()
    reader = ReaderScreen(
        provider,  # type: ignore[arg-type]
        account,
        book,
        chapters[0],
        chapters,
        progress=ProgressStore(tmp_path / "progress.sqlite3"),
        recover_time=False,
        render_worker_factory=lambda: worker,
        prefetch_delay=0.01,
        reader_config=ReaderConfig(line_width=36, page_layout="auto"),
    )
    host = _ReaderHost(reader)
    async with host.run_test(size=(200, 14)) as pilot:
        await wait_until(
            pilot,
            lambda: (
                reader.graphic_screen is not None
                and any(
                    job.get("action") == "paginate" and job.get("initial_pages") == [0, 1]
                    for job in worker.jobs
                )
            ),
            timeout=10.0,
            description="宽屏双页下后台预渲染下一章前两页",
        )
        prerender_jobs = [
            job
            for job in worker.jobs
            if job.get("action") == "paginate" and job.get("initial_pages") == [0, 1]
        ]

        first_screen = reader.graphic_screen
        assert first_screen is not None
        assert first_screen.pages.page_columns == 2
        assert prerender_jobs[0]["width"] == 820
        paginate_before_switch = sum(1 for job in worker.jobs if job.get("action") == "paginate")

        # 直接切到下一章，应命中已预渲染的会话渲染缓存且立即显示第 1-2 页对开。
        await pilot.press("]")
        await wait_until(
            pilot,
            lambda: (
                reader.graphic_screen is not None
                and reader.graphic_screen is not first_screen
                and not reader.graphic_screen.rendering
                and reader.graphic_screen.displayed_frame is not None
            ),
            timeout=10.0,
            description="切换至预渲染下一章并展示首对开",
        )

        second_screen = reader.graphic_screen
        assert second_screen is not None
        assert second_screen.session.cache_hit is True
        assert second_screen.pages.page_columns == 2
        assert (
            sum(1 for job in worker.jobs if job.get("action") == "paginate")
            == paginate_before_switch
        )
        assert f"第 1-2/{second_screen.session.page_count} 页" in str(
            second_screen.query_one("#graphics-status", Static).render()
        )
