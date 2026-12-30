"""单页渲染规格、动态排版值对象、缓存指纹与原始页图路径契约。"""

import math
import re
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path
from typing import Any, Literal

from weread_cli.core.annotations import Annotation
from weread_cli.core.config import (
    DEFAULT_FONT_FAMILY,
    DEFAULT_FONT_SCALE,
    DEFAULT_LETTER_SPACING_SCALE,
    DEFAULT_LINE_HEIGHT,
    DEFAULT_MARGIN_X,
    DEFAULT_MARGIN_Y,
    ReaderConfig,
    has_sufficient_viewport,
)
from weread_cli.core.positions import ContentAnchor, PageMap, PageSpan, PreparedDocument
from weread_cli.rendering.page_layout import LayoutColumns

# 经本机视觉校准：1.0 倍阅读字号倍率对应单个汉字约占 1.8 个终端列宽。
FONT_SIZE_CELL_MULTIPLIER = 1.8
_RAW_PAGE_IMAGE_PATTERN = re.compile(r"^page-(\d+)\.png$")


def page_image_path(directory: Path, index: int) -> Path:
    """返回 directory 下第 index 页原始栅格页图的规范磁盘路径。"""
    return directory / f"page-{index}.png"


def raw_page_image_index(path: Path) -> int | None:
    """若 path 严格符合原始页图命名 page-<非负整数>.png 则返回页码，否则返回 None。"""
    match = _RAW_PAGE_IMAGE_PATTERN.fullmatch(path.name)
    if match is None:
        return None
    return int(match.group(1))


def iter_raw_page_images(directory: Path) -> Iterator[tuple[int, Path]]:
    """遍历 directory 下全部原始页图并产出 (页码, 路径)，严格排除 Sixel 衍生图与其它文件。"""
    if not directory.is_dir():
        return
    for path in directory.iterdir():
        if not path.is_file():
            continue
        page_index = raw_page_image_index(path)
        if page_index is not None:
            yield page_index, path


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


@dataclass(frozen=True)
class DynamicLayout:
    """不可变的运行期动态排版三元组：阅读字号倍率、行距与阅读字间距倍率。"""

    font_scale: float = DEFAULT_FONT_SCALE
    line_height: float = DEFAULT_LINE_HEIGHT
    letter_spacing_scale: float = DEFAULT_LETTER_SPACING_SCALE

    def __post_init__(self) -> None:
        """校验三元组边界：字号倍率与行距必须为正有限数，字间距倍率必须为非负有限数。"""
        if not math.isfinite(self.font_scale) or self.font_scale <= 0:
            raise ValueError("字号倍率必须大于零。")
        if not math.isfinite(self.line_height) or self.line_height <= 0:
            raise ValueError("行距必须大于零。")
        if not math.isfinite(self.letter_spacing_scale) or self.letter_spacing_scale < 0:
            raise ValueError("字间距倍率不能小于零。")

    @classmethod
    def from_reader_config(cls, config: ReaderConfig) -> "DynamicLayout":
        """从本地整体配置 config 构造对应的动态排版值对象。"""
        return cls(
            font_scale=config.font_scale,
            line_height=config.line_height,
            letter_spacing_scale=config.letter_spacing_scale,
        )

    def font_size_px(self, cell_width: int) -> float:
        """按终端单元格像素宽 cell_width 换算正文 CSS 像素字号。"""
        return FONT_SIZE_CELL_MULTIPLIER * cell_width * self.font_scale

    def adjust_font_scale(self, offset: float) -> "DynamicLayout":
        """按步长 offset 调整阅读字号倍率（保留一位小数），结果不大于零时抛出 ValueError。"""
        target = round(self.font_scale + offset, 1)
        return replace(self, font_scale=target)

    def adjust_line_height(self, offset: float) -> "DynamicLayout":
        """按步长 offset 调整正数行距倍数（保留一位小数），结果不大于零时抛出 ValueError。"""
        target = round(self.line_height + offset, 1)
        return replace(self, line_height=target)

    def adjust_letter_spacing(self, offset: float) -> "DynamicLayout":
        """按步长 offset 调整非负阅读字间距倍率（保留一位小数），小于零时抛出 ValueError。"""
        target = round(self.letter_spacing_scale + offset, 1)
        if target == 0:
            target = 0.0
        return replace(self, letter_spacing_scale=target)

    def matches(self, other: "DynamicLayout | ReaderConfig", *, abs_tol: float = 1e-6) -> bool:
        """以绝对容差 abs_tol 判断当前动态排版是否与 other 等价。"""
        return (
            math.isclose(self.font_scale, other.font_scale, abs_tol=abs_tol)
            and math.isclose(self.line_height, other.line_height, abs_tol=abs_tol)
            and math.isclose(self.letter_spacing_scale, other.letter_spacing_scale, abs_tol=abs_tol)
        )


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


@dataclass(frozen=True)
class PageRenderSpec:
    """单张逻辑书页的不可变渲染规格，集中封装最小净视口校验、缓存指纹与分页任务载荷构建。"""

    width: int
    height: int
    font_size: float = 20.0
    line_height: float = DEFAULT_LINE_HEIGHT
    letter_spacing_scale: float = DEFAULT_LETTER_SPACING_SCALE
    foreground: str = "#000000"
    background: str | None = None
    margin_y: int = DEFAULT_MARGIN_Y
    margin_x: int = DEFAULT_MARGIN_X
    font_family: str = DEFAULT_FONT_FAMILY

    def has_sufficient_viewport(self) -> bool:
        """判断当前单页尺寸与扣除页边距后的净内容区是否满足最低排版要求。"""
        return has_sufficient_viewport(
            self.width,
            self.height,
            margin_x=self.margin_x,
            margin_y=self.margin_y,
        )

    def fingerprint(
        self,
        *,
        revision: str,
        stylesheet: str,
        images: Mapping[str, Path],
        book_id: str = "",
        chapter_uid: str = "",
    ) -> RenderFingerprint:
        """结合正文版本、样式、插图及书章标识构造严格区分排版结果的会话缓存指纹。"""
        return RenderFingerprint(
            revision=revision,
            stylesheet_digest=sha256(stylesheet.encode("utf-8")).hexdigest(),
            images_digest=images_fingerprint(images),
            width=int(self.width),
            height=int(self.height),
            font_size=round(float(self.font_size), 4),
            line_height=round(float(self.line_height), 4),
            foreground=self.foreground,
            background=self.background or "",
            book_id=book_id,
            chapter_uid=chapter_uid,
            letter_spacing_scale=round(float(self.letter_spacing_scale), 4),
            margin_y=int(self.margin_y),
            margin_x=int(self.margin_x),
            font_family=self.font_family,
        )

    def paginate_job(
        self,
        source: str | PreparedDocument,
        *,
        stylesheet: str,
        images: Mapping[str, Path],
        target_anchor: ContentAnchor | None = None,
        landing: Literal["start", "end"] = "start",
        initial_pages: Sequence[int] | None = None,
        columns: LayoutColumns = 1,
        write_pdf: bool = False,
    ) -> dict[str, Any]:
        """根据当前单页规格与章节输入序列化原生子进程 paginate JSON 载荷。"""
        prepared = source if isinstance(source, PreparedDocument) else None
        job: dict[str, Any] = {
            "action": "paginate",
            "source": prepared.html if prepared is not None else source,
            "stylesheet": stylesheet,
            "images": {reference: str(path) for reference, path in images.items()},
            "width": self.width,
            "height": self.height,
            "font_size": self.font_size,
            "line_height": self.line_height,
            "letter_spacing_scale": self.letter_spacing_scale,
            "foreground": self.foreground,
            "margin_y": self.margin_y,
            "margin_x": self.margin_x,
            "font_family": self.font_family,
            "landing": landing,
            "write_pdf": write_pdf,
        }
        if columns == 2:
            job["columns"] = 2
        if self.background is not None:
            job["background"] = self.background
        if prepared is not None:
            job["runs"] = {run_id: run.text for run_id, run in prepared.runs.items()}
        if target_anchor is not None and (
            prepared is None or target_anchor.revision == prepared.revision
        ):
            job["target_anchor"] = {
                "run_id": target_anchor.run_id,
                "text_offset": target_anchor.text_offset,
            }
        if initial_pages is not None:
            job["initial_pages"] = list(initial_pages)
        return job


def build_render_fingerprint(
    spec: PageRenderSpec,
    *,
    revision: str,
    stylesheet: str,
    images: Mapping[str, Path],
    book_id: str = "",
    chapter_uid: str = "",
) -> RenderFingerprint:
    """按单页规格 spec 与章节资源构造会话缓存指纹的便捷入口。"""
    return spec.fingerprint(
        revision=revision,
        stylesheet=stylesheet,
        images=images,
        book_id=book_id,
        chapter_uid=chapter_uid,
    )


def build_paginate_job(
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
) -> dict[str, Any]:
    """按单页规格 spec 与章节输入构造原生分页子进程 JSON 载荷的便捷入口。"""
    return spec.paginate_job(
        source,
        stylesheet=stylesheet,
        images=images,
        target_anchor=target_anchor,
        landing=landing,
        initial_pages=initial_pages,
        columns=columns,
        write_pdf=write_pdf,
    )


def build_page_map(revision: str, result: dict[str, Any]) -> PageMap:
    """将渲染子进程返回的 result 字典反序列化为绑定正文版本 revision 的 PageMap。"""
    annotations = tuple(Annotation(**item) for item in result.get("annotations", []))
    cross_chapter_pages = tuple(int(page) for page in result.get("cross_chapter_pages", []))
    return PageMap(
        revision,
        [PageSpan(**span) for span in result["spans"]],
        annotations,
        cross_chapter_pages,
    )
