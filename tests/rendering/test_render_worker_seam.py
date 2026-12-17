"""验证 RenderWorker 协议、默认构造入口与各渲染/界面宿主的可选注入接线。"""

import asyncio
from pathlib import Path
from typing import Any

import httpx
import pytest
from support.ui_boundaries import ui_runtime_boundaries

from weread_cli.account.account import AccountService
from weread_cli.account.credentials import Credentials, CredentialStore
from weread_cli.core.models import Book, Chapter, ChapterDocument
from weread_cli.rendering import graphics_render
from weread_cli.rendering.graphics_render import (
    RenderSession,
    RenderWorker,
    RenderWorkerProcess,
    create_render_worker,
    validate_render_result,
)
from weread_cli.rendering.session_render_cache import SessionRenderWorkspace
from weread_cli.terminal.terminal import TerminalCapabilities
from weread_cli.ui.app import WereadApp
from weread_cli.ui.graphics_screen import GraphicsRenderOptions, GraphicsScreen
from weread_cli.ui.library import LibraryScreen
from weread_cli.ui.reader import ReaderScreen
from weread_cli.weread.provider import WereadProvider


class _StubWorker:
    """最小 RenderWorker 协议桩，仅用于验证注入链路不触发真实子进程。"""

    def __init__(self) -> None:
        """初始化记录器。"""
        self.warmed = 0
        self.closed = 0
        self.cancelled: list[Path] = []
        self.jobs: list[dict[str, Any]] = []

    @property
    def pid(self) -> int | None:
        """未启动真实进程时返回 None。"""
        return None

    async def warm_up(self) -> None:
        """记录预热调用。"""
        self.warmed += 1

    async def request(self, job: dict[str, Any]) -> dict[str, Any]:
        """记录任务并返回最小合法结果。"""
        self.jobs.append(dict(job))
        return {"page_count": 1, "spans": [], "annotations": [], "cross_chapter_pages": []}

    async def cancel_directory(self, directory: Path) -> None:
        """记录取消目录。"""
        self.cancelled.append(directory)

    async def close(self) -> None:
        """记录关闭调用。"""
        self.closed += 1


def test_default_worker_factory_returns_render_worker_process() -> None:
    """默认构造入口返回生产适配器 RenderWorkerProcess，保持零线上行为变化。"""
    worker: RenderWorker = create_render_worker()
    assert isinstance(worker, RenderWorkerProcess)


def test_validate_render_result_enforces_paginate_schema() -> None:
    """公开结果校验函数校验 paginate 契约并拒绝非法结构。"""
    valid = validate_render_result(
        "paginate",
        {"page_count": 1, "spans": [], "annotations": [], "cross_chapter_pages": []},
    )
    assert valid["page_count"] == 1
    with pytest.raises(ValueError, match="page_count"):
        validate_render_result("paginate", {"page_count": 0, "spans": []})


async def test_session_and_workspace_accept_explicit_worker_or_factory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """RenderSession 与 SessionRenderWorkspace 支持显式 worker、worker_factory 与默认入口替换。"""
    direct = _StubWorker()
    workspace = SessionRenderWorkspace(tmp_path / "render-direct", worker=direct)
    assert workspace.worker is direct
    await workspace.warm_up()
    await workspace.close()
    assert direct.warmed == 1 and direct.closed == 1

    created: list[_StubWorker] = []

    def factory() -> RenderWorker:
        """构造并记录新桩执行器。"""
        worker = _StubWorker()
        created.append(worker)
        return worker

    workspace_from_factory = SessionRenderWorkspace(
        tmp_path / "render-factory", worker_factory=factory
    )
    assert workspace_from_factory.worker is created[-1]
    await workspace_from_factory.close()
    assert created[-1].closed == 1

    session_from_factory = RenderSession(tmp_path / "session-factory", worker_factory=factory)
    assert (
        await session_from_factory.paginate(
            "<p>正文</p>", stylesheet="", images={}, width=320, height=400
        )
        == 1
    )
    assert [job["action"] for job in created[-1].jobs] == ["paginate"]
    await session_from_factory.close()
    assert created[-1].closed == 1

    monkeypatch.setattr(graphics_render, "create_render_worker", factory)
    default_workspace = SessionRenderWorkspace(tmp_path / "render-default")
    assert default_workspace.worker is created[-1]
    await default_workspace.close()

    default_session = RenderSession(tmp_path / "session-default")
    assert (
        await default_session.paginate(
            "<p>正文</p>", stylesheet="", images={}, width=320, height=400
        )
        == 1
    )
    assert [job["action"] for job in created[-1].jobs] == ["paginate"]
    await default_session.close()
    assert created[-1].closed == 1


async def test_ui_hosts_wire_optional_render_worker_factory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """WereadApp、LibraryScreen、ReaderScreen 与 GraphicsScreen 均支持可选注入渲染执行器或其工厂。"""
    import json

    def respond(request: httpx.Request) -> httpx.Response:
        """响应书架、目录与空样式，使应用和书架均能将工厂透传到阅读会话。"""
        if request.url.path == "/api/userInfo":
            return httpx.Response(200, json={})
        if request.url.path == "/api/agent/gateway":
            api = json.loads(request.content)["api_name"]
            if api == "/shelf/sync":
                return httpx.Response(200, json={"books": [{"bookId": "1", "title": "测试书"}]})
            if api == "/book/chapterinfo":
                return httpx.Response(
                    200, json={"chapters": [{"chapterUid": 2, "title": "第一章", "level": 1}]}
                )
            return httpx.Response(200, json={})
        return httpx.Response(200, json={})

    transport = httpx.MockTransport(respond)
    credentials = CredentialStore()
    credentials.save(Credentials(vid="reader", skey="session", api_key="wrk-test"))
    account = AccountService(credentials, transport=transport)
    provider = WereadProvider(Credentials(vid="reader", skey="session"), transport, tmp_path)
    book = Book("reader", "1", "测试书")
    chapter = Chapter("2", "第一章")
    document = ChapterDocument(book, chapter, "<p>正文</p>", "epub")

    created: list[_StubWorker] = []

    def factory() -> RenderWorker:
        """构造并记录测试渲染执行器。"""
        worker = _StubWorker()
        created.append(worker)
        return worker

    with ui_runtime_boundaries(monkeypatch):
        app = WereadApp(account=account, render_worker_factory=factory)
        async with app.run_test(size=(80, 24)) as pilot:
            deadline = asyncio.get_running_loop().time() + 5.0
            while asyncio.get_running_loop().time() < deadline:
                libraries = [
                    screen for screen in app.screen_stack if isinstance(screen, LibraryScreen)
                ]
                if libraries and libraries[0].books:
                    break
                await pilot.pause(0.01)
            assert any(
                isinstance(screen, LibraryScreen) and bool(screen.books)
                for screen in app.screen_stack
            )
            await pilot.press("enter")
            deadline = asyncio.get_running_loop().time() + 5.0
            while asyncio.get_running_loop().time() < deadline:
                if any(isinstance(screen, ReaderScreen) for screen in app.screen_stack):
                    break
                await pilot.pause(0.01)
            readers = [screen for screen in app.screen_stack if isinstance(screen, ReaderScreen)]
            assert readers, (
                "按下回车后应进入 ReaderScreen 并将 render_worker_factory 透传至阅读会话"
            )
            assert readers[0].render_workspace.worker in created

    reader = ReaderScreen(provider, account, book, chapter, render_worker_factory=factory)
    workspace = reader.render_workspace
    assert workspace.worker is created[-1]
    await workspace.close()
    assert created[-1].closed == 1

    direct = _StubWorker()
    graphic_direct = GraphicsScreen(
        provider,
        document,
        TerminalCapabilities(8, 16, True),
        render=GraphicsRenderOptions(worker=direct),
    )
    assert graphic_direct.render_worker is direct
    await graphic_direct.session.close()

    graphic_factory = GraphicsScreen(
        provider,
        document,
        TerminalCapabilities(8, 16, True),
        render=GraphicsRenderOptions(worker_factory=factory),
    )
    assert graphic_factory.render_worker is created[-1]
    await graphic_factory.session.close()
    await graphic_factory.render_worker.close()
    assert created[-1].closed == 1
