"""仅由子进程加载的 XHTML/CSS 分页实现。"""

from pathlib import Path
from typing import Any
from urllib.parse import quote, urljoin

from PIL import Image
from weasyprint import CSS, HTML  # type: ignore[import-untyped]
from weasyprint.urls import URLFetcher, URLFetcherResponse  # type: ignore[import-untyped]

from weread_tui.reading.document import is_footnote_marker
from weread_tui.rendering.layout_positions import page_spans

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


def paginate(job: dict[str, Any]) -> tuple[int, list[dict[str, Any]]]:
    """按 job 中的源文档、缓存资源和像素视口生成分页 PDF。"""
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
    body {{ font-family: 'Songti SC', serif !important; font-size: {font_size}px !important;
            line-height: {line_height} !important; }}
    html, body, *, *::before, *::after {{ color: {foreground} !important; background: transparent !important; }}
    img {{ max-width: 100%; max-height: {height - 48}px; height: auto; }}
    .weread-footnote-marker {{ font-size: 0.7em !important; vertical-align: super; line-height: 1 !important; }}
    pre {{ white-space: pre-wrap; overflow-wrap: anywhere; }}
    """
    if job.get("runs") is not None:
        css += """
        weread-text { display: inline !important; }
        *, *::before, *::after, *::first-letter {
            hyphens: none !important; text-transform: none !important;
        }
        """
        css += f"weread-text {{ font-size: {font_size}px !important; line-height: {line_height} !important; }}"
    html = HTML(string=job["source"], base_url=BASE_URL, url_fetcher=fetcher)
    # 只改变排版输入，不改原文、对象身份或源偏移；脚注标记原地改为紧凑角标，普通缺图保留固定占位。
    for element in list(html.etree_element.iter("img")):
        if is_footnote_marker(element.attrib):
            run_id = element.get("data-weread-run")
            element.tag = "span"
            element.attrib.clear()
            element.set("class", "weread-footnote-marker")
            if run_id is not None:
                element.set("data-weread-run", run_id)
            element.text = "[注]"
        else:
            element.set("alt", "图片未加载")
    document = html.render(
        stylesheets=[CSS(string=job["stylesheet"], base_url=BASE_URL, url_fetcher=fetcher), CSS(string=css)],
        presentational_hints=True,
    )
    path = Path(job["directory"]) / "chapter.pdf"
    temporary = path.with_suffix(".tmp")
    # 从最终布局读取区间，首字下沉也按实际字符参与映射。
    spans = page_spans(document, job["runs"]) if job.get("runs") is not None else []
    document.write_pdf(temporary)
    temporary.replace(path)
    return len(document.pages), spans
