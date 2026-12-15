"""仅由子进程加载的 XHTML/CSS 分页实现与目标页切片栅格化。"""

from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urljoin
from uuid import uuid4

from PIL import Image
from weasyprint import CSS, HTML  # type: ignore[import-untyped]
from weasyprint.urls import URLFetcher, URLFetcherResponse  # type: ignore[import-untyped]

from weread_cli.core.config import (
    DEFAULT_FONT_FAMILY,
    DEFAULT_MARGIN_X,
    DEFAULT_MARGIN_Y,
    has_sufficient_viewport,
)
from weread_cli.core.diagnostics import debug
from weread_cli.reading.document import is_footnote_marker, lazy_image_source
from weread_cli.rendering.book_style import normalize_inline_style, normalize_stylesheet
from weread_cli.rendering.layout_positions import page_annotations, page_spans
from weread_cli.rendering.letter_spacing import (
    CJK_SPACING_CLASS,
    DEFAULT_LETTER_SPACING_SCALE,
    PUNCT_SPACING_CLASS,
    apply_letter_spacing_spans,
    effective_letter_spacing,
)
from weread_cli.rendering.page_layout import spread_pages_for_index
from weread_cli.rendering.render_worker import rasterize_pdf_pages

BASE_URL = "https://weread.invalid/"


@dataclass
class _RenderedDocument:
    """长驻子进程内存中保留的最近一次已排版文档，用于切片栅格化与延迟归档完整 PDF。"""

    token: str
    directory: Path
    document: Any


_cached_document: _RenderedDocument | None = None


def resource_url(reference: str) -> str:
    """把 reference 规范为排版引擎使用的绝对 URI，不发起网络请求。"""
    return quote(urljoin(BASE_URL, reference), safe="/:?#[]@!$&'()*+,;=~%")


class CachedResources(URLFetcher):  # type: ignore[misc]  # WeasyPrint 尚未标注类型。
    """排版只能读取应用已获取的图片，不加载文档指定的任意网络或文件。"""

    def __init__(self, images: dict[str, str]) -> None:
        """images 将原始图片引用关联到已经验证的本地缓存。"""
        super().__init__(allowed_protocols=())
        self.images = {resource_url(reference): Path(path) for reference, path in images.items()}

    def fetch(self, url: str, headers: dict[str, str] | None = None) -> URLFetcherResponse:
        """读取 url 的已验证图片；headers 不参与本地资源访问。"""
        path = self.images.get(resource_url(url))
        if path is None:
            raise ValueError("原书资源未在本章缓存中，不执行额外文件或网络访问。")
        data = path.read_bytes()
        with Image.open(path) as image:
            mime = Image.MIME.get(image.format or "", "application/octet-stream")
        return URLFetcherResponse(url, body=data, headers={"Content-Type": mime})


def _normalize_note_text(text: str) -> str:
    """整理注释纯文本中的首尾及多余空白行，保留段落换行。"""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return "\n".join(lines)


def _is_inline_hidden(element: Any) -> bool:
    """判断 element 是否通过内联样式显式隐藏。"""
    style = "".join((element.get("style") or "").lower().split())
    return "display:none" in style or "visibility:hidden" in style


def _prepare_annotations(root: Any) -> tuple[dict[str, dict[str, str]], dict[str, int]]:
    """预处理 root 中的脚注标记与章内锚点链接，返回可交互候选映射及脱敏统计计数。"""
    candidates: dict[str, dict[str, str]] = {}
    stats = {"empty_alt": 0, "cross_chapter": 0, "missing_target": 0, "external": 0}
    targets_by_id: dict[str, Any] = {}
    for element in root.iter():
        element_id = element.get("id")
        if element_id and element_id not in targets_by_id:
            targets_by_id[element_id] = element
        if element.tag == "a":
            anchor_name = element.get("name")
            if anchor_name and anchor_name not in targets_by_id:
                targets_by_id[anchor_name] = element

    for element in list(root.iter("img")):
        if is_footnote_marker(element.attrib):
            run_id = element.get("data-weread-run")
            note_text = _normalize_note_text(element.get("alt") or "")
            element.tag = "span"
            element.attrib.clear()
            element.set("class", "weread-footnote-marker")
            if run_id is not None:
                element.set("data-weread-run", run_id)
            if note_text:
                annotation_id = f"a{len(candidates)}"
                element.set("data-weread-annotation-id", annotation_id)
                candidates[annotation_id] = {"kind": "popup", "text": note_text}
            else:
                stats["empty_alt"] += 1
            element.text = "[注]"
        else:
            source = lazy_image_source(element.attrib)
            if source:
                element.set("src", source)
            element.set("alt", "图片未加载")

    for element in list(root.iter("a")):
        href = (element.get("href") or "").strip()
        if not href:
            continue
        lowered = href.lower()
        if lowered.startswith(("http://", "https://", "mailto:", "javascript:")):
            stats["external"] += 1
            continue
        if "#" not in href:
            stats["cross_chapter"] += 1
            element.set("data-weread-cross-chapter", "1")
            continue
        path_part, raw_fragment = href.split("#", 1)
        if not raw_fragment:
            if path_part:
                stats["cross_chapter"] += 1
                element.set("data-weread-cross-chapter", "1")
            continue
        target_id = raw_fragment if raw_fragment in targets_by_id else unquote(raw_fragment)
        target_element = targets_by_id.get(target_id)
        if target_element is None:
            if path_part:
                stats["cross_chapter"] += 1
                element.set("data-weread-cross-chapter", "1")
            else:
                stats["missing_target"] += 1
            continue
        # 若链接内部已包含有效的 qqreader-footnote 弹窗标记，避免为同一位置重复登记角标。
        if any(child.get("data-weread-annotation-id") for child in element.iter()):
            continue
        fallback_text = _normalize_note_text("".join(target_element.itertext()))
        if not fallback_text and _is_inline_hidden(target_element):
            stats["missing_target"] += 1
            continue
        annotation_id = f"a{len(candidates)}"
        element.set("data-weread-annotation-id", annotation_id)
        existing_class = (element.get("class") or "").strip()
        element.set("class", f"{existing_class} weread-annotation-link".strip())
        candidates[annotation_id] = {
            "kind": "link",
            "target_id": target_id,
            "fallback_text": fallback_text,
        }
    return candidates, stats


def _normalize_document_styles(element: Any, *, background: str | None = None) -> None:
    """递归规范化排版输入节点 element 内的 <style> 与内联 style，按 background 自适应批注色并跳过 SVG 子树。"""
    # XML 注释等非元素节点的 tag 不是字符串；XHTML 节点可能携带 {namespace} 前缀。
    tag = element.tag.rsplit("}", 1)[-1].lower() if isinstance(element.tag, str) else ""
    if tag == "svg":
        return
    if tag == "style" and element.text:
        element.text = normalize_stylesheet(element.text, background=background)
    raw_style = element.get("style")
    if raw_style is not None:
        normalized = normalize_inline_style(raw_style, background=background)
        if normalized:
            element.set("style", normalized)
        else:
            element.attrib.pop("style", None)
    for child in element:
        _normalize_document_styles(child, background=background)


def _select_target_pages(
    page_count: int, spans: list[dict[str, Any]], job: dict[str, Any]
) -> list[int]:
    """根据 job 的显式初始页、目标阅读锚点或首尾落点提示计算首帧需要栅格化的页码列表。"""
    initial = job.get("initial_pages")
    if isinstance(initial, list):
        selected = list(
            dict.fromkeys(
                int(item) for item in initial if type(item) is int and 0 <= item < page_count
            )
        )
        if selected:
            return selected

    columns = 2 if job.get("columns") == 2 else 1
    fallback_page = page_count - 1 if job.get("landing") == "end" else 0
    fallback = spread_pages_for_index(fallback_page, page_count, columns)
    raw_anchor = job.get("target_anchor")
    if not isinstance(raw_anchor, dict):
        return fallback
    run_id = raw_anchor.get("run_id")
    text_offset = raw_anchor.get("text_offset")
    if not isinstance(run_id, str) or type(text_offset) is not int:
        return fallback

    matched = next(
        (
            span
            for span in spans
            if span["run_id"] == run_id and int(span["start"]) <= text_offset < int(span["end"])
        ),
        None,
    )
    if matched is None:
        return fallback

    page = int(matched["page"])
    if columns == 2:
        return spread_pages_for_index(page, page_count, columns)
    line_id = int(matched.get("line", -1))
    if line_id >= 0:
        line_top = min(
            float(span.get("top", 0.0))
            for span in spans
            if int(span["page"]) == page and int(span.get("line", -1)) == line_id
        )
    else:
        line_top = float(matched.get("top", 0.0))

    cell_height = job.get("cell_height")
    height = int(job["height"])
    if type(cell_height) is int and cell_height > 0 and height >= cell_height:
        page_rows = height // cell_height
        row = max(
            0, min(page * page_rows + int(line_top // cell_height), (page_count - 1) * page_rows)
        )
        first = min(row // page_rows, page_count - 1)
        last = min((row + page_rows - 1) // page_rows, page_count - 1)
        return list(range(first, last + 1))

    if line_top > 0 and page + 1 < page_count:
        return [page, page + 1]
    return [page]


def _require_cached_document(directory: Path, doc_token: str | None) -> _RenderedDocument:
    """校验并返回与 directory 和 doc_token 匹配的内存已排版文档。"""
    cached = _cached_document
    if cached is None or cached.directory != directory:
        raise ValueError("当前内存排版文档不可用，无法执行切片或归档。")
    if doc_token is not None and cached.token != doc_token:
        raise ValueError("内存排版文档令牌不匹配，无法执行切片或归档。")
    return cached


def export_pdf(directory: Path, doc_token: str | None = None) -> bool:
    """将内存中与 directory/doc_token 对应的已排版文档原子归档为完整临时 chapter.pdf。"""
    path = directory / "chapter.pdf"
    if path.is_file():
        return True
    cached = _require_cached_document(directory, doc_token)
    temporary = path.with_suffix(".tmp")
    cached.document.write_pdf(temporary)
    temporary.replace(path)
    return True


def rasterize_cached_page(directory: Path, index: int, doc_token: str | None = None) -> None:
    """在 chapter.pdf 尚未写盘前，直接对内存中已排版文档的第 index 页切片并即时栅格化。"""
    cached = _require_cached_document(directory, doc_token)
    if not 0 <= index < len(cached.document.pages):
        raise ValueError("页码超出当前内存排版文档范围。")
    sliced_pdf: bytes = cached.document.copy([cached.document.pages[index]]).write_pdf()
    rasterize_pdf_pages(sliced_pdf, directory, [index], sliced=True)


def paginate(job: dict[str, Any], *, write_full_pdf: bool = False) -> dict[str, Any]:
    """按 job 中的源文档、缓存资源和视口排版并切片栅格化目标页；write_full_pdf 控制是否同步写出完整 PDF。"""
    global _cached_document

    width, height = int(job["width"]), int(job["height"])
    margin_y = int(job.get("margin_y", DEFAULT_MARGIN_Y))
    margin_x = int(job.get("margin_x", DEFAULT_MARGIN_X))
    font_family = str(job.get("font_family", DEFAULT_FONT_FAMILY))
    content_height = height - 2 * margin_y
    if not has_sufficient_viewport(width, height, margin_x=margin_x, margin_y=margin_y):
        raise ValueError("阅读区域太小，请扩大终端窗口后重试。")
    fetcher = CachedResources(job["images"])
    font_size = job.get("font_size", 20)
    line_height = job.get("line_height", 1.6)
    letter_spacing_scale = float(job.get("letter_spacing_scale", DEFAULT_LETTER_SPACING_SCALE))
    cjk_em, latin_em = effective_letter_spacing(letter_spacing_scale)
    foreground = job["foreground"]
    css = f"""
    @page {{ size: {width}px {height}px !important; margin: {margin_y}px {margin_x}px !important;
             background: transparent !important; }}
    html, body {{ font-family: {font_family} !important; font-size: {font_size}px !important;
            line-height: {line_height} !important; letter-spacing: {latin_em:g}em !important; }}
    html, body {{ color: {foreground} !important; }}
    html, body, *, *::before, *::after {{ background: transparent !important; }}
    img {{ max-width: 100%; max-height: {content_height}px; height: auto; }}
    .{CJK_SPACING_CLASS} {{ letter-spacing: {cjk_em:g}em !important; }}
    .{PUNCT_SPACING_CLASS} {{ letter-spacing: 0 !important; }}
    weread-ls {{ display: inline !important; }}
    pre, code, pre *, code *, .weread-footnote-marker, .weread-footnote-marker * {{
            letter-spacing: 0 !important; }}
    .weread-footnote-marker {{ font-size: 0.7em !important; vertical-align: super; line-height: 1 !important; }}
    .weread-annotation-link {{ text-decoration: underline dotted !important; text-underline-offset: 2px; }}
    pre {{ white-space: pre-wrap; overflow-wrap: anywhere; }}
    """
    if job.get("runs") is not None:
        css += """
        weread-text { display: inline !important; }
        *, *::before, *::after, *::first-letter {
            hyphens: none !important; text-transform: none !important;
        }
        """
    html = HTML(string=job["source"], base_url=BASE_URL, url_fetcher=fetcher)
    raw_background = job.get("background")
    background = (
        raw_background.strip()
        if isinstance(raw_background, str) and raw_background.strip()
        else None
    )
    # 只改变排版输入，不改原文、对象身份或源偏移；脚注标记原地改为紧凑角标，普通缺图保留固定占位。
    candidates, stats = _prepare_annotations(html.etree_element)
    _normalize_document_styles(html.etree_element, background=background)
    if cjk_em > 0 or latin_em > 0:
        apply_letter_spacing_spans(html.etree_element)
    book_stylesheet = normalize_stylesheet(job["stylesheet"], background=background)
    # 在原书样式之前重置 WeasyPrint UA 对链接与 mark 的默认蓝/黑色，避免未声明颜色的正文在深色终端失真。
    ua_color_reset = CSS(string=":link, mark { color: inherit; }")
    document = html.render(
        stylesheets=[
            ua_color_reset,
            CSS(string=book_stylesheet, base_url=BASE_URL, url_fetcher=fetcher),
            CSS(string=css),
        ],
        presentational_hints=True,
    )
    directory = Path(job["directory"])
    # 从最终布局读取区间，首字下沉也按实际字符参与映射。
    spans = page_spans(document, job["runs"]) if job.get("runs") is not None else []
    annotations, cross_chapter_pages = page_annotations(document, candidates)
    popup_count = sum(1 for item in annotations if item["kind"] == "popup")
    jump_count = sum(1 for item in annotations if item["kind"] == "jump")
    if annotations or any(stats.values()):
        debug(
            "annotations.extracted",
            popup_count=popup_count,
            jump_count=jump_count,
            cross_chapter_pages=len(cross_chapter_pages),
            **stats,
        )
    page_count = len(document.pages)
    target_pages = _select_target_pages(page_count, spans, job)
    doc_token = uuid4().hex
    _cached_document = _RenderedDocument(doc_token, directory, document)
    if write_full_pdf:
        path = directory / "chapter.pdf"
        temporary = path.with_suffix(".tmp")
        document.write_pdf(temporary)
        temporary.replace(path)
        rasterize_pdf_pages(path, directory, target_pages, sliced=False)
    else:
        sliced_pdf: bytes = document.copy(
            [document.pages[index] for index in target_pages]
        ).write_pdf()
        rasterize_pdf_pages(sliced_pdf, directory, target_pages, sliced=True)
    return {
        "page_count": page_count,
        "spans": spans,
        "annotations": annotations,
        "cross_chapter_pages": cross_chapter_pages,
        "doc_token": doc_token,
        "rasterized_pages": target_pages,
    }
