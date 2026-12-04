"""Sixel 透明像素及插图保真验证。"""

from pathlib import Path

from PIL import Image

from weread_cli.rendering.terminal_image import prepare_sixel


def test_sixel_only_composites_translucent_pixels(tmp_path: Path) -> None:
    """tmp_path 隔离源图；透明纸面和不透明图片像素不受边缘混色影响。"""
    source = tmp_path / "page-0.png"
    with Image.new("RGBA", (3, 1)) as image:
        image.putdata([(17, 34, 51, 0), (192, 202, 245, 128), (255, 0, 0, 255)])
        image.save(source)
    target = prepare_sixel(source, (3, 1), "#24283b")
    with Image.open(target) as image:
        assert image.getpixel((0, 0)) == (17, 34, 51, 0)
        assert image.getpixel((1, 0)) == (114, 121, 152, 255)
        assert image.getpixel((2, 0)) == (255, 0, 0, 255)
