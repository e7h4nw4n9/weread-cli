"""确定性内存渲染执行器适配器，跨 RenderWorker 接缝替代真实 WeasyPrint/PDFium 子进程。"""

import asyncio
import inspect
import io
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from PIL import Image

from support.fake_layout import layout_html, select_target_pages
from weread_cli.core.config import (
    DEFAULT_MARGIN_X,
    DEFAULT_MARGIN_Y,
    has_sufficient_viewport,
)
from weread_cli.rendering import graphics_render
from weread_cli.rendering.graphics_render import RenderError, validate_render_result
from weread_cli.rendering.letter_spacing import DEFAULT_LETTER_SPACING_SCALE

_PDF_META_PREFIX = b"%FAKE_RENDER_META "
_PNG_CACHE: dict[tuple[int, int], bytes] = {}
_NEXT_SYNTHETIC_PID = 900_000

RequestHook = Callable[
    [dict[str, Any]],
    Awaitable[dict[str, Any] | None] | dict[str, Any] | None,
]


def _allocate_synthetic_pid() -> int:
    """分配递增的虚拟进程标识，用于模拟长驻工作进程存活与重启切换。"""
    global _NEXT_SYNTHETIC_PID
    _NEXT_SYNTHETIC_PID += 1
    return _NEXT_SYNTHETIC_PID


def _blank_png_bytes(width: int, height: int) -> bytes:
    """生成并缓存精确像素尺寸 (width, height) 的合法透明 PNG 字节串。"""
    key = (width, height)
    cached = _PNG_CACHE.get(key)
    if cached is not None:
        return cached
    buffer = io.BytesIO()
    with Image.new("RGBA", (width, height), (0, 0, 0, 0)) as image:
        image.save(buffer, format="PNG", compress_level=1)
    data = buffer.getvalue()
    _PNG_CACHE[key] = data
    return data


def _write_png(directory: Path, page_index: int, width: int, height: int) -> None:
    """向 directory 原子写入第 page_index 页的合法 PNG 文件。"""
    path = directory / f"page-{page_index}.png"
    temporary = path.with_suffix(".tmp")
    temporary.write_bytes(_blank_png_bytes(width, height))
    temporary.replace(path)


def _write_placeholder_pdf(directory: Path, width: int, height: int, page_count: int) -> None:
    """向 directory 原子写入携带视口元数据的占位 PDF，供缓存命中后离线栅格化复用尺寸。"""
    path = directory / "chapter.pdf"
    temporary = path.with_suffix(".tmp")
    metadata = json.dumps({"width": width, "height": height, "page_count": page_count}).encode(
        "ascii"
    )
    temporary.write_bytes(b"%PDF-1.4\n" + _PDF_META_PREFIX + metadata + b"\n%%EOF\n")
    temporary.replace(path)


def _read_placeholder_pdf_meta(path: Path) -> tuple[int, int, int] | None:
    """从占位 chapter.pdf 中读取 (width, height, page_count) 元数据，非占位格式返回 None。"""
    raw = path.read_bytes()
    for line in raw.splitlines():
        if line.startswith(_PDF_META_PREFIX):
            data = json.loads(line[len(_PDF_META_PREFIX) :].decode("ascii"))
            return int(data["width"]), int(data["height"]), int(data["page_count"])
    return None


@dataclass
class _CachedFakeDocument:
    """模拟长驻子进程内存中保留的最近一次已排版文档元数据。"""

    token: str
    directory: Path
    width: int
    height: int
    page_count: int


class FakeRenderWorker:
    """确定性内存渲染适配器，实现 RenderWorker 协议并通过统一结果契约校验。"""

    def __init__(self, *, on_request: RequestHook | None = None) -> None:
        """on_request 可选拦截任意任务以模拟故障、延迟或自定义结果，返回 None 时走默认内存实现。"""
        self._lock = asyncio.Lock()
        self._pid: int | None = None
        self._cached_document: _CachedFakeDocument | None = None
        self._active_directory: str | None = None
        self._active_task: asyncio.Task[object] | None = None
        self.on_request = on_request
        self.jobs: list[dict[str, Any]] = []
        self.warm_up_count = 0
        self.close_count = 0

    @property
    def pid(self) -> int | None:
        """返回模拟长驻进程的虚拟 PID；未启动或已关闭时返回 None。"""
        return self._pid

    def _ensure_started(self) -> None:
        """按需分配虚拟 PID，模拟长驻子进程启动。"""
        if self._pid is None:
            self._pid = _allocate_synthetic_pid()

    def _reset_process_state(self) -> None:
        """清空虚拟 PID 与内存已排版文档，模拟子进程退出或被取消重建。"""
        self._pid = None
        self._cached_document = None

    async def warm_up(self) -> None:
        """标记模拟工作进程已预热并记录调用次数。"""
        async with self._lock:
            self._ensure_started()
            self.warm_up_count += 1

    def _execute_paginate(self, directory: Path, job: dict[str, Any]) -> dict[str, Any]:
        """在内存中执行确定性分页、按需写出占位 PDF 与目标页合法 PNG。"""
        width, height = int(job["width"]), int(job["height"])
        margin_y = int(job.get("margin_y", DEFAULT_MARGIN_Y))
        margin_x = int(job.get("margin_x", DEFAULT_MARGIN_X))
        if not has_sufficient_viewport(width, height, margin_x=margin_x, margin_y=margin_y):
            raise RenderError("图形排版失败，请检查本地诊断日志后重试。")
        runs = job.get("runs")
        if runs is not None and not isinstance(runs, dict):
            raise RenderError("图形排版失败，请检查本地诊断日志后重试。")
        images = job.get("images") or {}
        laid_out = layout_html(
            str(job["source"]),
            stylesheet=str(job.get("stylesheet") or ""),
            images={str(key): str(value) for key, value in images.items()},
            runs=runs,
            width=width,
            height=height,
            font_size=float(job.get("font_size", 20)),
            line_height=float(job.get("line_height", 1.6)),
            letter_spacing_scale=float(
                job.get("letter_spacing_scale", DEFAULT_LETTER_SPACING_SCALE)
            ),
        )
        if runs and not laid_out.spans:
            raise RenderError("图形排版失败，请检查本地诊断日志后重试。")
        target_pages = select_target_pages(laid_out.page_count, laid_out.spans, job)
        doc_token = uuid4().hex
        self._cached_document = _CachedFakeDocument(
            doc_token, directory, width, height, laid_out.page_count
        )
        if bool(job.get("write_pdf")):
            _write_placeholder_pdf(directory, width, height, laid_out.page_count)
        for index in target_pages:
            _write_png(directory, index, width, height)
        return {
            "page_count": laid_out.page_count,
            "spans": laid_out.spans,
            "annotations": laid_out.annotations,
            "cross_chapter_pages": laid_out.cross_chapter_pages,
            "doc_token": doc_token,
            "rasterized_pages": target_pages,
        }

    def _require_cached_document(
        self, directory: Path, doc_token: str | None
    ) -> _CachedFakeDocument:
        """校验内存中缓存的文档是否与 directory/doc_token 匹配，失配时抛出 RenderError。"""
        cached = self._cached_document
        if cached is None or cached.directory != directory:
            raise RenderError("图形排版失败，请检查本地诊断日志后重试。")
        if doc_token is not None and cached.token != doc_token:
            raise RenderError("图形排版失败，请检查本地诊断日志后重试。")
        return cached

    def _execute_export_pdf(self, directory: Path, job: dict[str, Any]) -> dict[str, Any]:
        """将内存已排版文档归档为占位 chapter.pdf（幂等）。"""
        pdf_path = directory / "chapter.pdf"
        if pdf_path.is_file():
            return {"exported": True}
        raw_token = job.get("doc_token")
        doc_token = raw_token if isinstance(raw_token, str) else None
        cached = self._require_cached_document(directory, doc_token)
        _write_placeholder_pdf(directory, cached.width, cached.height, cached.page_count)
        return {"exported": True}

    def _execute_rasterize(self, directory: Path, job: dict[str, Any]) -> dict[str, Any]:
        """从已落盘占位 PDF 或内存已排版文档生成精确尺寸 PNG。"""
        index = int(job["index"])
        pdf_path = directory / "chapter.pdf"
        if pdf_path.is_file():
            meta = _read_placeholder_pdf_meta(pdf_path)
            if meta is not None:
                width, height, page_count = meta
                if not 0 <= index < page_count:
                    raise RenderError("图形排版失败，请检查本地诊断日志后重试。")
                _write_png(directory, index, width, height)
                return {}
        raw_token = job.get("doc_token")
        doc_token = raw_token if isinstance(raw_token, str) else None
        cached = self._require_cached_document(directory, doc_token)
        if not 0 <= index < cached.page_count:
            raise RenderError("图形排版失败，请检查本地诊断日志后重试。")
        _write_png(directory, index, cached.width, cached.height)
        return {}

    async def request(self, job: dict[str, Any]) -> dict[str, Any]:
        """串行记录并执行单条渲染任务 job，结果经 JSON 往返与统一契约校验。"""
        async with self._lock:
            self._ensure_started()
            recorded = dict(job)
            self.jobs.append(recorded)
            action = str(job.get("action", ""))
            directory = Path(str(job.get("directory", "")))
            self._active_directory = str(directory)
            self._active_task = asyncio.current_task()
            try:
                # 模拟真实子进程 IPC 至少跨过一次事件循环让出，避免在 eager_task_factory 下退化为纯同步执行。
                await asyncio.sleep(0)
                custom_result: dict[str, Any] | None = None
                if self.on_request is not None:
                    hook_output = self.on_request(recorded)
                    if inspect.isawaitable(hook_output):
                        custom_result = await hook_output
                    else:
                        custom_result = hook_output
                if custom_result is not None:
                    result = custom_result
                elif action == "paginate":
                    result = self._execute_paginate(directory, job)
                elif action == "export_pdf":
                    result = self._execute_export_pdf(directory, job)
                elif action == "rasterize":
                    result = self._execute_rasterize(directory, job)
                else:
                    raise RenderError(f"不支持的渲染动作：{action}")
                try:
                    return validate_render_result(action, json.loads(json.dumps(result)))
                except (ValueError, TypeError, KeyError) as error:
                    self._reset_process_state()
                    raise RenderError("图形渲染进程返回了无效结果，请重试。") from error
            except asyncio.CancelledError:
                self._reset_process_state()
                raise
            except RenderError:
                self._reset_process_state()
                raise
            finally:
                self._active_directory = None
                self._active_task = None

    async def cancel_directory(self, directory: Path) -> None:
        """若当前有任务正在向 directory 写入，则立即取消并重置内存状态。"""
        if self._active_directory != str(directory):
            return
        task = self._active_task
        if task is not None and task is not asyncio.current_task() and not task.done():
            task.cancel()
        self._reset_process_state()

    async def close(self) -> None:
        """幂等关闭模拟工作进程：取消任意在途任务并清空内存已排版文档，与生产子进程强杀收口一致。"""
        self.close_count += 1
        task = self._active_task
        if task is not None and task is not asyncio.current_task() and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self._reset_process_state()


def track_fake_workers(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[list[FakeRenderWorker], list[dict[str, Any]]]:
    """在 RenderWorker 默认构造入口记录创建的内存执行器实例与全部下发的渲染任务。"""
    workers: list[FakeRenderWorker] = []
    sent_jobs: list[dict[str, Any]] = []

    def record_job(job: dict[str, Any]) -> None:
        """记录任务载荷并继续默认内存执行。"""
        sent_jobs.append(dict(job))

    def create_tracked() -> FakeRenderWorker:
        """构造挂载任务记录钩子的内存执行器。"""
        worker = FakeRenderWorker(on_request=record_job)
        workers.append(worker)
        return worker

    monkeypatch.setattr(graphics_render, "create_render_worker", create_tracked)
    return workers, sent_jobs
