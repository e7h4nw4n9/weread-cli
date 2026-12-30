"""受控图形任务子进程，支持单次与长驻逐行 JSON 协议及暗底光栅化亮度校准以与界面隔离。"""

import json
import math
import os
import sys
from collections.abc import Sequence
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

from PIL import Image

from weread_cli.rendering.color_contrast import relative_luminance

PNG_COMPRESS_LEVEL = 1
ERROR_MESSAGE = "图形排版失败，请检查本地诊断日志。"
# 仅在终端背景 WCAG 相对亮度严格小于 0.2（深色终端）时触发温和 alpha 提亮。
DARK_BACKGROUND_LUMINANCE_THRESHOLD = 0.2
DARK_BACKGROUND_ALPHA_GAMMA = 0.72
_DARK_BG_ALPHA_LUT: tuple[int, ...] = tuple(
    0
    if alpha == 0
    else 255
    if alpha == 255
    else max(1, min(254, round(((alpha / 255.0) ** DARK_BACKGROUND_ALPHA_GAMMA) * 255.0)))
    for alpha in range(256)
)
_IDENTITY_MATRIX: tuple[float, float, float, float, float, float] = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)


def _parse_background_rgb(background: str | None) -> tuple[float, float, float] | None:
    """将终端背景色字符串 background 解析为 0.0–1.0 sRGB 元组；缺省、无效或全透明返回 None。"""
    if background is None:
        return None
    cleaned = background.strip()
    if not cleaned:
        return None
    if cleaned.startswith("#"):
        hex_part = cleaned[1:]
        if len(hex_part) == 3 and all(char in "0123456789abcdefABCDEF" for char in hex_part):
            return (
                int(hex_part[0] * 2, 16) / 255.0,
                int(hex_part[1] * 2, 16) / 255.0,
                int(hex_part[2] * 2, 16) / 255.0,
            )
        if len(hex_part) == 6 and all(char in "0123456789abcdefABCDEF" for char in hex_part):
            return (
                int(hex_part[0:2], 16) / 255.0,
                int(hex_part[2:4], 16) / 255.0,
                int(hex_part[4:6], 16) / 255.0,
            )
    import tinycss2  # type: ignore[import-untyped]
    from tinycss2.color3 import parse_color  # type: ignore[import-untyped]

    tokens = tinycss2.parse_component_value_list(cleaned)
    meaningful = [token for token in tokens if token.type not in ("whitespace", "comment")]
    if len(meaningful) != 1:
        return None
    parsed = parse_color(meaningful[0])
    if parsed is None or isinstance(parsed, str) or float(parsed.alpha) <= 0.0:
        return None
    return (float(parsed.red), float(parsed.green), float(parsed.blue))


def should_calibrate_dark_background(background: str | None) -> bool:
    """判断终端背景色 background 是否偏暗（WCAG 相对亮度 < 0.2），浅色或缺省时返回 False。"""
    rgb = _parse_background_rgb(background)
    if rgb is None:
        return False
    return relative_luminance(rgb) < DARK_BACKGROUND_LUMINANCE_THRESHOLD


def calibrate_dark_background_image(
    image: Image.Image,
    *,
    background: str | None,
    protected_boxes: Sequence[tuple[int, int, int, int]] = (),
) -> Image.Image:
    """暗底下对非插图半透明字形像素应用 alpha**0.72 查表校正，严格保持 0/255 与 protected_boxes 像素原样。"""
    if not should_calibrate_dark_background(background) or image.mode != "RGBA":
        return image
    width, height = image.size
    original_alpha = image.getchannel("A")
    calibrated_alpha = original_alpha.point(_DARK_BG_ALPHA_LUT)
    for x0, y0, x1, y1 in protected_boxes:
        cx0 = max(0, min(width, x0))
        cy0 = max(0, min(height, y0))
        cx1 = max(0, min(width, x1))
        cy1 = max(0, min(height, y1))
        if cx1 > cx0 and cy1 > cy0:
            box = (cx0, cy0, cx1, cy1)
            calibrated_alpha.paste(original_alpha.crop(box), box)
    calibrated = image.copy()
    calibrated.putalpha(calibrated_alpha)
    return calibrated


def _compose_affine(
    outer: tuple[float, float, float, float, float, float],
    inner: tuple[float, float, float, float, float, float],
) -> tuple[float, float, float, float, float, float]:
    """复合两个 PDF 仿射变换矩阵 outer ∘ inner，用于嵌套表单对象坐标投影到页面空间。"""
    a, b, c, d, e, f = outer
    ma, mb, mc, md, me, mf = inner
    return (
        a * ma + c * mb,
        b * ma + d * mb,
        a * mc + c * md,
        b * mc + d * md,
        a * me + c * mf + e,
        b * me + d * mf + f,
    )


def _pdf_image_pixel_boxes(
    page: Any,
    *,
    scale: float,
    image_size: tuple[int, int],
    max_depth: int = 15,
) -> list[tuple[int, int, int, int]]:
    """递归提取 PDF 页面中全部图像对象（含嵌套 Form XObject）对应的光栅化像素边界框。"""
    import pypdfium2 as pdfium  # type: ignore[import-untyped]
    import pypdfium2.raw as pdfium_c  # type: ignore[import-untyped]

    page_height = float(page.get_height())
    image_width, image_height = image_size
    boxes: list[tuple[int, int, int, int]] = []

    def _walk(
        container: Any,
        matrix: tuple[float, float, float, float, float, float],
        depth: int,
    ) -> None:
        if container is None:
            count = pdfium_c.FPDFPage_CountObjects(page)
            get_obj = pdfium_c.FPDFPage_GetObject
            parent: Any = page
        else:
            count = pdfium_c.FPDFFormObj_CountObjects(container)
            get_obj = pdfium_c.FPDFFormObj_GetObject
            parent = container
        if count <= 0:
            return
        a, b, c, d, e, f = matrix
        for index in range(count):
            raw_obj = get_obj(parent, index)
            if not raw_obj:
                continue
            obj = pdfium.PdfObject(
                raw_obj, page=page, pdf=page.pdf, container=container, level=depth
            )
            if obj.type == pdfium_c.FPDF_PAGEOBJ_IMAGE:
                left, bottom, right, top = obj.get_bounds()
                # 将局部四顶点经累积 Form 矩阵映射到 PDF 页面坐标，兼容翻转与旋转。
                corners = (
                    (left, bottom),
                    (left, top),
                    (right, bottom),
                    (right, top),
                )
                xs = [a * x + c * y + e for x, y in corners]
                ys = [b * x + d * y + f for x, y in corners]
                x0 = max(0, math.floor(min(xs) * scale))
                y0 = max(0, math.floor((page_height - max(ys)) * scale))
                x1 = min(image_width, math.ceil(max(xs) * scale))
                y1 = min(image_height, math.ceil((page_height - min(ys)) * scale))
                if x1 > x0 and y1 > y0:
                    boxes.append((x0, y0, x1, y1))
            elif obj.type == pdfium_c.FPDF_PAGEOBJ_FORM and depth + 1 < max_depth:
                form_matrix = obj.get_matrix()
                inner = (
                    float(form_matrix.a),
                    float(form_matrix.b),
                    float(form_matrix.c),
                    float(form_matrix.d),
                    float(form_matrix.e),
                    float(form_matrix.f),
                )
                _walk(obj, _compose_affine(matrix, inner), depth + 1)

    _walk(None, _IDENTITY_MATRIX, 0)
    return boxes


def rasterize_pdf_pages(
    source: Path | bytes,
    directory: Path,
    page_indices: Sequence[int],
    *,
    sliced: bool = False,
    background: str | None = None,
) -> None:
    """将 PDF source 中的 page_indices 页栅格化保存到 directory；暗色 background 时保护插图并提亮半透明字形。"""
    import pypdfium2 as pdfium

    calibrate = should_calibrate_dark_background(background)
    scale = 4 / 3
    with pdfium.PdfDocument(source) as pdf:
        for position, target_index in enumerate(page_indices):
            pdf_index = position if sliced else target_index
            page = pdf[pdf_index]
            bitmap = page.render(scale=scale, fill_color=(0, 0, 0, 0))
            image = bitmap.to_pil()
            calibrated: Image.Image | None = None
            try:
                output_image = image
                if calibrate:
                    protected_boxes = _pdf_image_pixel_boxes(
                        page, scale=scale, image_size=image.size
                    )
                    output_image = calibrate_dark_background_image(
                        image, background=background, protected_boxes=protected_boxes
                    )
                    if output_image is not image:
                        calibrated = output_image
                path = directory / f"page-{target_index}.png"
                temporary = path.with_suffix(".tmp")
                output_image.save(temporary, format="PNG", compress_level=PNG_COMPRESS_LEVEL)
                temporary.replace(path)
            finally:
                if calibrated is not None:
                    calibrated.close()
                image.close()
                bitmap.close()
                page.close()


def rasterize(directory: Path, index: int, *, background: str | None = None) -> None:
    """把 directory 中 chapter.pdf 的 index 页转换为每 CSS 像素一个栅格像素，按需应用暗底亮度校准。"""
    rasterize_pdf_pages(directory / "chapter.pdf", directory, [index], background=background)


def _configure_logging() -> None:
    """按环境变量同步子进程诊断日志等级。"""
    from weread_cli.core.diagnostics import LOG_LEVEL_ENV, configure

    level = os.environ.get(LOG_LEVEL_ENV)
    try:
        configure(level=level)
    except ValueError:
        configure()


def _optional_background(job: dict[str, Any]) -> str | None:
    """从任务载荷 job 中提取可选终端背景色字符串，缺省或空白返回 None。"""
    raw_background = job.get("background")
    if isinstance(raw_background, str) and raw_background.strip():
        return raw_background.strip()
    return None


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
        background = _optional_background(job)
        if (directory / "chapter.pdf").is_file() or not isinstance(doc_token, str):
            rasterize(directory, index, background=background)
        else:
            from weread_cli.rendering.native_render import rasterize_cached_page

            rasterize_cached_page(directory, index, doc_token, background=background)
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
