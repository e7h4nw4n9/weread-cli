"""暗底光栅化温和 alpha 亮度校准与 RenderWorker 延迟栅格化背景透传单元测试。"""

from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from weread_cli.rendering.graphics_render import RenderSession
from weread_cli.rendering.render_spec import PageRenderSpec
from weread_cli.rendering.render_worker import (
    calibrate_dark_background_image,
    should_calibrate_dark_background,
)


@pytest.mark.parametrize(
    ("background", "expected"),
    [
        ("#000000", True),
        ("#24283b", True),
        ("#002b36", True),
        ("#3f3f3f", True),
        ("#707070", True),
        ("rgb(36, 40, 59)", True),
        ("#808080", False),
        ("#f0f4f8", False),
        ("#fdf6e3", False),
        ("#ffffff", False),
        ("rgb(240, 244, 248)", False),
        (None, False),
        ("", False),
        ("   ", False),
        ("transparent", False),
        ("rgba(0, 0, 0, 0)", False),
        ("not-a-color", False),
    ],
)
def test_should_calibrate_dark_background_respects_wcag_luminance_threshold(
    background: str | None, expected: bool
) -> None:
    """仅当终端背景 WCAG 相对亮度严格小于 0.2 时触发暗底校准，浅底与无效/缺省背景均跳过。"""
    assert should_calibrate_dark_background(background) is expected


def test_calibrate_dark_background_boosts_translucent_text_and_protects_image_boxes() -> None:
    """暗底下仅对非插图区域 0 < alpha < 255 像素应用 alpha**0.72 提亮，0/255 与受保护插图像素严格不变。"""
    image = Image.new("RGBA", (10, 10), (0, 0, 0, 0))
    pixels = image.load()
    assert pixels is not None
    # 非插图区域：纯透明、半透明抗锯齿字形、实心字形。
    pixels[1, 1] = (192, 202, 245, 0)
    pixels[2, 1] = (192, 202, 245, 64)
    pixels[3, 1] = (192, 202, 245, 128)
    pixels[4, 1] = (192, 202, 245, 255)
    # 插图保护区 (5, 5, 9, 9) 内的半透明像素应逐像素原样保留。
    pixels[6, 6] = (255, 60, 40, 128)
    pixels[7, 7] = (30, 180, 90, 64)

    calibrated = calibrate_dark_background_image(
        image, background="#24283b", protected_boxes=[(5, 5, 9, 9)]
    )

    assert calibrated.getpixel((1, 1)) == (192, 202, 245, 0)
    # 独立基线值：round((64/255)**0.72 * 255) == 94，round((128/255)**0.72 * 255) == 155。
    assert calibrated.getpixel((2, 1)) == (192, 202, 245, 94)
    assert calibrated.getpixel((3, 1)) == (192, 202, 245, 155)
    assert calibrated.getpixel((4, 1)) == (192, 202, 245, 255)
    assert calibrated.getpixel((6, 6)) == (255, 60, 40, 128)
    assert calibrated.getpixel((7, 7)) == (30, 180, 90, 64)


@pytest.mark.parametrize("background", ["#f0f4f8", "#ffffff", None, ""])
def test_calibrate_dark_background_is_noop_for_light_or_missing_background(
    background: str | None,
) -> None:
    """浅色背景或未传背景色时，校准函数应零改动跳过。"""
    image = Image.new("RGBA", (4, 4), (192, 202, 245, 128))
    before = image.tobytes()

    result = calibrate_dark_background_image(image, background=background)

    assert result.tobytes() == before


async def test_render_session_passes_optional_background_on_lazy_rasterize(tmp_path: Path) -> None:
    """延迟单页 rasterize 载荷应透传 spec.background，未设背景色时安全省略该字段。"""

    class _RecordingWorker:
        def __init__(self) -> None:
            self.jobs: list[dict[str, Any]] = []

        @property
        def pid(self) -> int | None:
            return None

        async def warm_up(self) -> None:
            return None

        async def request(self, job: dict[str, Any]) -> dict[str, Any]:
            self.jobs.append(dict(job))
            if job["action"] == "paginate":
                return {
                    "page_count": 2,
                    "spans": [],
                    "annotations": [],
                    "cross_chapter_pages": [],
                    "doc_token": "tok-1",
                }
            if job["action"] == "rasterize":
                Image.new("RGBA", (10, 10), (0, 0, 0, 0)).save(
                    Path(job["directory"]) / f"page-{job['index']}.png"
                )
                return {}
            return {"exported": True}

        async def cancel_directory(self, directory: Path) -> None:
            del directory

        async def close(self) -> None:
            return None

    worker = _RecordingWorker()
    session = RenderSession(tmp_path, worker=worker)
    try:
        await session.paginate(
            "<p>第一页</p>",
            spec=PageRenderSpec(width=320, height=400, background="#24283b"),
            stylesheet="",
            images={},
        )
        await session.page(1)
        rasterize_jobs = [job for job in worker.jobs if job["action"] == "rasterize"]
        assert len(rasterize_jobs) == 1
        assert rasterize_jobs[0]["background"] == "#24283b"

        await session.paginate(
            "<p>第二页</p>",
            spec=PageRenderSpec(width=320, height=400, background=None),
            stylesheet="",
            images={},
        )
        await session.page(1)
        rasterize_jobs = [job for job in worker.jobs if job["action"] == "rasterize"]
        assert len(rasterize_jobs) == 2
        assert "background" not in rasterize_jobs[1]
    finally:
        await session.close()
