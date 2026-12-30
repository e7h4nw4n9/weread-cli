"""受控长驻原生渲染子进程协议、结果校验与默认子进程适配器。"""

import asyncio
import json
import os
import sys
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import Any, Protocol

from weread_cli.core.annotations import Annotation
from weread_cli.core.diagnostics import LOG_LEVEL_ENV, current_level_name, failure, phase
from weread_cli.core.positions import PageSpan

GRACEFUL_CLOSE_TIMEOUT_SECONDS = 1.0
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
