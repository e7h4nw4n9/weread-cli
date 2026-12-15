"""受控长驻子进程排版会话，界面只持有图片路径。"""

import asyncio
import json
import os
import sys
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any, Literal, Protocol

from weread_cli.core.annotations import Annotation
from weread_cli.core.config import DEFAULT_FONT_FAMILY, DEFAULT_MARGIN_X, DEFAULT_MARGIN_Y
from weread_cli.core.diagnostics import LOG_LEVEL_ENV, current_level_name, failure, phase
from weread_cli.core.positions import (
    ContentAnchor,
    PageMap,
    PageSpan,
    PositionError,
    PreparedDocument,
)
from weread_cli.rendering.letter_spacing import DEFAULT_LETTER_SPACING_SCALE
from weread_cli.rendering.page_layout import LayoutColumns, spread_pages_for_index

if TYPE_CHECKING:
    from weread_cli.rendering.session_render_cache import (
        CachedRenderEntry,
        RenderFingerprint,
        SessionRenderWorkspace,
    )

GRACEFUL_CLOSE_TIMEOUT_SECONDS = 1.0
_ACTIVE_RENDER_DIRS: set[Path] = set()


def register_active_render_dir(directory: Path) -> None:
    """登记当前进程正在使用的临时渲染目录 directory，避免同进程孤立目录清理误删。"""
    _ACTIVE_RENDER_DIRS.add(directory.resolve())


def unregister_active_render_dir(directory: Path) -> None:
    """注销已关闭的临时渲染目录 directory。"""
    _ACTIVE_RENDER_DIRS.discard(directory.resolve())


def is_active_render_dir(directory: Path) -> bool:
    """判断 directory 是否属于当前进程仍在使用的临时渲染目录。"""
    return directory.resolve() in _ACTIVE_RENDER_DIRS


HOMEBREW_LIB_ENV = "WEREAD_CLI_HOMEBREW_LIB"


def render_environment() -> dict[str, str]:
    """返回原生子进程环境，补充 Homebrew 库路径并透传当前生效日志等级。"""
    environment = os.environ.copy()
    environment[LOG_LEVEL_ENV] = current_level_name()
    if sys.platform == "darwin":
        candidates: list[str] = []
        # 优先采用包装脚本透传的普通环境变量，避免 macOS SIP 剥离外层 DYLD_* 变量。
        configured = environment.get(HOMEBREW_LIB_ENV, "")
        if configured:
            candidates.extend(path for path in configured.split(os.pathsep) if path)
        homebrew_prefix = environment.get("HOMEBREW_PREFIX", "")
        if homebrew_prefix:
            candidates.append(str(Path(homebrew_prefix) / "lib"))
        candidates.extend(("/opt/homebrew/lib", "/usr/local/lib"))
        existing = environment.get("DYLD_FALLBACK_LIBRARY_PATH", "")
        if existing:
            candidates.extend(path for path in existing.split(os.pathsep) if path)

        libraries: list[str] = []
        for path in candidates:
            if path not in libraries and Path(path).is_dir():
                libraries.append(path)
        if libraries:
            environment["DYLD_FALLBACK_LIBRARY_PATH"] = os.pathsep.join(libraries)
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


def validate_render_result(action: str, result: object) -> dict[str, Any]:
    """校验渲染执行器返回的 result 是否符合 action 契约，供生产与内存适配器共同遵守。"""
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


def _validate_result(action: str, output: bytes) -> dict[str, Any]:
    """解析并校验原生子进程返回的 JSON 结果 output 是否符合 action 契约。"""
    return validate_render_result(action, json.loads(output))


class RenderWorker(Protocol):
    """受控渲染执行器协议，作为原生子进程与内存分页适配器的单一渲染接缝。"""

    @property
    def pid(self) -> int | None:
        """返回当前存活工作进程 PID；无外部进程或已退出时返回 None。"""
        ...

    async def warm_up(self) -> None:
        """预热渲染执行器以隐藏首次初始化开销。"""
        ...

    async def request(self, job: dict[str, Any]) -> dict[str, Any]:
        """串行执行单条渲染任务 job 并返回通过结果契约校验的字典。"""
        ...

    async def cancel_directory(self, directory: Path) -> None:
        """取消针对 directory 的在途渲染写入，避免删除临时目录时发生竞态。"""
        ...

    async def close(self) -> None:
        """幂等停止并回收渲染执行器。"""
        ...


RenderWorkerFactory = Callable[[], RenderWorker]


class RenderWorkerProcess:
    """受控长驻原生渲染子进程句柄，串行执行任务并在取消或异常后自动回收重建。"""

    def __init__(self) -> None:
        """初始化空闲状态，首次请求或 warm_up 时按需拉起长驻子进程。"""
        self._lock = asyncio.Lock()
        self._process: asyncio.subprocess.Process | None = None
        self._creation: asyncio.Task[asyncio.subprocess.Process] | None = None
        self._busy = False
        self._active_directory: str | None = None
        self._active_task: asyncio.Task[object] | None = None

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
                with suppress(Exception):
                    process.stdin.close()
                wait_task = asyncio.create_task(process.wait())
                try:
                    await asyncio.wait_for(
                        asyncio.shield(wait_task), timeout=GRACEFUL_CLOSE_TIMEOUT_SECONDS
                    )
                    return
                except (TimeoutError, asyncio.CancelledError):
                    pass
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.kill()
        wait_task = asyncio.create_task(process.wait())
        while True:
            try:
                await asyncio.shield(wait_task)
                return
            except asyncio.CancelledError:
                if wait_task.cancelled():
                    return

    async def _discard_process(self, *, force: bool) -> None:
        """卸载并回收当前持有的子进程句柄；force 为真时直接强杀，否则先关闭输入优雅退出。"""
        process = self._process
        self._process = None
        if process is not None:
            await self._reap_process(process, force=force)

    async def _spawn_process(self) -> asyncio.subprocess.Process:
        """拉起新的长驻渲染子进程，在句柄交付期间保护取消避免孤儿子进程泄漏。"""
        creation = asyncio.create_task(
            asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "weread_cli.rendering.render_worker",
                "--persistent",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                env=render_environment(),
            )
        )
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
            self._active_directory = str(job.get("directory", ""))
            self._active_task = asyncio.current_task()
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
                        with suppress(TimeoutError):
                            await asyncio.wait_for(process.wait(), timeout=0.5)
                    returncode = process.returncode
                    await self._discard_process(force=True)
                    if returncode:
                        error = RenderError("图形渲染进程异常退出，请重新打开章节。")
                        failure(
                            "render.signal" if returncode < 0 else "render.exit",
                            error,
                            returncode=returncode,
                        )
                        raise error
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
                    failure(
                        "render.signal" if returncode < 0 else "render.exit",
                        error,
                        returncode=returncode,
                    )
                    raise error from communication_error
                failure("render.communication", communication_error)
                raise RenderError("图形渲染通信失败，请重新打开章节。") from communication_error
            finally:
                self._busy = False
                self._active_directory = None
                self._active_task = None

    async def cancel_directory(self, directory: Path) -> None:
        """若当前长驻子进程正在向 directory 写入渲染产物，立即取消在途请求并终止回收子进程，避免删目录竞态。"""
        if self._active_directory != str(directory):
            return
        task = self._active_task
        if task is not None and task is not asyncio.current_task() and not task.done():
            task.cancel()
        await self._discard_process(force=True)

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


def create_render_worker() -> RenderWorker:
    """构造默认渲染执行器；生产路径始终返回长驻原生子进程 RenderWorkerProcess。"""
    return RenderWorkerProcess()


def build_paginate_job(
    source: str | PreparedDocument,
    *,
    stylesheet: str,
    images: Mapping[str, Path],
    width: int,
    height: int,
    font_size: float = 20,
    line_height: float = 1.6,
    letter_spacing_scale: float = DEFAULT_LETTER_SPACING_SCALE,
    foreground: str = "#000000",
    background: str | None = None,
    margin_y: int = DEFAULT_MARGIN_Y,
    margin_x: int = DEFAULT_MARGIN_X,
    font_family: str = DEFAULT_FONT_FAMILY,
    target_anchor: ContentAnchor | None = None,
    landing: Literal["start", "end"] = "start",
    cell_height: int | None = None,
    initial_pages: Sequence[int] | None = None,
    columns: LayoutColumns = 1,
    write_pdf: bool = False,
) -> dict[str, Any]:
    """根据 source、stylesheet、images、视口及排版参数（含可选终端背景色 background 与首帧双页提示 columns）构造 paginate 渲染子进程 JSON 载荷。"""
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
        "letter_spacing_scale": letter_spacing_scale,
        "foreground": foreground,
        "margin_y": margin_y,
        "margin_x": margin_x,
        "font_family": font_family,
        "landing": landing,
        "write_pdf": write_pdf,
    }
    if columns == 2:
        job["columns"] = 2
    if background is not None:
        job["background"] = background
    if prepared is not None:
        job["runs"] = {run_id: run.text for run_id, run in prepared.runs.items()}
    if target_anchor is not None and (
        prepared is None or target_anchor.revision == prepared.revision
    ):
        job["target_anchor"] = {
            "run_id": target_anchor.run_id,
            "text_offset": target_anchor.text_offset,
        }
    if cell_height is not None and cell_height > 0:
        job["cell_height"] = cell_height
    if initial_pages is not None:
        job["initial_pages"] = list(initial_pages)
    return job


def build_page_map(revision: str, result: dict[str, Any]) -> PageMap:
    """将渲染子进程返回的 result 字典反序列化为绑定正文版本 revision 的 PageMap。"""
    annotations = tuple(Annotation(**item) for item in result.get("annotations", []))
    cross_chapter_pages = tuple(int(page) for page in result.get("cross_chapter_pages", []))
    return PageMap(
        revision,
        [PageSpan(**span) for span in result["spans"]],
        annotations,
        cross_chapter_pages,
    )


class RenderSession:
    """一个章节的临时分页目录与位置映射，可独立运行或复用共享长驻渲染子进程与会话缓存。"""

    def __init__(
        self,
        cache_root: Path,
        *,
        worker: RenderWorker | None = None,
        workspace: "SessionRenderWorkspace | None" = None,
        worker_factory: RenderWorkerFactory | None = None,
    ) -> None:
        """cache_root 保存临时分页文件；worker/workspace/worker_factory 可注入共享或自定义渲染执行器与会话工作区。"""
        self._workspace = workspace
        temp_root = (
            workspace.directory
            if (workspace is not None and not workspace.closed and workspace.directory.is_dir())
            else cache_root
        )
        temp_root.mkdir(parents=True, exist_ok=True)
        self._temporary = TemporaryDirectory(prefix="pages-", dir=temp_root)
        self.directory = Path(self._temporary.name)
        register_active_render_dir(self.directory)
        self.page_count = 0
        self.page_map: PageMap | None = None
        self.doc_token: str | None = None
        self.cache_hit = False
        self._fingerprint: RenderFingerprint | None = None
        self._cache_entry: CachedRenderEntry | None = None
        self._cache_generation: int | None = None
        self._last_paginate_job: dict[str, Any] | None = None
        if worker is not None:
            self._worker: RenderWorker = worker
            self._owns_worker = False
        elif workspace is not None:
            self._worker = workspace.worker
            self._owns_worker = False
        else:
            self._worker = (
                worker_factory() if worker_factory is not None else create_render_worker()
            )
            self._owns_worker = True

    @property
    def has_pdf(self) -> bool:
        """判断当前会话临时目录是否已归档完整 chapter.pdf。"""
        return (self.directory / "chapter.pdf").is_file()

    def _clear_artifacts(self) -> None:
        """复用同一会话重新分页前清空旧 PDF 与旧页位图，避免跨排版残留。"""
        (self.directory / "chapter.pdf").unlink(missing_ok=True)
        for path in self.directory.glob("page-*.png"):
            path.unlink(missing_ok=True)
        self.cache_hit = False
        self._fingerprint = None
        self._cache_entry = None
        self._cache_generation = None
        self._last_paginate_job = None

    def cancel_background(self) -> None:
        """通知关联会话工作区立即取消低优先级后台预渲染，供前台交互让路。"""
        if self._workspace is not None:
            self._workspace.cancel_background()

    async def _run(self, job: dict[str, Any]) -> dict[str, Any]:
        """向受控长驻子进程发送带会话目录的渲染任务 job，进入前先抢占取消后台预渲染。"""
        payload = {"directory": str(self.directory), **job}
        if self._workspace is not None:
            async with self._workspace.foreground_operation():
                return await self._worker.request(payload)
        return await self._worker.request(payload)

    def _materialize_cached_entry(
        self,
        entry: "CachedRenderEntry",
        *,
        target_anchor: ContentAnchor | None,
        landing: Literal["start", "end"],
        initial_pages: Sequence[int] | None,
        columns: LayoutColumns = 1,
    ) -> None:
        """将命中工作区缓存的 entry 的临时 PDF 及目标页位图（由 initial_pages、target_anchor 或 landing 及 columns 决定）链接到当前会话目录。"""
        assert self._workspace is not None
        self._workspace.materialize_pdf(entry, self.directory)
        candidates: list[int] = []
        if initial_pages is not None:
            candidates.extend(
                int(index) for index in initial_pages if 0 <= int(index) < entry.page_count
            )
        elif target_anchor is not None and entry.page_map is not None:
            with suppress(PositionError):
                candidates.extend(
                    spread_pages_for_index(
                        entry.page_map.locate(target_anchor), entry.page_count, columns
                    )
                )
        else:
            landing_page = entry.page_count - 1 if landing == "end" else 0
            candidates.extend(spread_pages_for_index(landing_page, entry.page_count, columns))
        for index in dict.fromkeys(candidates):
            self._workspace.materialize_page(entry, index, self.directory / f"page-{index}.png")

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
        letter_spacing_scale: float = DEFAULT_LETTER_SPACING_SCALE,
        foreground: str = "#000000",
        background: str | None = None,
        margin_y: int = DEFAULT_MARGIN_Y,
        margin_x: int = DEFAULT_MARGIN_X,
        font_family: str = DEFAULT_FONT_FAMILY,
        target_anchor: ContentAnchor | None = None,
        landing: Literal["start", "end"] = "start",
        cell_height: int | None = None,
        initial_pages: Sequence[int] | None = None,
        columns: LayoutColumns = 1,
        write_pdf: bool = False,
        book_id: str = "",
        chapter_uid: str = "",
    ) -> int:
        """按 source/stylesheet/images 与像素视口、静态排版参数（含可选终端背景色 background）排版；target_anchor/landing/cell_height/initial_pages/columns 决定首帧直出目标页，write_pdf 控制是否当即落盘整章 PDF，book_id/chapter_uid 参与会话缓存索引。"""
        if self.page_count:
            self._clear_artifacts()
        prepared = source if isinstance(source, PreparedDocument) else None
        fingerprint: RenderFingerprint | None = None
        generation: int | None = None
        if self._workspace is not None and prepared is not None:
            from weread_cli.rendering.session_render_cache import build_render_fingerprint

            fingerprint = build_render_fingerprint(
                revision=prepared.revision,
                stylesheet=stylesheet,
                images=images,
                width=width,
                height=height,
                font_size=font_size,
                line_height=line_height,
                letter_spacing_scale=letter_spacing_scale,
                foreground=foreground,
                background=background or "",
                book_id=book_id,
                chapter_uid=chapter_uid,
                margin_y=margin_y,
                margin_x=margin_x,
                font_family=font_family,
            )
            entry = self._workspace.get(fingerprint)
            if entry is not None:
                self._workspace.cancel_background()
                self.page_count = entry.page_count
                self.page_map = entry.page_map
                self.doc_token = None
                self.cache_hit = True
                self._fingerprint = fingerprint
                self._cache_entry = entry
                self._cache_generation = self._workspace.chapter_generation(book_id, chapter_uid)
                self._materialize_cached_entry(
                    entry,
                    target_anchor=target_anchor,
                    landing=landing,
                    initial_pages=initial_pages,
                    columns=columns,
                )
                return self.page_count
            generation = self._workspace.chapter_generation(book_id, chapter_uid)
        job = build_paginate_job(
            source,
            stylesheet=stylesheet,
            images=images,
            width=width,
            height=height,
            font_size=font_size,
            line_height=line_height,
            letter_spacing_scale=letter_spacing_scale,
            foreground=foreground,
            background=background,
            margin_y=margin_y,
            margin_x=margin_x,
            font_family=font_family,
            target_anchor=target_anchor,
            landing=landing,
            cell_height=cell_height,
            initial_pages=initial_pages,
            columns=columns,
            write_pdf=write_pdf,
        )
        self._last_paginate_job = dict(job)
        result = await self._run(job)
        self.page_count = int(result["page_count"])
        raw_token = result.get("doc_token")
        self.doc_token = raw_token if isinstance(raw_token, str) else None
        self.page_map = build_page_map(prepared.revision, result) if prepared is not None else None
        self._fingerprint = fingerprint
        self._cache_generation = generation
        if self._workspace is not None and fingerprint is not None and self.has_pdf:
            self._cache_entry = self._workspace.store(
                fingerprint,
                source_dir=self.directory,
                page_count=self.page_count,
                page_map=self.page_map,
                generation=generation,
            )
        return self.page_count

    async def _recover_missing_pdf(self, *, target_page: int | None = None) -> None:
        """当长驻子进程因取消或重启丢失内存文档且临时 chapter.pdf 尚未落盘时，重建完整 PDF 及可选 target_page 位图。"""
        if self._last_paginate_job is None:
            raise RenderError("图形排版失败，请检查本地诊断日志后重试。")
        recovery_job: dict[str, Any] = {
            **self._last_paginate_job,
            "write_pdf": True,
            "initial_pages": [target_page] if target_page is not None else [],
        }
        result = await self._run(recovery_job)
        raw_token = result.get("doc_token")
        self.doc_token = raw_token if isinstance(raw_token, str) else None

    def _sync_pdf_to_workspace(self) -> None:
        """若完整 chapter.pdf 已落盘且尚未同步到会话缓存，则写入工作区供同会话复用。"""
        if (
            self.has_pdf
            and self._workspace is not None
            and self._fingerprint is not None
            and self._cache_entry is None
        ):
            self._cache_entry = self._workspace.store(
                self._fingerprint,
                source_dir=self.directory,
                page_count=self.page_count,
                page_map=self.page_map,
                generation=self._cache_generation,
            )

    async def export_pdf(self) -> Path:
        """将子进程内存中已排版文档归档为会话临时目录下的完整 chapter.pdf（幂等）并同步至工作区缓存。"""
        path = self.directory / "chapter.pdf"
        if not path.is_file():
            job: dict[str, Any] = {"action": "export_pdf"}
            if self.doc_token is not None:
                job["doc_token"] = self.doc_token
            try:
                await self._run(job)
            except RenderError:
                if path.is_file() or self._last_paginate_job is None:
                    raise
                await self._recover_missing_pdf()
        self._sync_pdf_to_workspace()
        return path

    async def page(self, index: int) -> Path:
        """返回 index 页的已完成图片，优先复用本会话与工作区缓存位图，缺失时由长驻进程按需栅格化。"""
        if not 0 <= index < self.page_count:
            raise RenderError("页码不在当前章节范围内。")
        path = self.directory / f"page-{index}.png"
        if path.is_file():
            return path
        if (
            self._workspace is not None
            and self._cache_entry is not None
            and self._workspace.materialize_page(self._cache_entry, index, path)
        ):
            return path
        job: dict[str, Any] = {"action": "rasterize", "index": index}
        if self.doc_token is not None:
            job["doc_token"] = self.doc_token
        try:
            await self._run(job)
        except RenderError:
            if path.is_file() or self.has_pdf or self._last_paginate_job is None:
                raise
            await self._recover_missing_pdf(target_page=index)
            self._sync_pdf_to_workspace()
        if path.is_file() and self._workspace is not None and self._fingerprint is not None:
            self._workspace.publish_page(
                self._fingerprint,
                index,
                path,
                generation=self._cache_generation,
            )
        return path

    def keep_pages(self, pages: set[int]) -> None:
        """只保留可见窗口与邻页 pages 的栅格缓存，整章仅保留分页元数据与临时 PDF。"""
        for path in self.directory.glob("page-*.png"):
            page_index = int(path.stem.split("-")[1])
            if page_index not in pages:
                path.unlink(missing_ok=True)

    async def close(self) -> None:
        """终止针对本会话目录的在途子进程写入、关闭自有子进程（若非共享）并清理该会话的临时目录。"""
        if self._owns_worker:
            await self._worker.close()
        else:
            await self._worker.cancel_directory(self.directory)
        unregister_active_render_dir(self.directory)
        if self.directory.exists():
            self._temporary.cleanup()
