"""通过真实原生子进程验证长驻逐行 JSON 协议、切片直出与归档契约。"""

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import pypdfium2 as pdfium  # type: ignore[import-untyped]
import pytest
from PIL import Image

from weread_cli.reading.source_positions import prepare_document
from weread_cli.rendering.graphics_render import (
    RenderError,
    RenderSession,
    RenderWorkerProcess,
    render_environment,
)

pytestmark = pytest.mark.macos_native


async def test_persistent_worker_handles_multiple_requests_and_exits_cleanly_on_eof(
    tmp_path: Path,
) -> None:
    """长驻模式应通过单个进程顺序处理多条逐行 JSON 请求，并在 stdin 关闭后正常退出。"""
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "weread_cli.rendering.render_worker",
        "--persistent",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env=render_environment(),
    )
    assert process.stdin is not None and process.stdout is not None
    try:
        paginate_job = {
            "action": "paginate",
            "directory": str(tmp_path),
            "source": '<html><body><p>第一页</p><p style="break-before:page">第二页</p></body></html>',
            "stylesheet": "",
            "images": {},
            "width": 320,
            "height": 400,
            "foreground": "#000000",
        }
        process.stdin.write((json.dumps(paginate_job) + "\n").encode())
        await process.stdin.drain()
        first_response = json.loads(await asyncio.wait_for(process.stdout.readline(), timeout=15))
        assert first_response["page_count"] == 2
        assert (tmp_path / "page-0.png").is_file()

        rasterize_job = {
            "action": "rasterize",
            "directory": str(tmp_path),
            "index": 1,
            "doc_token": first_response.get("doc_token"),
        }
        process.stdin.write((json.dumps(rasterize_job) + "\n").encode())
        await process.stdin.drain()
        second_response = json.loads(await asyncio.wait_for(process.stdout.readline(), timeout=15))
        assert "error" not in second_response
        with Image.open(tmp_path / "page-1.png") as image:
            assert image.size == (320, 400)

        process.stdin.close()
        returncode = await asyncio.wait_for(process.wait(), timeout=5)
        assert returncode == 0
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


async def test_oneshot_worker_keeps_legacy_stdin_contract(tmp_path: Path) -> None:
    """不传 --persistent 时保留原有单次 stdin 调用契约，并生成完整 chapter.pdf 与目标页。"""
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "weread_cli.rendering.render_worker",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env=render_environment(),
    )
    job = {
        "action": "paginate",
        "directory": str(tmp_path),
        "source": '<html><body><p>甲页</p><p style="break-before:page">乙页</p></body></html>',
        "stylesheet": "",
        "images": {},
        "width": 320,
        "height": 400,
        "foreground": "#000000",
    }
    output, _ = await asyncio.wait_for(process.communicate(json.dumps(job).encode()), timeout=15)
    assert process.returncode == 0
    response = json.loads(output)
    assert response["page_count"] == 2
    assert (tmp_path / "page-0.png").is_file()
    with pdfium.PdfDocument(tmp_path / "chapter.pdf") as pdf:
        assert len(pdf) == 2


async def test_persistent_paginate_slices_target_anchor_page_without_writing_full_pdf(
    tmp_path: Path,
) -> None:
    """长驻分页按中后段锚点仅切片栅格化目标页，不阻塞写整章 PDF，并支持内存单页栅格化与 export_pdf 归档。"""
    source = (
        "<html><body>"
        "<p>第零页首段</p>"
        '<p style="break-before:page">第一页中段</p>'
        '<p style="break-before:page">第二页锚点目标</p>'
        '<p style="break-before:page">第三页结尾</p>'
        "</body></html>"
    )
    prepared = prepare_document(source)
    anchor = prepared.anchor_from_source(source.index("锚点"))

    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "weread_cli.rendering.render_worker",
        "--persistent",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env=render_environment(),
    )
    assert process.stdin is not None and process.stdout is not None
    try:
        paginate_job = {
            "action": "paginate",
            "directory": str(tmp_path),
            "source": prepared.html,
            "runs": {run_id: run.text for run_id, run in prepared.runs.items()},
            "stylesheet": "",
            "images": {},
            "width": 320,
            "height": 400,
            "foreground": "#000000",
            "target_anchor": {"run_id": anchor.run_id, "text_offset": anchor.text_offset},
            "cell_height": 16,
        }
        process.stdin.write((json.dumps(paginate_job) + "\n").encode())
        await process.stdin.drain()
        response = json.loads(await asyncio.wait_for(process.stdout.readline(), timeout=15))
        assert response["page_count"] == 4
        doc_token = response.get("doc_token")
        assert isinstance(doc_token, str) and doc_token
        # 首帧不得阻塞写出整章 PDF，且只生成目标可见页位图而不浪费生成首页。
        assert not (tmp_path / "chapter.pdf").exists()
        assert (tmp_path / "page-2.png").is_file()
        assert not (tmp_path / "page-0.png").exists()
        assert not (tmp_path / "page-1.png").exists()

        # 未归档 chapter.pdf 前仍可直接由内存文档切片栅格化任意其他页。
        process.stdin.write(
            (
                json.dumps(
                    {
                        "action": "rasterize",
                        "directory": str(tmp_path),
                        "index": 1,
                        "doc_token": doc_token,
                    }
                )
                + "\n"
            ).encode()
        )
        await process.stdin.drain()
        rasterize_res = json.loads(await asyncio.wait_for(process.stdout.readline(), timeout=15))
        assert "error" not in rasterize_res
        with Image.open(tmp_path / "page-1.png") as image:
            assert image.size == (320, 400)
        assert not (tmp_path / "chapter.pdf").exists()

        # 归档动作将内存文档完整写出为 chapter.pdf，后续可脱离内存直接栅格化。
        process.stdin.write(
            (
                json.dumps(
                    {
                        "action": "export_pdf",
                        "directory": str(tmp_path),
                        "doc_token": doc_token,
                    }
                )
                + "\n"
            ).encode()
        )
        await process.stdin.drain()
        export_res = json.loads(await asyncio.wait_for(process.stdout.readline(), timeout=15))
        assert export_res.get("exported") is True
        with pdfium.PdfDocument(tmp_path / "chapter.pdf") as pdf:
            assert len(pdf) == 4
            texts = []
            for page_index in range(len(pdf)):
                page = pdf[page_index]
                text = page.get_textpage()
                try:
                    texts.append(text.get_text_range().strip())
                finally:
                    text.close()
                    page.close()
            assert "第二页锚点目标" in texts[2]
            assert "第三页结尾" in texts[3]

        process.stdin.write(
            (
                json.dumps(
                    {
                        "action": "rasterize",
                        "directory": str(tmp_path),
                        "index": 3,
                    }
                )
                + "\n"
            ).encode()
        )
        await process.stdin.drain()
        after_export = json.loads(await asyncio.wait_for(process.stdout.readline(), timeout=15))
        assert "error" not in after_export
        assert (tmp_path / "page-3.png").is_file()

        process.stdin.close()
        assert await asyncio.wait_for(process.wait(), timeout=5) == 0
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


async def test_persistent_paginate_landing_end_renders_last_page_only(tmp_path: Path) -> None:
    """章末落点提示仅切片生成末页位图，不生成无关首页。"""
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "weread_cli.rendering.render_worker",
        "--persistent",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env=render_environment(),
    )
    assert process.stdin is not None and process.stdout is not None
    try:
        paginate_job = {
            "action": "paginate",
            "directory": str(tmp_path),
            "source": (
                "<html><body>"
                "<p>第一页</p>"
                '<p style="break-before:page">第二页</p>'
                '<p style="break-before:page">第三页末尾</p>'
                "</body></html>"
            ),
            "stylesheet": "",
            "images": {},
            "width": 320,
            "height": 400,
            "foreground": "#000000",
            "landing": "end",
        }
        process.stdin.write((json.dumps(paginate_job) + "\n").encode())
        await process.stdin.drain()
        response = json.loads(await asyncio.wait_for(process.stdout.readline(), timeout=15))
        assert response["page_count"] == 3
        assert not (tmp_path / "chapter.pdf").exists()
        assert (tmp_path / "page-2.png").is_file()
        assert not (tmp_path / "page-0.png").exists()
        assert not (tmp_path / "page-1.png").exists()

        process.stdin.close()
        assert await asyncio.wait_for(process.wait(), timeout=5) == 0
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


async def test_render_session_reuses_persistent_worker_across_paginate_rasterize_and_export(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同一长驻进程应在连续分页、按需翻页栅格化、归档完整 PDF 与共享会话间复用，只启动一次子进程。"""
    spawn = asyncio.create_subprocess_exec
    spawned: list[asyncio.subprocess.Process] = []

    async def tracked_spawn(*command: str, **options: Any) -> asyncio.subprocess.Process:
        """记录所有启动的真实原生子进程。"""
        process = await spawn(*command, **options)
        spawned.append(process)
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", tracked_spawn)
    worker = RenderWorkerProcess()
    first = RenderSession(tmp_path / "first", worker=worker)
    second = RenderSession(tmp_path / "second", worker=worker)
    try:
        source = (
            "<html><body>"
            "<p>首页</p>"
            '<p style="break-before:page">次页</p>'
            '<p style="break-before:page">末页</p>'
            "</body></html>"
        )
        assert await first.paginate(source, stylesheet="", images={}, width=320, height=400) == 3
        first_pid = worker.pid
        assert first_pid is not None
        assert len(spawned) == 1

        # 按需翻页栅格化与完整 PDF 归档均复用同一个长驻进程。
        page_two = await first.page(2)
        assert page_two.is_file()
        pdf_path = await first.export_pdf()
        assert pdf_path.is_file()
        assert worker.pid == first_pid
        assert len(spawned) == 1

        # 共享同一 worker 的第二个会话同样复用该进程，关闭单会话不终止共享 worker。
        assert (
            await second.paginate(
                source, stylesheet="", images={}, width=320, height=400, landing="end"
            )
            == 3
        )
        assert worker.pid == first_pid
        assert len(spawned) == 1
        await second.close()
        assert spawned[0].returncode is None
    finally:
        await first.close()
        await second.close()
        await worker.close()
    assert spawned[0].returncode == 0


async def test_render_worker_recovers_after_cancellation_and_unexpected_crash(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """任务取消或子进程异常崩溃时立即终止回收旧进程，后续任务自动拉起新子进程恢复工作。"""
    spawn = asyncio.create_subprocess_exec
    children: list[asyncio.subprocess.Process] = []
    slow_started = asyncio.Event()
    mode = "slow"

    async def scripted_spawn(*command: str, **options: Any) -> asyncio.subprocess.Process:
        """按 mode 分别模拟长任务挂起、子进程崩溃与真实渲染进程。"""
        if mode == "slow":
            process = await spawn(
                sys.executable,
                "-c",
                "import sys, time; sys.stdin.readline(); time.sleep(60)",
                **options,
            )
            children.append(process)
            slow_started.set()
            return process
        if mode == "crash":
            process = await spawn(
                sys.executable,
                "-c",
                "import sys; sys.stdin.readline(); raise SystemExit(2)",
                **options,
            )
            children.append(process)
            return process
        process = await spawn(*command, **options)
        children.append(process)
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", scripted_spawn)
    worker = RenderWorkerProcess()
    session = RenderSession(tmp_path, worker=worker)
    try:
        # 1. 任务取消：立即终止并回收旧进程。
        task = asyncio.create_task(
            session.paginate("<p>甲</p>", stylesheet="", images={}, width=320, height=400)
        )
        await asyncio.wait_for(slow_started.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert children[0].returncode is not None
        assert worker.pid is None

        # 2. 进程异常退出：抛出 RenderError 并回收旧进程。
        mode = "crash"
        with pytest.raises(RenderError):
            await session.paginate("<p>乙</p>", stylesheet="", images={}, width=320, height=400)
        assert children[1].returncode == 2
        assert worker.pid is None

        # 3. 后续任务透明拉起新进程并正常完成排版与出图。
        mode = "real"
        assert (
            await session.paginate("<p>丙</p>", stylesheet="", images={}, width=320, height=400)
            == 1
        )
        assert worker.pid == children[2].pid
        assert (await session.page(0)).is_file()
    finally:
        await session.close()
        await worker.close()
    assert all(child.returncode is not None for child in children)


async def test_render_session_paginate_slices_target_anchor_and_landing_end(tmp_path: Path) -> None:
    """RenderSession.paginate 接收目标锚点与章末落点时直出目标页，不阻塞写整章 PDF，并支持归档。"""
    source = (
        "<html><body>"
        "<p>第一页内容</p>"
        '<p style="break-before:page">第二页内容</p>'
        '<p style="break-before:page">第三页目标词</p>'
        '<p style="break-before:page">第四页收尾</p>'
        "</body></html>"
    )
    prepared = prepare_document(source)
    anchor = prepared.anchor_from_source(source.index("目标词"))

    worker = RenderWorkerProcess()
    anchored = RenderSession(tmp_path / "anchored", worker=worker)
    ended = RenderSession(tmp_path / "ended", worker=worker)
    try:
        count = await anchored.paginate(
            prepared,
            stylesheet="",
            images={},
            width=320,
            height=400,
            target_anchor=anchor,
            cell_height=16,
        )
        assert count == 4
        assert not (anchored.directory / "chapter.pdf").exists()
        assert (anchored.directory / "page-2.png").is_file()
        assert not (anchored.directory / "page-0.png").exists()
        assert (await anchored.page(2)) == anchored.directory / "page-2.png"

        pdf_path = await anchored.export_pdf()
        assert pdf_path.is_file()
        with pdfium.PdfDocument(pdf_path) as pdf:
            assert len(pdf) == 4

        end_count = await ended.paginate(
            prepared,
            stylesheet="",
            images={},
            width=320,
            height=400,
            landing="end",
        )
        assert end_count == 4
        assert not (ended.directory / "chapter.pdf").exists()
        assert (ended.directory / "page-3.png").is_file()
        assert not (ended.directory / "page-0.png").exists()
    finally:
        await anchored.close()
        await ended.close()
        await worker.close()
