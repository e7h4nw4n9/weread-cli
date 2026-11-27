"""受控子进程排版会话，界面只持有图片路径。"""

import asyncio
import json
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from weread_tui.core.annotations import Annotation
from weread_tui.core.diagnostics import LOG_LEVEL_ENV, current_level_name, failure, phase
from weread_tui.core.positions import PageMap
from weread_tui.core.positions import PageSpan
from weread_tui.core.positions import PreparedDocument


def render_environment() -> dict[str, str]:
    """返回原生子进程环境，补充 Homebrew 库路径并透传当前生效日志等级。"""
    environment = os.environ.copy()
    environment[LOG_LEVEL_ENV] = current_level_name()
    if sys.platform == "darwin":
        libraries = [path for path in ("/opt/homebrew/lib", "/usr/local/lib") if Path(path).is_dir()]
        existing = environment.get("DYLD_FALLBACK_LIBRARY_PATH", "")
        environment["DYLD_FALLBACK_LIBRARY_PATH"] = os.pathsep.join(filter(None, [existing, *libraries]))
    return environment


class RenderError(Exception):
    """图形排版未完成，可向用户显示的原因。"""


class RenderSession:
    """一个章节的 PDF 和邻页缓存，原生渲染按任务串行执行。"""

    def __init__(self, cache_root: Path) -> None:
        """cache_root 保存当前会话的临时分页文件，关闭后清理。"""
        cache_root.mkdir(parents=True, exist_ok=True)
        self._temporary = TemporaryDirectory(prefix="pages-", dir=cache_root)
        self.directory = Path(self._temporary.name)
        self.page_count = 0
        self.page_map: PageMap | None = None
        self._lock = asyncio.Lock()
        self._process: asyncio.subprocess.Process | None = None
        self._creation: asyncio.Task[asyncio.subprocess.Process] | None = None

    async def _stop_process(self, process: asyncio.subprocess.Process) -> None:
        """终止并回收 process，取消不让原生渲染继续消耗资源。"""
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        await process.wait()

    async def _run(self, job: dict[str, Any]) -> dict[str, Any]:
        """执行 job；communicate 同时排空输出，避免子进程日志堵塞。"""
        async with self._lock:
            creation = asyncio.create_task(asyncio.create_subprocess_exec(
                sys.executable, "-m", "weread_tui.rendering.render_worker",
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                env=render_environment(),
            ))
            self._creation = creation
            try:
                try:
                    process = await asyncio.shield(creation)
                except asyncio.CancelledError:
                    # 创建已交给系统时，先取得句柄才能可靠回收子进程。
                    while True:
                        try:
                            process = await asyncio.shield(creation)
                            break
                        except asyncio.CancelledError:
                            if creation.cancelled():
                                raise
                            # 连续重排会重复取消旧任务，不能取消句柄交付。
                    await self._stop_process(process)
                    raise
            except Exception as spawn_error:
                failure("render.spawn", spawn_error)
                raise RenderError("无法创建图形渲染进程，请重新打开章节。") from spawn_error
            finally:
                self._creation = None
            self._process = process
            try:
                with phase("render.worker"):
                    output, _ = await process.communicate(json.dumps({"directory": str(self.directory), **job}).encode())
                # worker 的受控异常会返回错误 JSON 并以非零状态退出。
                try:
                    envelope = json.loads(output) if output else None
                except ValueError:
                    envelope = None
                if isinstance(envelope, dict) and "error" in envelope:
                    error = RenderError("图形排版失败，请检查本地诊断日志后重试。")
                    failure("render.worker_error", error, returncode=process.returncode)
                    raise error
                if process.returncode:
                    error = RenderError("图形渲染进程异常退出，请重新打开章节。")
                    failure("render.signal" if process.returncode < 0 else "render.exit", error,
                            returncode=process.returncode)
                    raise error
                if not output:
                    error = RenderError("图形渲染进程没有返回结果，请重试。")
                    failure("render.empty", error)
                    raise error
                try:
                    result = json.loads(output)
                    if not isinstance(result, dict):
                        raise ValueError("result")
                    if job["action"] == "paginate":
                        if type(result.get("page_count")) is not int or result["page_count"] < 1:
                            raise ValueError("page_count")
                        if not isinstance(result.get("spans"), list):
                            raise ValueError("spans")
                        for span in result["spans"]:
                            PageSpan(**span)
                        raw_annotations = result.get("annotations", [])
                        if not isinstance(raw_annotations, list):
                            raise ValueError("annotations")
                        for annotation in raw_annotations:
                            Annotation(**annotation)
                        raw_cross = result.get("cross_chapter_pages", [])
                        if not isinstance(raw_cross, list) or not all(type(page) is int for page in raw_cross):
                            raise ValueError("cross_chapter_pages")
                except (ValueError, TypeError, KeyError) as result_error:
                    failure("render.result", result_error)
                    raise RenderError("图形渲染进程返回了无效结果，请重试。") from result_error
                return result
            except OSError as communication_error:
                failure("render.communication", communication_error)
                raise RenderError("图形渲染通信失败，请重新打开章节。") from communication_error
            finally:
                await self._stop_process(process)
                self._process = None

    async def paginate(self, source: str | PreparedDocument, *, stylesheet: str, images: dict[str, Path],
                       width: int, height: int, font_size: float = 20, line_height: float = 1.6,
                       foreground: str = "#000000") -> int:
        """按 source、样式、images、像素视口与 字号行距及 foreground 前景色分页并保留位置映射。"""
        prepared = source if isinstance(source, PreparedDocument) else None
        job = {
            "action": "paginate", "source": prepared.html if prepared is not None else source, "stylesheet": stylesheet,
            "images": {reference: str(path) for reference, path in images.items()}, "width": width, "height": height,
            "font_size": font_size, "line_height": line_height, "foreground": foreground,
        }
        if prepared is not None:
            job["runs"] = {run_id: run.text for run_id, run in prepared.runs.items()}
        result = await self._run(job)
        self.page_count = int(result["page_count"])
        annotations = tuple(Annotation(**item) for item in result.get("annotations", []))
        cross_chapter_pages = tuple(int(page) for page in result.get("cross_chapter_pages", []))
        self.page_map = PageMap(
            prepared.revision,
            [PageSpan(**span) for span in result["spans"]],
            annotations,
            cross_chapter_pages,
        ) if prepared is not None else None
        return self.page_count

    async def page(self, index: int) -> Path:
        """返回 index 页的已完成图片，复用本会话已生成的页面。"""
        if not 0 <= index < self.page_count:
            raise RenderError("页码不在当前章节范围内。")
        path = self.directory / f"page-{index}.png"
        if not path.is_file():
            await self._run({"action": "rasterize", "index": index})
        return path

    def keep_pages(self, pages: set[int]) -> None:
        """只保留可见窗口与邻页 pages 的栅格缓存，整章仅保留分页元数据。"""
        for path in self.directory.glob("page-*.png"):
            page_index = int(path.stem.split("-")[1])
            if page_index not in pages:
                path.unlink(missing_ok=True)

    async def close(self) -> None:
        """停止当前任务并清理该会话的 PDF 与图片。"""
        if self._creation is not None:
            process = await asyncio.shield(self._creation)
            await self._stop_process(process)
        if self._process is not None:
            await self._stop_process(self._process)
        self._temporary.cleanup()
