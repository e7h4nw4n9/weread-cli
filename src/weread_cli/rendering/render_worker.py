"""受控图形任务子进程，支持单次与长驻逐行 JSON 协议以与界面隔离。"""

import json
import os
import sys
from collections.abc import Sequence
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

PNG_COMPRESS_LEVEL = 1
ERROR_MESSAGE = "图形排版失败，请检查本地诊断日志。"


def rasterize_pdf_pages(
    source: Path | bytes, directory: Path, page_indices: Sequence[int], *, sliced: bool = False
) -> None:
    """将 PDF source 中的 page_indices 页栅格化保存到 directory；sliced 表示 source 仅含切片后的目标页。"""
    import pypdfium2 as pdfium  # type: ignore[import-untyped]

    with pdfium.PdfDocument(source) as pdf:
        for position, target_index in enumerate(page_indices):
            pdf_index = position if sliced else target_index
            page = pdf[pdf_index]
            bitmap = page.render(scale=4 / 3, fill_color=(0, 0, 0, 0))
            image = bitmap.to_pil()
            try:
                path = directory / f"page-{target_index}.png"
                temporary = path.with_suffix(".tmp")
                image.save(temporary, format="PNG", compress_level=PNG_COMPRESS_LEVEL)
                temporary.replace(path)
            finally:
                image.close()
                bitmap.close()
                page.close()


def rasterize(directory: Path, index: int) -> None:
    """把 directory 中 chapter.pdf 的 index 页转换为每 CSS 像素一个栅格像素。"""
    rasterize_pdf_pages(directory / "chapter.pdf", directory, [index])


def _configure_logging() -> None:
    """按环境变量同步子进程诊断日志等级。"""
    from weread_cli.core.diagnostics import LOG_LEVEL_ENV, configure

    level = os.environ.get(LOG_LEVEL_ENV)
    try:
        configure(level=level)
    except ValueError:
        configure()


def _execute(job: dict[str, Any], *, persistent: bool) -> dict[str, Any]:
    """执行单条渲染任务 job；persistent 决定是否延迟写出完整 PDF 并复用内存文档。"""
    action = job["action"]
    directory = Path(job["directory"])
    if action == "paginate":
        from weread_cli.rendering.native_render import paginate

        write_full_pdf = bool(job["write_pdf"]) if "write_pdf" in job else not persistent
        return paginate(job, write_full_pdf=write_full_pdf)
    if action == "export_pdf":
        from weread_cli.rendering.native_render import export_pdf

        doc_token = job.get("doc_token")
        exported = export_pdf(directory, str(doc_token) if isinstance(doc_token, str) else None)
        return {"exported": exported}
    if action == "rasterize":
        index = int(job["index"])
        doc_token = job.get("doc_token")
        if (directory / "chapter.pdf").is_file() or not isinstance(doc_token, str):
            rasterize(directory, index)
        else:
            from weread_cli.rendering.native_render import rasterize_cached_page

            rasterize_cached_page(directory, index, doc_token)
        return {}
    raise ValueError(f"不支持的渲染动作：{action}")


def _run_persistent() -> None:
    """长驻逐行读取 JSON 任务并输出单行 JSON 结果，EOF 后正常退出。"""
    from weread_cli.core.diagnostics import failure, phase

    # 预热原生库导入，将固定导入耗时移出首次分页请求；屏蔽原生库对 stdout 的杂音。
    with redirect_stdout(sys.stderr):
        import pypdfium2 as _pdfium  # noqa: F401  # type: ignore[import-untyped]

        import weread_cli.rendering.native_render as _native_render  # noqa: F401

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            job = json.loads(line)
            if not isinstance(job, dict):
                raise ValueError("渲染任务必须是 JSON 对象。")
            with phase("render.native"), redirect_stdout(sys.stderr):
                result = _execute(job, persistent=True)
            print(json.dumps(result), flush=True)
        except Exception as error:
            failure("render.native", error)
            print(json.dumps({"error": ERROR_MESSAGE}), flush=True)


def main(argv: Sequence[str] | None = None) -> None:
    """按 argv 启动长驻循环或单次任务；原生库错误通过 JSON 返回，不让界面进程崩溃。"""
    from weread_cli.core.diagnostics import failure, phase

    _configure_logging()
    args = list(sys.argv[1:] if argv is None else argv)
    if "--persistent" in args:
        _run_persistent()
        return
    try:
        job = json.load(sys.stdin)
        # 原生库的导入提示和日志不能混入 stdout 上的 JSON 通信。
        with phase("render.native"), redirect_stdout(sys.stderr):
            result = _execute(job, persistent=False)
        print(json.dumps(result), flush=True)
    except Exception as error:
        failure("render.native", error)
        print(json.dumps({"error": ERROR_MESSAGE}), flush=True)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
