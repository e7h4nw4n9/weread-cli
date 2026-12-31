"""Sixel 透明像素及插图保真验证。"""

from pathlib import Path

from PIL import Image

from weread_cli.rendering.render_spec import raw_page_image_index
from weread_cli.rendering.terminal_image import (
    prepare_sixel,
    remove_sixel_derivatives,
    sixel_derivative_page_index,
)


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


def test_sixel_derivatives_are_isolated_from_raw_pages_and_cleaned_selectively(
    tmp_path: Path,
) -> None:
    """Sixel 衍生图不落入原始页图命名空间，且可按保留页集合选择性清理而不触及原始页图。"""
    raw0 = tmp_path / "page-0.png"
    raw2 = tmp_path / "page-2.png"
    for raw in (raw0, raw2):
        with Image.new("RGBA", (2, 2), (0, 0, 0, 0)) as image:
            image.save(raw)

    sixel0 = prepare_sixel(raw0, (2, 2), "#24283b")
    sixel2 = prepare_sixel(raw2, (2, 2), "#24283b")
    assert not sixel0.name.startswith("page-")
    assert raw_page_image_index(sixel0) is None
    assert sixel_derivative_page_index(sixel0) == 0
    assert sixel_derivative_page_index(sixel2) == 2
    assert sixel_derivative_page_index(raw0) is None

    remove_sixel_derivatives(tmp_path, keep_pages={0})
    assert sixel0.is_file()
    assert not sixel2.exists()
    assert raw0.is_file() and raw2.is_file()

    remove_sixel_derivatives(tmp_path)
    assert not sixel0.exists()
    assert raw0.is_file() and raw2.is_file()
