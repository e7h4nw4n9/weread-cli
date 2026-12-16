"""从真实界面和原生输出验证窗口重排。"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import suppress
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image
from textual import events
from textual.app import App
from textual.pilot import Pilot

from weread_cli.account.credentials import Credentials
from weread_cli.core.models import Book, Chapter, ChapterDocument
from weread_cli.terminal import terminal
from weread_cli.terminal.terminal import TerminalCapabilities
from weread_cli.ui.graphics_screen import (
    GraphicsRenderOptions,
    GraphicsScreen,
    GraphicsSessionOptions,
)
from weread_cli.weread.provider import WereadProvider


@pytest.fixture
async def reading_view(
    tmp_path: Path,
) -> AsyncIterator[tuple[App[None], Pilot[None], GraphicsScreen]]:
    """tmp_path 隔离资源，HTTP 使用测试响应。"""
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={}))
    app = App[None]()
    provider = WereadProvider(
        Credentials(vid="reader", skey="session"), transport, tmp_path / "resources"
    )
    document = ChapterDocument(
        Book("reader", "1", "书"), Chapter("2", "长章"), "重复文字 English。" * 400, "txt"
    )
    async with app.run_test(size=(80, 30)) as pilot:
        screen = GraphicsScreen(
            provider,
            document,
            TerminalCapabilities(8, 16, True),
            render=GraphicsRenderOptions(reflow_debounce=0.01, size_poll_interval=0.03),
        )
        await app.push_screen(screen)
        await pilot.pause()
        await asyncio.wait_for(app.workers.wait_for_complete(), 15)
        yield app, pilot, screen


@pytest.mark.macos_native
async def test_resize_updates_real_page_and_keeps_character(
    reading_view: tuple[App[None], Pilot[None], GraphicsScreen],
) -> None:
    """reading_view 提供正在阅读的界面，缩放后图像大小与新视口一致。"""
    app, pilot, screen = reading_view
    await pilot.press("l")
    await asyncio.wait_for(app.workers.wait_for_complete(), 15)
    anchor = screen.reading_anchor
    assert anchor is not None
    previous = screen.session.directory
    await pilot.resize_terminal(100, 40)
    await asyncio.wait_for(app.workers.wait_for_complete(), 15)
    path = screen.picture.image
    assert isinstance(path, Path)
    area = screen.query_one("#graphics-page").content_size
    with Image.open(path) as image:
        assert image.size == (672, area.height * 16)
    assert screen.pages.page_cols == 84
    assert screen.session.page_map is not None
    assert screen.session.page_map.locate(anchor) == screen.current_page
    assert not previous.exists()


async def test_pixel_density_change_with_same_grid_updates_page_and_image_cache(
    reading_view: tuple[App[None], Pilot[None], GraphicsScreen],
) -> None:
    """reading_view 接收同一字符网格的新像素尺寸，模拟终端字号或跨屏变化。"""
    app, pilot, screen = reading_view
    app.post_message(events.Resize.from_dimensions((80, 30), (1600, 1200)))
    await pilot.pause()
    await asyncio.wait_for(app.workers.wait_for_complete(), 15)
    path = screen.picture.image
    assert isinstance(path, Path)
    area = screen.query_one("#graphics-page").content_size
    with Image.open(path) as image:
        assert image.size == (1580, area.height * 40)
    assert screen.pages.page_cols == 79
    caps = terminal.terminal_capabilities()
    assert (caps.cell_width, caps.cell_height) == (20, 40)


async def test_pixel_size_poll_detects_changes_without_resize_event(
    reading_view: tuple[App[None], Pilot[None], GraphicsScreen],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """reading_view 没有收到 Resize；monkeypatch 模拟跨屏后 ioctl 返回新像素。"""
    app, pilot, screen = reading_view
    monkeypatch.setattr(terminal, "get_tiocgwinsz", lambda: (30, 80, 960, 720))
    async with asyncio.timeout(2):
        while terminal.terminal_capabilities().cell_width != 12:
            await pilot.pause(0.01)
    await asyncio.wait_for(app.workers.wait_for_complete(), 15)
    path = screen.picture.image
    assert isinstance(path, Path)
    area = screen.query_one("#graphics-page").content_size
    with Image.open(path) as image:
        assert image.size == (960, area.height * 24)
    caps = terminal.terminal_capabilities()
    assert (caps.cell_width, caps.cell_height) == (12, 24)


async def test_rapid_settings_only_launch_final_render(
    reading_view: tuple[App[None], Pilot[None], GraphicsScreen],
) -> None:
    """reading_view 连续调整字号；在渲染接缝统计任务，验证防抖合并与执行器复用。"""
    from support.fake_render_worker import FakeRenderWorker

    app, pilot, screen = reading_view
    assert isinstance(screen.render_worker, FakeRenderWorker)
    jobs_before = len(screen.render_worker.jobs)
    pid_before = screen.render_worker.pid
    for key in ("plus", "plus", "minus", "plus"):
        app.simulate_key(key)
    await pilot.pause()
    await asyncio.wait_for(app.workers.wait_for_complete(), 15)
    assert screen.rendered_settings == (1.2, 1.6, 1.0)
    actions = [job["action"] for job in screen.render_worker.jobs[jobs_before:]]
    assert actions.count("paginate") == 1
    assert screen.render_worker.pid == pid_before
    await pilot.press("escape")
    await pilot.pause()
    assert screen.render_worker.pid is None
    assert screen.render_worker.close_count >= 1


@pytest.mark.parametrize("partial_output", [False, True])
async def test_native_crash_keeps_current_page_and_next_attempt_recovers(
    reading_view: tuple[App[None], Pilot[None], GraphicsScreen],
    partial_output: bool,
) -> None:
    """reading_view 保留可读页；在渲染接缝模拟失败与非法返回，下一次调整可透明恢复。"""
    from support.fake_render_worker import FakeRenderWorker

    from weread_cli.rendering.graphics_render import RenderError

    app, pilot, screen = reading_view
    assert isinstance(screen.render_worker, FakeRenderWorker)
    previous = screen.session
    failed_once = False

    def crash_once(job: dict[str, Any]) -> dict[str, Any] | None:
        """首次任务模拟崩溃或返回残缺结果，后续任务恢复正常内存排版。"""
        nonlocal failed_once
        if not failed_once:
            failed_once = True
            if partial_output:
                return {"page_count": 0}
            raise RenderError("图形渲染进程异常退出，请重新打开章节。")
        return None

    screen.render_worker.on_request = crash_once
    await pilot.press("plus")
    await asyncio.wait_for(app.workers.wait_for_complete(), 15)
    assert screen.session is previous
    assert screen.picture.image is not None
    assert screen.rendered_settings == (1.0, 1.6, 1.0)
    assert not screen.rendering
    await pilot.press("plus")
    await asyncio.wait_for(app.workers.wait_for_complete(), 15)
    assert screen.rendered_settings == (1.1, 1.6, 1.0)
    assert screen.session is not previous
    assert not previous.directory.exists()
    await pilot.press("escape")
    await pilot.pause()
    assert screen.render_worker.pid is None
    assert screen.render_worker.close_count >= 1


@pytest.mark.parametrize("old_error", [False, True])
async def test_late_result_cannot_replace_new_settings(
    reading_view: tuple[App[None], Pilot[None], GraphicsScreen],
    monkeypatch: pytest.MonkeyPatch,
    old_error: bool,
) -> None:
    """reading_view 启动新排版；延迟旧外部响应交付，old_error 区分旧结果与旧错误。"""
    from weread_cli.rendering.graphics_render import RenderError

    app, pilot, screen = reading_view
    old_ready, release_old, latest_ready = asyncio.Event(), asyncio.Event(), asyncio.Event()
    original_request = screen.render_worker.request
    paginate_calls = 0

    async def delayed_request(job: dict[str, Any]) -> dict[str, Any]:
        """将 job 交给真实长驻进程，仅模拟首个分页完成结果在新版显示后才迟到返回。"""
        nonlocal paginate_calls
        is_first_paginate = False
        if job.get("action") == "paginate":
            paginate_calls += 1
            is_first_paginate = paginate_calls == 1
        result = await original_request(job)
        if is_first_paginate:
            old_ready.set()
            while not release_old.is_set():
                with suppress(asyncio.CancelledError):
                    await release_old.wait()
            if old_error:
                raise RenderError("late failure")
        elif job.get("action") == "paginate":
            latest_ready.set()
        return result

    monkeypatch.setattr(screen.render_worker, "request", delayed_request)
    try:
        await pilot.press("plus")
        await asyncio.wait_for(old_ready.wait(), 10)
        await pilot.press("plus")
        await asyncio.wait_for(latest_ready.wait(), 10)
        # 原生排版响应不代表可见页已挂载，等待实际界面完成再放行旧响应。
        async with asyncio.timeout(15):
            while screen.rendered_settings != (1.2, 1.6, 1.0):
                await pilot.pause()
        assert screen.rendered_settings == (1.2, 1.6, 1.0)
        latest = screen.session
        release_old.set()
        await asyncio.wait_for(app.workers.wait_for_complete(), 15)
        assert screen.rendered_settings == (1.2, 1.6, 1.0)
        assert screen.font_scale == 1.2
        assert screen.session is latest
        assert screen.pending is None
        assert list((screen.provider.cache_root.parent / "render").iterdir()) == [latest.directory]
    finally:
        release_old.set()


async def test_close_during_debounce_does_not_launch_process(
    reading_view: tuple[App[None], Pilot[None], GraphicsScreen],
) -> None:
    """reading_view 刚收到设置就返回；防抖取消后不得再向渲染执行器发送任何任务。"""
    from support.fake_render_worker import FakeRenderWorker

    app, pilot, screen = reading_view
    assert isinstance(screen.render_worker, FakeRenderWorker)

    def forbidden_request(job: dict[str, Any]) -> None:
        """关闭后的渲染请求属于违规调用。"""
        raise AssertionError("已关闭的阅读界面不能再调度渲染任务")

    screen.render_worker.on_request = forbidden_request
    app.simulate_key("plus")
    app.simulate_key("escape")
    await pilot.pause()
    await asyncio.wait_for(app.workers.wait_for_complete(), 10)
    assert screen.picture.image is None
    assert not list((screen.provider.cache_root.parent / "render").iterdir())


async def test_late_neighbour_page_cannot_delete_current_image(
    reading_view: tuple[App[None], Pilot[None], GraphicsScreen],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """reading_view 已翻到新位置时，延迟的旧邻页完成不能清理新图像。"""
    app, pilot, screen = reading_view
    old_ready, release_old = asyncio.Event(), asyncio.Event()
    original_request = screen.render_worker.request
    delayed_once = False

    async def delay_first_rasterize(job: dict[str, Any]) -> dict[str, Any]:
        """仅延迟首个邻页 rasterize 完成通知，其余任务由真实长驻进程正常返回。"""
        nonlocal delayed_once
        delay_this = not delayed_once and job.get("action") == "rasterize"
        if delay_this:
            delayed_once = True
        result = await original_request(job)
        if delay_this:
            old_ready.set()
            while not release_old.is_set():
                with suppress(asyncio.CancelledError):
                    await release_old.wait()
        return result

    monkeypatch.setattr(screen.render_worker, "request", delay_first_rasterize)
    try:
        await pilot.press("l")
        await asyncio.wait_for(old_ready.wait(), 10)
        await pilot.press("plus")

        async def wait_for_reflow() -> None:
            """新排版完成重排，不等待旧邻页的延迟通知。"""
            while screen.rendered_settings != (1.1, 1.6, 1.0):
                await asyncio.sleep(0.01)

        await asyncio.wait_for(wait_for_reflow(), 10)
        target = screen.current_page + 3
        await pilot.press("l", "l", "l")

        async def wait_for_page() -> None:
            """等最新翻页完成，不等待仍被延迟的旧邻页任务。"""
            while screen.current_page != target:
                await asyncio.sleep(0.01)

        await asyncio.wait_for(wait_for_page(), 10)
        release_old.set()
        await asyncio.wait_for(app.workers.wait_for_complete(), 15)
        path = screen.picture.image
        assert isinstance(path, Path)
        assert path.is_file()
        assert screen.current_page == target
    finally:
        release_old.set()


@pytest.mark.parametrize("close_action", ["back", "chapter", "refresh", "boundary"])
async def test_resize_and_pixel_poll_during_dismiss_unmount_window_do_not_rerender(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    close_action: str,
) -> None:
    """tmp_path/monkeypatch 隔离环境，close_action 覆盖返回/切章/强刷/边界翻章；关闭后卸载窗口期尺寸回调不重启渲染。"""
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={}))
    app = App[None]()
    provider = WereadProvider(
        Credentials(vid="reader", skey="session"), transport, tmp_path / "resources"
    )
    first_chapter = Chapter("2", "第一章")
    second_chapter = Chapter("3", "第二章")
    document = ChapterDocument(Book("reader", "1", "书"), first_chapter, "短章正文。", "txt")
    dismissed: list[object] = []

    async with app.run_test(size=(80, 30)) as pilot:
        screen = GraphicsScreen(
            provider,
            document,
            TerminalCapabilities(8, 16, True),
            session=GraphicsSessionOptions(chapters=[first_chapter, second_chapter]),
        )
        await app.push_screen(screen, dismissed.append)
        await pilot.pause()
        await asyncio.wait_for(app.workers.wait_for_complete(), 15)
        assert screen.session.page_count == 1

        from support.fake_render_worker import FakeRenderWorker

        assert isinstance(screen.render_worker, FakeRenderWorker)

        def forbidden_request(job: dict[str, Any]) -> None:
            """关闭卸载窗口期不应再向渲染执行器提交任何任务。"""
            raise AssertionError("关闭卸载窗口期不应再启动渲染任务")

        screen.render_worker.on_request = forbidden_request
        monkeypatch.setattr(terminal, "get_tiocgwinsz", lambda: (30, 80, 960, 720))
        version_before = screen.render_version

        if close_action == "back":
            screen.action_back()
        elif close_action == "chapter":
            screen.action_next_chapter()
        elif close_action == "refresh":
            screen.action_refresh_chapter()
        else:
            screen.move_page(1)

        # 在 dismiss() 触发后、on_unmount 完成前的卸载窗口期立即投递尺寸变化与像素轮询。
        screen.on_resize(events.Resize.from_dimensions((100, 40), (1000, 800)))
        screen.check_terminal_size()
        assert screen.render_version == version_before

        await pilot.pause()
        await asyncio.wait_for(app.workers.wait_for_complete(), 10)
        assert len(dismissed) == 1
        assert screen not in app.screen_stack


async def test_loading_state_and_resize_survive_depth_first_child_unmount(
    reading_view: tuple[App[None], Pilot[None], GraphicsScreen],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """reading_view/monkeypatch 模拟深度优先卸载先移除子标签与加载层时，LoadingState.show 与书页尺寸回调不抛 NoMatches。"""
    from weread_cli.ui.loading import LoadingState

    _app, pilot, screen = reading_view
    loading = screen.query_one("#graphics-loading", LoadingState)
    version_before = screen.render_version

    # 模拟深度优先卸载先移除 .loading-label 子节点，但父级 LoadingState 尚未结束卸载。
    await loading.query_one(".loading-label").remove()
    loading.show("正在重新排版…")

    # 模拟深度优先卸载已移除 #graphics-loading，但 GraphicsScreen.on_unmount 尚未执行。
    await loading.remove()
    monkeypatch.setattr(terminal, "get_tiocgwinsz", lambda: (30, 80, 960, 720))
    screen.on_resize(events.Resize.from_dimensions((100, 40), (1000, 800)))
    screen.check_terminal_size()
    assert screen.render_version == version_before
    await pilot.pause()


async def test_unchanged_resize_event_is_ignored_while_real_resize_preserves_letter_spacing(
    reading_view: tuple[App[None], Pilot[None], GraphicsScreen],
) -> None:
    """收到与当前视口网格及像素能力完全相同的 Resize 不应重复重排；真实尺寸变化仍正常重排并保留字间距倍率。"""
    app, pilot, screen = reading_view
    await pilot.press("shift+right")
    await asyncio.wait_for(app.workers.wait_for_complete(), 15)
    expected_spacing = screen.letter_spacing_scale
    assert expected_spacing > 1.0
    version_before = screen.render_version

    same_size = screen.size
    same_pixels = (
        same_size.width * screen.capabilities.cell_width,
        same_size.height * screen.capabilities.cell_height,
    )
    screen.on_resize(events.Resize.from_dimensions(same_size, same_pixels))
    await pilot.pause(0.03)
    assert screen.render_version == version_before

    await pilot.resize_terminal(100, 40)
    await asyncio.wait_for(app.workers.wait_for_complete(), 15)
    assert screen.render_version > version_before
    assert screen.letter_spacing_scale == expected_spacing
