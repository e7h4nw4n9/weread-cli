"""单次图形任务子进程，通过 JSON 输入输出与界面隔离。"""

import json
import os
import sys
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any


def rasterize(directory: Path, index: int) -> None:
    """把 directory 中 PDF 的 index 页转换为每 CSS 像素一个栅格像素。"""
    import pypdfium2 as pdfium  # type: ignore[import-untyped]

    with pdfium.PdfDocument(directory / "chapter.pdf") as document:
        page = document[index]
        bitmap = page.render(scale=4 / 3, fill_color=(0, 0, 0, 0))
        image = bitmap.to_pil()
        try:
            path = directory / f"page-{index}.png"
            temporary = path.with_suffix(".tmp")
            image.save(temporary, format="PNG")
            temporary.replace(path)
        finally:
            image.close()
            bitmap.close()
            page.close()


def main() -> None:
    """执行一份任务；原生库错误通过 JSON 返回，不让界面进程崩溃。"""
    from weread_tui.core.diagnostics import LOG_LEVEL_ENV, configure, failure, phase

    level = os.environ.get(LOG_LEVEL_ENV)
    try:
        configure(level=level)
    except ValueError:
        configure()
    try:
        job = json.load(sys.stdin)
        result: dict[str, Any] = {}
        # 原生库的导入提示和日志不能混入 stdout 上的 JSON 通信。
        with phase("render.native"), redirect_stdout(sys.stderr):
            if job["action"] == "paginate":
                from weread_tui.rendering.native_render import paginate

                count, spans, annotations, cross_chapter_pages = paginate(job)
                for index in range(min(2, count)):
                    rasterize(Path(job["directory"]), index)
                result["page_count"] = count
                result["spans"] = spans
                result["annotations"] = annotations
                result["cross_chapter_pages"] = cross_chapter_pages
            else:
                rasterize(Path(job["directory"]), int(job["index"]))
        print(json.dumps(result), flush=True)
    except Exception as error:
        failure("render.native", error)
        print(json.dumps({"error": "图形排版失败，请检查本地诊断日志。"}), flush=True)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
