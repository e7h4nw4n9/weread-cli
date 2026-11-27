"""受控长驻子进程排版会话，界面只持有图片路径。"""

import asyncio
from collections.abc import Sequence
import json
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Literal

from weread_tui.core.annotations import Annotation
from weread_tui.core.diagnostics import LOG_LEVEL_ENV, current_level_name, failure, phase
from weread_tui.core.positions import ContentAnchor
from weread_tui.core.positions import PageMap
from weread_tui.core.positions import PageSpan
from weread_tui.core.positions import PreparedDocument

GRACEFUL_CLOSE_TIMEOUT_SECONDS = 1.0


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


async def _read_response_line(reader: asyncio.StreamReader) -> bytes:
    """按行读取长驻子进程 JSON 响应，不受 StreamReader 默认 64KB 缓冲上限限制。"""
    chunks: list[bytes] = []
    while True:
        try:
            chunks.append(await reader.readuntil(b"\n"))
            return b"".join(chunks)
        except asyncio.LimitOverrunError as error:
            chunks.append(await reader.readexactly(error.consumed))
        except asyncio.IncompleteReadError as error:
            chunks.append(error.partial)
            return b"".join(chunks)


def _validate_result(action: str, output: bytes) -> dict[str, Any]:
    """解析并校验原生子进程返回的 JSON 结果 output 是否符合 action 契约。"""
    result = json.loads(output)
    if not isinstance(result, dict):
        raise ValueError("result")
    if action == "paginate":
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
    return result


class RenderWorkerProcess:
    """受控长驻原生渲染子进程句柄，串行执行任务并在取消或异常后自动回收重建。"""

    def __init__(self) -> None:
        """初始化空闲状态，首次请求或 warm_up 时按需拉起长驻子进程。"""
        self._lock = asyncio.Lock()
        self._process: asyncio.subprocess.Process | None = None
        self._creation: asyncio.Task[asyncio.subprocess.Process] | None = None
        self._busy = False

    @property
    def pid(self) -> int | None:
        """返回当前存活长驻子进程的 PID；未启动或已退出时返回 None。"""
        if self._process is not None and self._process.returncode is None:
            return self._process.pid
        return None

    async def _reap_process(self, process: asyncio.subprocess.Process, *, force: bool) -> None:
        """终止并回收 process；force 为假时优先关闭 stdin 等待正常退出，避免中断仍留僵尸进程。"""
        if process.returncode is None:
            if not force and process.stdin is not None:
                try:
                    process.stdin.close()
                except Exception:
                    pass
                wait_task = asyncio.create_task(process.wait())
                try:
                    await asyncio.wait_for(asyncio.shield(wait_task), timeout=GRACEFUL_CLOSE_TIMEOUT_SECONDS)
                    return
                except (TimeoutError, asyncio.CancelledError):
                    pass
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
        wait_task = asyncio.create_task(process.wait())
        while True:
            try:
                await asyncio.shield(wait_task)
                return
            except asyncio.CancelledError:
                if wait_task.cancelled():
                    return

    async def _discard_process(self, *, force: bool) -> None:
        """卸载并回收当前持有的子进程句柄。"""
        process = self._process
        self._process = None
        if process is not None:
            await self._reap_process(process, force=force)

    async def _spawn_process(self) -> asyncio.subprocess.Process:
        """拉起新的长驻渲染子进程，在句柄交付期间保护取消避免孤儿子进程泄漏。"""
        creation = asyncio.create_task(asyncio.create_subprocess_exec(
            sys.executable, "-m", "weread_tui.rendering.render_worker", "--persistent",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            env=render_environment(),
        ))
        self._creation = creation
        try:
            try:
                return await asyncio.shield(creation)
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
                await self._reap_process(process, force=True)
                raise
        except asyncio.CancelledError:
            raise
        except Exception as spawn_error:
            failure("render.spawn", spawn_error)
            raise RenderError("无法创建图形渲染进程，请重新打开章节。") from spawn_error
        finally:
            if self._creation is creation:
                self._creation = None

    async def _ensure_process(self) -> asyncio.subprocess.Process:
        """返回健康存活的长驻子进程；若未启动或已退出则先回收再拉起新进程。"""
        if self._process is not None:
            stdin = self._process.stdin
            if self._process.returncode is None and (stdin is None or not stdin.is_closing()):
                return self._process
            await self._discard_process(force=True)
        process = await self._spawn_process()
        self._process = process
        return process

    async def warm_up(self) -> None:
        """预启动长驻渲染子进程以隐藏原生库导入耗时。"""
        async with self._lock:
            await self._ensure_process()

    async def request(self, job: dict[str, Any]) -> dict[str, Any]:
        """向长驻子进程发送单条 JSON 任务 job；异常或取消后自动回收，下次任务透明重建。"""
        async with self._lock:
            process = await self._ensure_process()
            stdin, stdout = process.stdin, process.stdout
            if stdin is None or stdout is None:
                await self._discard_process(force=True)
                error = RenderError("图形渲染通信失败，请重新打开章节。")
                failure("render.communication", error)
                raise error
            self._busy = True
            try:
                with phase("render.worker"):
                    stdin.write((json.dumps(job) + "\n").encode())
                    await stdin.drain()
                    raw_line = await _read_response_line(stdout)
                output = raw_line.strip()
                try:
                    envelope = json.loads(output) if output else None
                except ValueError:
                    envelope = None
                if isinstance(envelope, dict) and "error" in envelope:
                    returncode = process.returncode
                    await self._discard_process(force=True)
                    error = RenderError("图形排版失败，请检查本地诊断日志后重试。")
                    failure("render.worker_error", error, returncode=returncode)
                    raise error
                if not raw_line.endswith(b"\n"):
                    # 读到 EOF 而无换行，说明子进程已结束或即将结束，先取准退出码并回收句柄。
                    if process.returncode is None:
                        try:
                            await asyncio.wait_for(process.wait(), timeout=0.5)
                        except TimeoutError:
                            pass
                    returncode = process.returncode
                    await self._discard_process(force=True)
                    if returncode:
                        error = RenderError("图形渲染进程异常退出，请重新打开章节。")
                        failure("render.signal" if returncode < 0 else "render.exit", error, returncode=returncode)
                        raise error
                    if not output:
                        error = RenderError("图形渲染进程没有返回结果，请重试。")
                        failure("render.empty", error)
                        raise error
                    try:
                        return _validate_result(str(job.get("action", "")), output)
                    except (ValueError, TypeError, KeyError) as result_error:
                        failure("render.result", result_error)
                        raise RenderError("图形渲染进程返回了无效结果，请重试。") from result_error
                if not output:
                    await self._discard_process(force=True)
                    error = RenderError("图形渲染进程没有返回结果，请重试。")
                    failure("render.empty", error)
                    raise error
                try:
                    return _validate_result(str(job.get("action", "")), output)
                except (ValueError, TypeError, KeyError) as result_error:
                    await self._discard_process(force=True)
                    failure("render.result", result_error)
                    raise RenderError("图形渲染进程返回了无效结果，请重试。") from result_error
            except asyncio.CancelledError:
                await self._discard_process(force=True)
                raise
            except OSError as communication_error:
                returncode = process.returncode
                await self._discard_process(force=True)
                if returncode:
                    error = RenderError("图形渲染进程异常退出，请重新打开章节。")
                    failure("render.signal" if returncode < 0 else "render.exit", error, returncode=returncode)
                    raise error from communication_error
                failure("render.communication", communication_error)
                raise RenderError("图形渲染通信失败，请重新打开章节。") from communication_error
            finally:
                self._busy = False

    async def close(self) -> None:
        """停止并回收当前长驻子进程；正在创建句柄时先等待交付再终止回收。"""
        if self._creation is not None:
            creation = self._creation
            while True:
                try:
                    process = await asyncio.shield(creation)
                    break
                except asyncio.CancelledError:
                    if creation.cancelled():
                        process = None
                        break
                except Exception:
                    process = None
                    break
            if process is not None:
                await self._reap_process(process, force=True)
        await self._discard_process(force=self._busy)


class RenderSession:
    """一个章节的临时分页目录与位置映射，可独立运行或复用共享长驻渲染子进程。"""

    def __init__(self, cache_root: Path, *, worker: RenderWorkerProcess | None = None) -> None:
        """cache_root 保存临时分页文件；worker 可传入共享长驻子进程，未传时创建独立进程。"""
        cache_root.mkdir(parents=True, exist_ok=True)
        self._temporary = TemporaryDirectory(prefix="pages-", dir=cache_root)
        self.directory = Path(self._temporary.name)
        self.page_count = 0
        self.page_map: PageMap | None = None
        self.doc_token: str | None = None
        self._worker = worker if worker is not None else RenderWorkerProcess()
        self._owns_worker = worker is None

    @property
    def has_pdf(self) -> bool:
        """判断当前会话临时目录是否已归档完整 chapter.pdf。"""
        return (self.directory / "chapter.pdf").is_file()

    def _clear_artifacts(self) -> None:
        """复用同一会话重新分页前清空旧 PDF 与旧页位图，避免跨排版残留。"""
        (self.directory / "chapter.pdf").unlink(missing_ok=True)
        for path in self.directory.glob("page-*.png"):
            path.unlink(missing_ok=True)

    async def _run(self, job: dict[str, Any]) -> dict[str, Any]:
        """向受控长驻子进程发送带会话目录的渲染任务 job。"""
        return await self._worker.request({"directory": str(self.directory), **job})

    async def paginate(
        self,
        source: str | PreparedDocument,
        *,
        stylesheet: str,
        images: dict[str, Path],
        width: int,
        height: int,
        font_size: float = 20,
        line_height: float = 1.6,
        foreground: str = "#000000",
        target_anchor: ContentAnchor | None = None,
        landing: Literal["start", "end"] = "start",
        cell_height: int | None = None,
        initial_pages: Sequence[int] | None = None,
        write_pdf: bool = False,
    ) -> int:
        """按 source/样式/images/视口排版并切片直出目标可见页，返回总页数并保留位置映射。"""
        if self.page_count:
            self._clear_artifacts()
        prepared = source if isinstance(source, PreparedDocument) else None
        job: dict[str, Any] = {
            "action": "paginate",
            "source": prepared.html if prepared is not None else source,
            "stylesheet": stylesheet,
            "images": {reference: str(path) for reference, path in images.items()},
            "width": width,
            "height": height,
            "font_size": font_size,
            "line_height": line_height,
            "foreground": foreground,
            "landing": landing,
            "write_pdf": write_pdf,
        }
        if prepared is not None:
            job["runs"] = {run_id: run.text for run_id, run in prepared.runs.items()}
        if target_anchor is not None and (prepared is None or target_anchor.revision == prepared.revision):
            job["target_anchor"] = {
                "run_id": target_anchor.run_id,
                "text_offset": target_anchor.text_offset,
            }
        if cell_height is not None and cell_height > 0:
            job["cell_height"] = cell_height
        if initial_pages is not None:
            job["initial_pages"] = list(initial_pages)
        result = await self._run(job)
        self.page_count = int(result["page_count"])
        raw_token = result.get("doc_token")
        self.doc_token = raw_token if isinstance(raw_token, str) else None
        annotations = tuple(Annotation(**item) for item in result.get("annotations", []))
        cross_chapter_pages = tuple(int(page) for page in result.get("cross_chapter_pages", []))
        self.page_map = PageMap(
            prepared.revision,
            [PageSpan(**span) for span in result["spans"]],
            annotations,
            cross_chapter_pages,
        ) if prepared is not None else None
        return self.page_count

    async def export_pdf(self) -> Path:
        """将子进程内存中已排版文档归档为会话临时目录下的完整 chapter.pdf（幂等）。"""
        path = self.directory / "chapter.pdf"
        if not path.is_file():
            job: dict[str, Any] = {"action": "export_pdf"}
            if self.doc_token is not None:
                job["doc_token"] = self.doc_token
            await self._run(job)
        return path

    async def page(self, index: int) -> Path:
        """返回 index 页的已完成图片，优先复用已生成位图，缺失时由长驻进程按需栅格化。"""
        if not 0 <= index < self.page_count:
            raise RenderError("页码不在当前章节范围内。")
        path = self.directory / f"page-{index}.png"
        if not path.is_file():
            job: dict[str, Any] = {"action": "rasterize", "index": index}
            if self.doc_token is not None:
                job["doc_token"] = self.doc_token
            await self._run(job)
        return path

    def keep_pages(self, pages: set[int]) -> None:
        """只保留可见窗口与邻页 pages 的栅格缓存，整章仅保留分页元数据与临时 PDF。"""
        for path in self.directory.glob("page-*.png"):
            page_index = int(path.stem.split("-")[1])
            if page_index not in pages:
                path.unlink(missing_ok=True)

    async def close(self) -> None:
        """关闭自有子进程（若非共享）并清理该会话的临时目录。"""
        if self._owns_worker:
            await self._worker.close()
        self._temporary.cleanup()
