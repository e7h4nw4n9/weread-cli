"""Sixel 最终尺寸图像的透明边缘兼容处理与衍生文件隔离管理。"""

import re
from collections.abc import Collection
from pathlib import Path

from PIL import Image

_SIXEL_PAGE_DERIVATIVE_PATTERN = re.compile(r"^sixel-page-(\d+)-.+\.png$")
_SIXEL_DERIVATIVE_PREFIX = "sixel-"


def sixel_image_path(source: Path, size: tuple[int, int], background: str) -> Path:
    """根据原始页图 source、目标像素尺寸 size 与背景色 background 构造隔离的 Sixel 衍生路径。"""
    return source.with_name(
        f"{_SIXEL_DERIVATIVE_PREFIX}{source.stem}-{size[0]}x{size[1]}-{background.lstrip('#')}.png"
    )


def sixel_derivative_page_index(path: Path) -> int | None:
    """若 path 为某书页对应的 Sixel 衍生图则返回其源页码，否则返回 None。"""
    match = _SIXEL_PAGE_DERIVATIVE_PATTERN.fullmatch(path.name)
    if match is None:
        return None
    return int(match.group(1))


def remove_sixel_derivatives(
    directory: Path,
    *,
    keep_pages: Collection[int] | None = None,
) -> None:
    """清理 directory 下的 Sixel 衍生图；提供 keep_pages 时仅移除不在保留页集合中的衍生图。"""
    if not directory.is_dir():
        return
    for path in directory.iterdir():
        if not path.is_file() or not path.name.startswith(_SIXEL_DERIVATIVE_PREFIX):
            continue
        if path.suffix != ".png":
            continue
        if keep_pages is not None:
            page_index = sixel_derivative_page_index(path)
            if page_index is not None and page_index in keep_pages:
                continue
        path.unlink(missing_ok=True)


def composite_sixel_edges(rgba: Image.Image, background: str) -> Image.Image:
    """仅将 rgba 中半透明抗锯齿边缘与 background 混合，保留全透明纸面。"""
    alpha = rgba.getchannel("A")
    mask = alpha.point([255 if 0 < value < 255 else 0 for value in range(256)])
    base = Image.new("RGBA", rgba.size, background)
    blended = Image.alpha_composite(base, rgba)
    result = Image.composite(blended, rgba, mask)
    for image in (alpha, mask, base, blended):
        image.close()
    return result


def prepare_sixel(source: Path, size: tuple[int, int], background: str) -> Path:
    """按 size 缩放 source，仅混合半透明像素；background 不填充透明纸面。"""
    target = sixel_image_path(source, size, background)
    if target.is_file():
        return target
    with Image.open(source) as original:
        rgba = original.convert("RGBA")
    resized = rgba.resize(size)
    rgba.close()
    result = composite_sixel_edges(resized, background)
    result.save(target)
    resized.close()
    result.close()
    return target
