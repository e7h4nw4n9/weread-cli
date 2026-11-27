"""仅由子进程加载的 XHTML/CSS 分页实现。"""

from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urljoin

from PIL import Image
from weasyprint import CSS, HTML  # type: ignore[import-untyped]
from weasyprint.urls import URLFetcher, URLFetcherResponse  # type: ignore[import-untyped]

from weread_tui.core.diagnostics import debug
from weread_tui.reading.document import is_footnote_marker
from weread_tui.rendering.book_style import normalize_inline_style
from weread_tui.rendering.book_style import normalize_stylesheet
from weread_tui.rendering.layout_positions import page_annotations, page_spans

BASE_URL = "https://weread.invalid/"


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


def _normalize_document_styles(element: Any) -> None:
    """递归规范化排版输入节点 element 内的 <style> 与内联 style，跳过 SVG 子树且不改动原文。"""
    # XML 注释等非元素节点的 tag 不是字符串；XHTML 节点可能携带 {namespace} 前缀。
    tag = element.tag.rsplit("}", 1)[-1].lower() if isinstance(element.tag, str) else ""
    if tag == "svg":
        return
    if tag == "style" and element.text:
        element.text = normalize_stylesheet(element.text)
    raw_style = element.get("style")
    if raw_style is not None:
        normalized = normalize_inline_style(raw_style)
        if normalized:
            element.set("style", normalized)
        else:
            element.attrib.pop("style", None)
    for child in element:
        _normalize_document_styles(child)


def paginate(job: dict[str, Any]) -> tuple[int, list[dict[str, Any]], list[dict[str, Any]], list[int]]:
    """按 job 中的源文档、缓存资源和像素视口生成分页 PDF、字符区间、可交互注释与跨章链接页码。"""
    width, height = int(job["width"]), int(job["height"])
    if width < 160 or height < 160:
        raise ValueError("阅读区域太小，请扩大终端窗口后重试。")
    fetcher = CachedResources(job["images"])
    font_size = job.get("font_size", 20)
    line_height = job.get("line_height", 1.6)
    foreground = job["foreground"]
    css = f"""
    @page {{ size: {width}px {height}px !important; margin: 24px 32px !important;
             background: transparent !important; }}
    html, body {{ font-family: 'Songti SC', serif !important; font-size: {font_size}px !important;
            line-height: {line_height} !important; }}
    html, body, *, *::before, *::after {{ color: {foreground} !important; background: transparent !important; }}
    img {{ max-width: 100%; max-height: {height - 48}px; height: auto; }}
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
    # 只改变排版输入，不改原文、对象身份或源偏移；脚注标记原地改为紧凑角标，普通缺图保留固定占位。
    candidates, stats = _prepare_annotations(html.etree_element)
    _normalize_document_styles(html.etree_element)
    book_stylesheet = normalize_stylesheet(job["stylesheet"])
    document = html.render(
        stylesheets=[CSS(string=book_stylesheet, base_url=BASE_URL, url_fetcher=fetcher), CSS(string=css)],
        presentational_hints=True,
    )
    path = Path(job["directory"]) / "chapter.pdf"
    temporary = path.with_suffix(".tmp")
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
    document.write_pdf(temporary)
    temporary.replace(path)
    return len(document.pages), spans, annotations, cross_chapter_pages
