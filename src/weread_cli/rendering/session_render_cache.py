"""阅读会话期临时渲染工作区：持有共享长驻子进程、有界 LRU 临时缓存与离书彻底销毁。"""

import asyncio
import os
import shutil
from collections import OrderedDict
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from weread_cli.core.config import (
    DEFAULT_FONT_FAMILY,
    DEFAULT_MARGIN_X,
    DEFAULT_MARGIN_Y,
    has_sufficient_viewport,
)
from weread_cli.core.diagnostics import debug, warning
from weread_cli.core.positions import PageMap, PreparedDocument
from weread_cli.rendering import graphics_render
from weread_cli.rendering.graphics_render import (
    RenderError,
    RenderWorker,
    RenderWorkerFactory,
    is_active_render_dir,
    register_active_render_dir,
    unregister_active_render_dir,
)
from weread_cli.rendering.letter_spacing import DEFAULT_LETTER_SPACING_SCALE

DEFAULT_MAX_ENTRIES = 6
PRERENDER_INITIAL_PAGES: tuple[int, ...] = (0, 1)


def _is_process_alive(pid: int) -> bool:
    """检查操作系统中 pid 对应的进程是否仍然存活。"""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _session_dir_pid(name: str) -> int | None:
    """从 session-<pid>-* 格式的目录名 name 中提取所属进程 PID，无法解析返回 None。"""
    parts = name.split("-", 2)
    if len(parts) >= 3 and parts[0] == "session" and parts[1].isdigit():
        return int(parts[1])
    return None


def cleanup_orphan_render_dirs(render_root: Path) -> int:
    """清理 render_root 下历史异常退出遗留的孤立临时渲染目录，跳过活跃进程与同进程目录。"""
    if not render_root.is_dir():
        return 0
    removed = 0
    current_pid = os.getpid()
    for child in list(render_root.iterdir()):
        if not child.is_dir():
            continue
        name = child.name
        if not name.startswith(("session-", "pages-")):
            continue
        if is_active_render_dir(child):
            continue
        owner_pid = _session_dir_pid(name)
        if owner_pid is not None and owner_pid != current_pid and _is_process_alive(owner_pid):
            continue
        shutil.rmtree(child, ignore_errors=True)
        if not child.exists():
            removed += 1
    if removed:
        debug("render.workspace.orphans_cleaned", removed=removed)
    return removed


def images_fingerprint(images: Mapping[str, Path]) -> str:
    """为排版使用的插图映射 images 计算稳定摘要，确保图片增删或内容变化均区分缓存条目。"""
    digest = sha256()
    for reference, path in sorted(images.items()):
        digest.update(reference.encode("utf-8"))
        digest.update(b"\0")
        if path.is_file():
            digest.update(sha256(path.read_bytes()).hexdigest().encode("ascii"))
        else:
            digest.update(str(path).encode("utf-8"))
        digest.update(b"\n")
    return digest.hexdigest()


def _link_or_copy(source: Path, destination: Path) -> None:
    """将 source 以硬链接原子发布到 destination，不支持硬链接时回退复制。"""
    if destination.exists():
        return
    temporary = destination.with_name(f".{destination.name}.{uuid4().hex}.tmp")
    try:
        os.link(source, temporary)
    except OSError:
        shutil.copy2(source, temporary)
    try:
        temporary.replace(destination)
    except OSError:
        temporary.unlink(missing_ok=True)
        raise


@dataclass(frozen=True)
class RenderFingerprint:
    """严格区分单次阅读会话中章节排版结果的不可变指纹。"""

    revision: str
    stylesheet_digest: str
    images_digest: str
    width: int
    height: int
    font_size: float
    line_height: float
    foreground: str
    background: str = ""
    book_id: str = ""
    chapter_uid: str = ""
    letter_spacing_scale: float = DEFAULT_LETTER_SPACING_SCALE
    margin_y: int = DEFAULT_MARGIN_Y
    margin_x: int = DEFAULT_MARGIN_X
    font_family: str = DEFAULT_FONT_FAMILY


def build_render_fingerprint(
    *,
    revision: str,
    stylesheet: str,
    images: Mapping[str, Path],
    width: int,
    height: int,
    font_size: float,
    line_height: float,
    foreground: str,
    background: str = "",
    book_id: str = "",
    chapter_uid: str = "",
    letter_spacing_scale: float = DEFAULT_LETTER_SPACING_SCALE,
    margin_y: int = DEFAULT_MARGIN_Y,
    margin_x: int = DEFAULT_MARGIN_X,
    font_family: str = DEFAULT_FONT_FAMILY,
) -> RenderFingerprint:
    """根据正文版本、样式、插图、视口、字号、行距、阅读字间距倍率、页边距、正文字体、前景色与背景色构造严格排版指纹。"""
    return RenderFingerprint(
        revision=revision,
        stylesheet_digest=sha256(stylesheet.encode("utf-8")).hexdigest(),
        images_digest=images_fingerprint(images),
        width=int(width),
        height=int(height),
        font_size=round(float(font_size), 4),
        line_height=round(float(line_height), 4),
        foreground=foreground,
        background=background,
        book_id=book_id,
        chapter_uid=chapter_uid,
        letter_spacing_scale=round(float(letter_spacing_scale), 4),
        margin_y=int(margin_y),
        margin_x=int(margin_x),
        font_family=font_family,
    )


@dataclass
class CachedRenderEntry:
    """单次阅读会话中某章节排版的临时缓存条目，仅存活于会话临时目录内。"""

    fingerprint: RenderFingerprint
    directory: Path
    page_count: int
    page_map: PageMap | None

    @property
    def has_pdf(self) -> bool:
        """判断当前缓存条目目录中是否包含完整临时 chapter.pdf。"""
        return (self.directory / "chapter.pdf").is_file()


class SessionRenderWorkspace:
    """绑定单次书籍阅读生命周期的会话渲染工作区，离书或退出时彻底销毁全部渲染产物。"""

    def __init__(
        self,
        render_root: Path,
        *,
        max_entries: int = DEFAULT_MAX_ENTRIES,
        worker: RenderWorker | None = None,
        worker_factory: RenderWorkerFactory | None = None,
    ) -> None:
        """render_root 存放会话临时目录，max_entries 限制有界缓存容量，worker/worker_factory 可注入自定义渲染执行器。"""
        self.render_root = render_root
        self.render_root.mkdir(parents=True, exist_ok=True)
        cleanup_orphan_render_dirs(self.render_root)
        self.max_entries = max(1, max_entries)
        self._temporary = TemporaryDirectory(prefix=f"session-{os.getpid()}-", dir=self.render_root)
        self.directory = Path(self._temporary.name)
        register_active_render_dir(self.directory)
        self._entries_dir = self.directory / "entries"
        self._entries_dir.mkdir(parents=True, exist_ok=True)
        self._entries: OrderedDict[RenderFingerprint, CachedRenderEntry] = OrderedDict()
        self._chapter_versions: dict[tuple[str, str], int] = {}
        self._counter = 0
        if worker is not None:
            self.worker: RenderWorker = worker
        elif worker_factory is not None:
            self.worker = worker_factory()
        else:
            self.worker = graphics_render.create_render_worker()
        self._closed = False
        self._close_lock = asyncio.Lock()
        self._warmup_task: asyncio.Task[object] | None = None
        self._prerender_task: asyncio.Task[object] | None = None
        self._foreground_requests = 0

    @property
    def closed(self) -> bool:
        """返回当前会话渲染工作区是否已关闭。"""
        return self._closed

    @property
    def foreground_busy(self) -> bool:
        """返回当前是否存在正在执行的前台渲染任务。"""
        return self._foreground_requests > 0

    @property
    def entry_count(self) -> int:
        """返回当前工作区中缓存的有效排版条目数量。"""
        return len(self._entries)

    def chapter_generation(self, book_id: str, chapter_uid: str) -> int:
        """返回 book_id/chapter_uid 当前失效代次，防止旧排版任务在强刷后回写陈旧条目。"""
        return self._chapter_versions.get((book_id, chapter_uid), 0)

    def has_entry(self, fingerprint: RenderFingerprint) -> bool:
        """检查 fingerprint 是否已存在有效缓存条目（不改变 LRU 顺序）。"""
        if self._closed:
            return False
        entry = self._entries.get(fingerprint)
        return entry is not None and entry.directory.is_dir() and entry.has_pdf

    def get(self, fingerprint: RenderFingerprint) -> CachedRenderEntry | None:
        """查询 fingerprint 对应的有效缓存条目并刷新 LRU 顺序，未命中或已失效返回 None。"""
        if self._closed:
            return None
        entry = self._entries.get(fingerprint)
        if entry is None:
            return None
        if not entry.directory.is_dir() or not entry.has_pdf:
            self._entries.pop(fingerprint, None)
            shutil.rmtree(entry.directory, ignore_errors=True)
            return None
        self._entries.move_to_end(fingerprint)
        return entry

    def store(
        self,
        fingerprint: RenderFingerprint,
        *,
        source_dir: Path,
        page_count: int,
        page_map: PageMap | None,
        generation: int | None = None,
    ) -> CachedRenderEntry | None:
        """将 source_dir 中已生成的完整 chapter.pdf、page_count 与 page_map 按 fingerprint 写入有界 LRU 缓存；generation 不匹配当前失效代次时拒绝回写。"""
        if self._closed:
            return None
        if generation is not None and generation != self.chapter_generation(
            fingerprint.book_id, fingerprint.chapter_uid
        ):
            return None
        source_pdf = source_dir / "chapter.pdf"
        if not source_pdf.is_file():
            return None
        existing = self._entries.get(fingerprint)
        if existing is not None and existing.directory.is_dir():
            entry_dir = existing.directory
            entry = CachedRenderEntry(fingerprint, entry_dir, page_count, page_map)
        else:
            entry_dir = self._entries_dir / f"entry-{self._counter}"
            self._counter += 1
            entry_dir.mkdir(parents=True, exist_ok=True)
            entry = CachedRenderEntry(fingerprint, entry_dir, page_count, page_map)
        _link_or_copy(source_pdf, entry_dir / "chapter.pdf")
        for page_png in source_dir.glob("page-*.png"):
            _link_or_copy(page_png, entry_dir / page_png.name)
        self._entries[fingerprint] = entry
        self._entries.move_to_end(fingerprint)
        while len(self._entries) > self.max_entries:
            _, evicted = self._entries.popitem(last=False)
            shutil.rmtree(evicted.directory, ignore_errors=True)
        return entry

    def publish_page(
        self,
        fingerprint: RenderFingerprint,
        page_index: int,
        source_path: Path,
        *,
        generation: int | None = None,
    ) -> None:
        """将新栅格化的第 page_index 页位图 source_path 同步入 fingerprint 对应的会话缓存条目；generation 过期时忽略回写。"""
        if self._closed or not source_path.is_file():
            return
        if generation is not None and generation != self.chapter_generation(
            fingerprint.book_id, fingerprint.chapter_uid
        ):
            return
        entry = self._entries.get(fingerprint)
        if entry is None or not entry.directory.is_dir():
            return
        _link_or_copy(source_path, entry.directory / f"page-{page_index}.png")
        self._entries.move_to_end(fingerprint)

    def materialize_pdf(self, entry: CachedRenderEntry, target_dir: Path) -> bool:
        """将缓存条目 entry 中的 chapter.pdf 链接到目标渲染会话目录 target_dir。"""
        source_pdf = entry.directory / "chapter.pdf"
        if self._closed or not source_pdf.is_file():
            return False
        _link_or_copy(source_pdf, target_dir / "chapter.pdf")
        return True

    def materialize_page(
        self, entry: CachedRenderEntry, page_index: int, target_path: Path
    ) -> bool:
        """若缓存条目 entry 已保存第 page_index 页位图，则原子链接到 target_path 并返回 True。"""
        source_png = entry.directory / f"page-{page_index}.png"
        if self._closed or not source_png.is_file():
            return False
        _link_or_copy(source_png, target_path)
        return True

    def invalidate_chapter(self, book_id: str, chapter_uid: str) -> int:
        """主动失效 book_id/chapter_uid 的全部会话渲染条目并递增失效代次，供 r 强制刷新调用。"""
        key = (book_id, chapter_uid)
        self._chapter_versions[key] = self._chapter_versions.get(key, 0) + 1
        targets = [
            fingerprint
            for fingerprint in self._entries
            if fingerprint.book_id == book_id and fingerprint.chapter_uid == chapter_uid
        ]
        for fingerprint in targets:
            entry = self._entries.pop(fingerprint, None)
            if entry is not None:
                shutil.rmtree(entry.directory, ignore_errors=True)
        return len(targets)

    def cancel_background(self) -> None:
        """立即请求取消正在运行的低优先级后台预渲染任务，供前台操作第一时间抢占让路。"""
        task = self._prerender_task
        if task is not None and not task.done():
            task.cancel()

    async def preempt_background(self) -> None:
        """取消并等待进行中的后台预渲染收口，确保前台任务立即获得空闲渲染子进程。"""
        task = self._prerender_task
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    @asynccontextmanager
    async def foreground_operation(self) -> AsyncIterator[None]:
        """标记前台渲染占用并在进入前抢占取消任意后台预渲染任务。"""
        self._foreground_requests += 1
        try:
            await self.preempt_background()
            yield
        finally:
            self._foreground_requests -= 1

    async def prerender_chapter(
        self,
        prepared: PreparedDocument,
        *,
        book_id: str,
        chapter_uid: str,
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
        initial_pages: Sequence[int] = PRERENDER_INITIAL_PAGES,
    ) -> bool:
        """低优先级将 prepared 按视口与排版参数（含页边距、正文字体与终端背景色）预渲染写入会话缓存，遇前台占用或失败静默让路。"""
        if (
            self._closed
            or self.foreground_busy
            or not has_sufficient_viewport(width, height, margin_x=margin_x, margin_y=margin_y)
        ):
            return False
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
        if self.has_entry(fingerprint):
            return True
        current = asyncio.current_task()
        if (
            self._prerender_task is not None
            and self._prerender_task is not current
            and not self._prerender_task.done()
        ):
            self._prerender_task.cancel()
            await asyncio.gather(self._prerender_task, return_exceptions=True)
        if self._closed or self.foreground_busy:
            return False
        generation = self.chapter_generation(book_id, chapter_uid)
        self._prerender_task = current
        staging = TemporaryDirectory(prefix="prerender-", dir=self.directory)
        try:
            if (
                self._closed
                or self.foreground_busy
                or generation != self.chapter_generation(book_id, chapter_uid)
            ):
                return False
            from weread_cli.rendering.graphics_render import build_page_map, build_paginate_job

            job = {
                "directory": staging.name,
                **build_paginate_job(
                    prepared,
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
                    landing="start",
                    initial_pages=initial_pages,
                    write_pdf=True,
                ),
            }
            result = await self.worker.request(job)
            if (
                self._closed
                or self.foreground_busy
                or generation != self.chapter_generation(book_id, chapter_uid)
            ):
                return False
            page_map = build_page_map(prepared.revision, result)
            entry = self.store(
                fingerprint,
                source_dir=Path(staging.name),
                page_count=int(result["page_count"]),
                page_map=page_map,
                generation=generation,
            )
            if entry is not None:
                debug(
                    "render.prerender.completed",
                    book_id=book_id,
                    chapter_uid=chapter_uid,
                    page_count=entry.page_count,
                )
                return True
            return False
        except asyncio.CancelledError:
            raise
        except (RenderError, OSError, ValueError, TypeError, KeyError) as error:
            warning(
                "render.prerender.failed",
                book_id=book_id,
                chapter_uid=chapter_uid,
                exception=type(error).__name__,
            )
            return False
        finally:
            if self._prerender_task is current:
                self._prerender_task = None
            if Path(staging.name).exists():
                staging.cleanup()

    async def warm_up(self) -> None:
        """异步预启动长驻渲染子进程以隐藏首次原生库导入耗时，失败仅记录脱敏告警。"""
        if self._closed:
            return
        current = asyncio.current_task()
        self._warmup_task = current
        try:
            await self.worker.warm_up()
            if self._closed:
                await self.worker.close()
        except RenderError as error:
            warning("render.warmup.failed", exception=type(error).__name__)
        finally:
            if self._warmup_task is current:
                self._warmup_task = None

    async def close(self) -> None:
        """幂等关闭预热任务、后台预渲染、长驻渲染子进程并彻底删除整个会话临时渲染目录。"""
        self._closed = True
        async with self._close_lock:
            warmup = self._warmup_task
            if warmup is not None and not warmup.done() and warmup is not asyncio.current_task():
                warmup.cancel()
                await asyncio.gather(warmup, return_exceptions=True)
            await self.preempt_background()
            await self.worker.close()
            self._entries.clear()
            unregister_active_render_dir(self.directory)
            if self.directory.exists():
                self._temporary.cleanup()
