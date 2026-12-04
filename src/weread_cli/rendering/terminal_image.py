"""Sixel 最终尺寸图像的透明边缘兼容处理。"""

from pathlib import Path

from PIL import Image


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
    target = source.with_name(
        f"{source.stem}-sixel-{size[0]}x{size[1]}-{background.lstrip('#')}.png"
    )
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
