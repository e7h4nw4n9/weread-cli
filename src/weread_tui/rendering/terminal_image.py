"""Sixel 最终尺寸图像的透明边缘兼容处理。"""

from pathlib import Path
from PIL import Image


def prepare_sixel(source: Path, size: tuple[int, int], background: str) -> Path:
    """按 size 缩放 source，仅混合半透明像素；background 不填充透明纸面。"""
    target = source.with_name(f"{source.stem}-sixel-{size[0]}x{size[1]}-{background.lstrip('#')}.png")
    if target.is_file():
        return target
    with Image.open(source) as original:
        rgba = original.convert('RGBA')
    resized = rgba.resize(size)
    rgba.close()
    alpha = resized.getchannel('A')
    mask = alpha.point([255 if 0 < value < 255 else 0 for value in range(256)])
    base = Image.new('RGBA', size, background)
    blended = Image.alpha_composite(base, resized)
    result = Image.composite(blended, resized, mask)
    result.save(target)
    for image in (resized, alpha, mask, base, blended, result):
        image.close()
    return target
