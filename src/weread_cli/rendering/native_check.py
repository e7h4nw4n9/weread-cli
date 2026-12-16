"""独立子进程验证固定 WeasyPrint 70 的中文字形、分页与 PDFium 栅格化。"""

import json
import sys
from contextlib import redirect_stdout

from weread_cli.core.config import DEFAULT_FONT_FAMILY


class MissingChineseFont(ValueError):
    """实际排版产生未知字形，不能以成功生成 PDF 冒充中文可用。"""


def _parse_font_family_arg(argv: list[str]) -> str:
    """从子进程命令行参数解析 --font-family，未传入时回退默认正文字体。"""
    for index, token in enumerate(argv):
        if token == "--font-family" and index + 1 < len(argv):
            value = argv[index + 1].strip()
            if value:
                return value
    return DEFAULT_FONT_FAMILY


def verify_native_page(font_family: str = DEFAULT_FONT_FAMILY) -> None:
    """使用指定正文字体实际排版中文小页，检查 Pango 未知字形，再完成 PDF 与图像解码。"""
    import pypdfium2 as pdfium  # type: ignore[import-untyped]
    from weasyprint import HTML  # type: ignore[import-untyped]
    from weasyprint.formatting_structure.boxes import TextBox  # type: ignore[import-untyped]
    from weasyprint.text.ffi import ffi  # type: ignore[import-untyped]

    document = HTML(
        string=f"""<html lang="zh-CN"><style>
      @page {{ size: 320px 200px; margin: 20px; }}
      body {{ font: 20px {font_family}; color: black; background: white; }}
      </style><p>微信读书，中文排版测试。</p></html>"""
    ).render()
    found = False
    # WeasyPrint 的布局树在分页后释放 Pango layout；按其绘制路径重新激活再查实际 glyph。
    for box in document.pages[0]._page_box.descendants():
        if not isinstance(box, TextBox) or not box.text.strip():
            continue
        found = True
        layout = box.pango_layout
        layout.reactivate(box.style)
        try:
            line, _ = layout.get_first_line()
            run = line.runs
            while run != ffi.NULL:
                glyphs = run.data.glyphs
                if any(
                    glyphs.glyphs[index].glyph & 0x10000000 for index in range(glyphs.num_glyphs)
                ):
                    raise MissingChineseFont("中文测试页存在未知字形")
                run = run.next
        finally:
            layout.deactivate()
    if not found:
        raise MissingChineseFont("中文测试页没有排版文字")
    with pdfium.PdfDocument(document.write_pdf()) as pdf:
        page = pdf[0]
        bitmap = page.render(scale=4 / 3)
        image = bitmap.to_pil()
        try:
            if min(image.size) <= 0 or image.convert("L").getextrema()[0] == 255:
                raise ValueError("栅格化没有生成可见内容")
        finally:
            image.close()
            bitmap.close()
            page.close()


def main() -> None:
    """只返回固定类别，不向终端透传原生错误、环境变量或文件路径。"""
    font_family = _parse_font_family_arg(sys.argv[1:])
    try:
        with redirect_stdout(sys.stderr):
            verify_native_page(font_family=font_family)
        result: dict[str, bool | str] = {"ok": True}
    except MissingChineseFont:
        result = {"ok": False, "kind": "font"}
    except (ImportError, OSError, ValueError, RuntimeError):
        result = {"ok": False, "kind": "render"}
    print(json.dumps(result))
    raise SystemExit(0 if result["ok"] else 1)


if __name__ == "__main__":
    main()
