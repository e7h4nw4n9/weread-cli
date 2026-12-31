"""受控长驻子进程排版会话，界面只持有图片路径。"""

from collections.abc import Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Literal

from weread_cli.core.positions import ContentAnchor, PageMap, PositionError, PreparedDocument
from weread_cli.rendering import render_process
from weread_cli.rendering.page_layout import LayoutColumns, spread_pages_for_index
from weread_cli.rendering.render_process import (
    GRACEFUL_CLOSE_TIMEOUT_SECONDS,
    HOMEBREW_LIB_ENV,
    RenderError,
    RenderWorker,
    RenderWorkerFactory,
    RenderWorkerProcess,
    render_environment,
    validate_render_result,
)
from weread_cli.rendering.render_spec import (
    PageRenderSpec,
    RenderFingerprint,
    build_page_map,
    iter_raw_page_images,
    page_image_path,
)
from weread_cli.rendering.session_render_cache import (
    CachedRenderEntry,
    SessionRenderWorkspace,
    is_active_render_dir,
    register_active_render_dir,
    unregister_active_render_dir,
)
from weread_cli.rendering.terminal_image import remove_sixel_derivatives


def create_render_worker() -> RenderWorker:
    """构造默认渲染执行器；委托 render_process.create_render_worker 保持单一默认入口。"""
    return render_process.create_render_worker()


class RenderSession:
    """一个章节的临时分页目录与位置映射，可独立运行或复用共享长驻渲染子进程与会话缓存。"""

    def __init__(
        self,
        cache_root: Path,
        *,
        worker: RenderWorker | None = None,
        workspace: SessionRenderWorkspace | None = None,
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
        self._spec: PageRenderSpec | None = None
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

    def page_path(self, index: int) -> Path:
        """返回第 index 页原始栅格页图在当前会话临时目录中的规范路径。"""
        return page_image_path(self.directory, index)

    def _clear_artifacts(self) -> None:
        """复用同一会话重新分页前清空旧 PDF、原始页图与 Sixel 衍生图，避免跨排版残留。"""
        (self.directory / "chapter.pdf").unlink(missing_ok=True)
        for _, path in iter_raw_page_images(self.directory):
            path.unlink(missing_ok=True)
        remove_sixel_derivatives(self.directory)
        self.cache_hit = False
        self._spec = None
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
        entry: CachedRenderEntry,
        *,
        target_anchor: ContentAnchor | None,
        landing: Literal["start", "end"],
        initial_pages: Sequence[int] | None,
        columns: LayoutColumns = 1,
    ) -> None:
        """将命中工作区缓存的 entry 的临时 PDF 及目标页位图链接到当前会话目录。"""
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
            self._workspace.materialize_page(entry, index, self.page_path(index))

    async def paginate(
        self,
        source: str | PreparedDocument,
        *,
        spec: PageRenderSpec,
        stylesheet: str,
        images: Mapping[str, Path],
        target_anchor: ContentAnchor | None = None,
        landing: Literal["start", "end"] = "start",
        initial_pages: Sequence[int] | None = None,
        columns: LayoutColumns = 1,
        write_pdf: bool = False,
        book_id: str = "",
        chapter_uid: str = "",
    ) -> int:
        """按单页渲染规格 spec 与章节输入排版；target_anchor/landing/initial_pages/columns 决定首帧直出目标页，write_pdf 控制是否当即落盘整章 PDF。"""
        if self.page_count:
            self._clear_artifacts()
        prepared = source if isinstance(source, PreparedDocument) else None
        fingerprint: RenderFingerprint | None = None
        generation: int | None = None
        if self._workspace is not None and prepared is not None:
            fingerprint = spec.fingerprint(
                revision=prepared.revision,
                stylesheet=stylesheet,
                images=images,
                book_id=book_id,
                chapter_uid=chapter_uid,
            )
            entry = self._workspace.get(fingerprint)
            if entry is not None:
                self._workspace.cancel_background()
                self.page_count = entry.page_count
                self.page_map = entry.page_map
                self.doc_token = None
                self.cache_hit = True
                self._spec = spec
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
        job = spec.paginate_job(
            source,
            stylesheet=stylesheet,
            images=images,
            target_anchor=target_anchor,
            landing=landing,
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
        self._spec = spec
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
        """返回 index 页的已完成图片，优先复用本会话与工作区缓存位图，缺失时由长驻进程按需栅格化并按需透传终端前/背景色。"""
        if not 0 <= index < self.page_count:
            raise RenderError("页码不在当前章节范围内。")
        path = self.page_path(index)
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
        if self._spec is not None and self._spec.background is not None:
            job["background"] = self._spec.background
            if self._spec.foreground:
                job["foreground"] = self._spec.foreground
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
        """只保留可见窗口与邻页 pages 的原始页图与对应 Sixel 衍生图，整章仅保留分页元数据与临时 PDF。"""
        for page_index, path in iter_raw_page_images(self.directory):
            if page_index not in pages:
                path.unlink(missing_ok=True)
        remove_sixel_derivatives(self.directory, keep_pages=pages)

    async def close(self) -> None:
        """终止针对本会话目录的在途子进程写入、关闭自有子进程（若非共享）并清理该会话的临时目录。"""
        if self._owns_worker:
            await self._worker.close()
        else:
            await self._worker.cancel_directory(self.directory)
        unregister_active_render_dir(self.directory)
        if self.directory.exists():
            self._temporary.cleanup()


__all__ = [
    "GRACEFUL_CLOSE_TIMEOUT_SECONDS",
    "HOMEBREW_LIB_ENV",
    "RenderError",
    "RenderSession",
    "RenderWorker",
    "RenderWorkerFactory",
    "RenderWorkerProcess",
    "build_page_map",
    "create_render_worker",
    "is_active_render_dir",
    "register_active_render_dir",
    "render_environment",
    "unregister_active_render_dir",
    "validate_render_result",
]
