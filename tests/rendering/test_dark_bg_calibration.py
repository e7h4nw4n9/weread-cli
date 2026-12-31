"""暗底光栅化温和 alpha 亮度校准与 RenderWorker 延迟栅格化背景透传单元测试。"""

from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from weread_cli.rendering.color_contrast import (
    composite_over_background,
    parse_background_rgb,
    relative_luminance,
)
from weread_cli.rendering.graphics_render import RenderSession
from weread_cli.rendering.render_spec import PageRenderSpec
from weread_cli.rendering.render_worker import (
    DARK_BACKGROUND_STEM_GAMMA,
    DEFAULT_DARK_BG_CALIBRATION_FOREGROUND,
    calibrate_dark_background_image,
    should_calibrate_dark_background,
)


def _assert_calibrated_luminance_matches_target(
    fg_rgb: tuple[float, float, float],
    bg_rgb: tuple[float, float, float],
    *,
    raw_alpha: int,
    out_alpha: int,
    tolerance: float,
) -> None:
    """校验 sRGB 合成后的相对亮度与 bg_l + (raw_alpha/255)**stem_gamma * (fg_l - bg_l) 物理目标吻合。"""
    fg_lum = relative_luminance(fg_rgb)
    bg_lum = relative_luminance(bg_rgb)
    actual_lum = relative_luminance(composite_over_background(fg_rgb, out_alpha / 255.0, bg_rgb))
    expected_lum = bg_lum + ((raw_alpha / 255.0) ** DARK_BACKGROUND_STEM_GAMMA) * (fg_lum - bg_lum)
    assert abs(actual_lum - expected_lum) < tolerance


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
    """暗底下对非插图半透明字形按线性光逆 sRGB + 光滑茎干补偿提亮，严格保持 0/255 与受保护插图像素原样。"""
    image = Image.new("RGBA", (10, 10), (0, 0, 0, 0))
    pixels = image.load()
    assert pixels is not None
    # 非插图区域：纯透明、半透明抗锯齿字形、高 alpha 边缘、实心字形。
    pixels[1, 1] = (192, 202, 245, 0)
    pixels[2, 1] = (192, 202, 245, 64)
    pixels[3, 1] = (192, 202, 245, 128)
    pixels[4, 1] = (192, 202, 245, 224)
    pixels[5, 1] = (192, 202, 245, 255)
    # 插图保护区 (6, 5, 9, 9) 内的半透明像素应逐像素原样保留。
    pixels[6, 6] = (255, 60, 40, 128)
    pixels[7, 7] = (30, 180, 90, 64)

    calibrated = calibrate_dark_background_image(
        image,
        background="#24283b",
        foreground="#c0caf5",
        protected_boxes=[(6, 5, 9, 9)],
    )

    assert calibrated.getpixel((1, 1)) == (192, 202, 245, 0)
    assert calibrated.getpixel((5, 1)) == (192, 202, 245, 255)
    assert calibrated.getpixel((6, 6)) == (255, 60, 40, 128)
    assert calibrated.getpixel((7, 7)) == (30, 180, 90, 64)

    # 独立物理真相验证：sRGB 合成后的相对亮度应逼近 bg_l + (a/255)**stem_gamma * (fg_l - bg_l)，且无 255 硬截断。
    fg_rgb = parse_background_rgb("#c0caf5")
    bg_rgb = parse_background_rgb("#24283b")
    assert fg_rgb is not None and bg_rgb is not None
    for x, raw_alpha in ((2, 64), (3, 128), (4, 224)):
        pixel = calibrated.getpixel((x, 1))
        assert isinstance(pixel, tuple)
        r, g, b, out_alpha = pixel
        assert (r, g, b) == (192, 202, 245)
        assert raw_alpha < out_alpha <= 254
        _assert_calibrated_luminance_matches_target(
            fg_rgb, bg_rgb, raw_alpha=raw_alpha, out_alpha=out_alpha, tolerance=0.01
        )


@pytest.mark.parametrize(
    ("foreground", "background"),
    [
        ("#d8dee9", "#000000"),
        ("#c0caf5", "#1a1b26"),
        ("#abb2bf", "#282c34"),
        ("#839496", "#002b36"),
        ("#50fa7b", "#1e1e2e"),
        ("#ffb000", "#000000"),
    ],
)
def test_calibrate_dark_background_lut_is_monotonic_and_accurate_across_themes(
    foreground: str,
    background: str,
) -> None:
    """跨多种深色与饱和前景色主题，校准后的 alpha 曲线应严格非递减、不压暗、无 255 硬截断且满足物理亮度目标。"""
    fg_rgb = parse_background_rgb(foreground)
    bg_rgb = parse_background_rgb(background)
    assert fg_rgb is not None and bg_rgb is not None
    r8, g8, b8 = (round(channel * 255) for channel in fg_rgb)
    strip = Image.new("RGBA", (256, 1), (0, 0, 0, 0))
    px = strip.load()
    assert px is not None
    for alpha in range(256):
        px[alpha, 0] = (r8, g8, b8, alpha)

    calibrated = calibrate_dark_background_image(
        strip, background=background, foreground=foreground
    )
    mapped = [calibrated.getpixel((alpha, 0))[3] for alpha in range(256)]  # type: ignore[index]

    assert mapped[0] == 0
    assert mapped[255] == 255
    for alpha in range(1, 255):
        assert alpha <= mapped[alpha] <= 254
        assert mapped[alpha] >= mapped[alpha - 1]

    # 抽样校验 sRGB 合成后的真实物理亮度与目标值吻合（尤其覆盖饱和绿 #50fa7b 与琥珀 #ffb000 无过冲）。
    for sample_alpha in (32, 64, 128, 192, 224):
        _assert_calibrated_luminance_matches_target(
            fg_rgb, bg_rgb, raw_alpha=sample_alpha, out_alpha=mapped[sample_alpha], tolerance=0.012
        )


@pytest.mark.parametrize(
    ("foreground", "background"),
    [
        ("#101010", "#24283b"),
        ("#24283b", "#24283b"),
        ("not-a-color", "#24283b"),
        ("transparent", "#24283b"),
    ],
)
def test_calibrate_dark_background_skips_when_explicit_foreground_is_not_brighter_or_invalid(
    foreground: str,
    background: str,
) -> None:
    """显式传入的前景色暗于等于背景色或非法时，应安全跳过校准保持原图不变。"""
    image = Image.new("RGBA", (4, 4), (192, 202, 245, 128))
    before = image.tobytes()

    result = calibrate_dark_background_image(image, background=background, foreground=foreground)

    assert result.tobytes() == before


@pytest.mark.parametrize("foreground", [None, "", "   "])
def test_calibrate_dark_background_falls_back_to_neutral_foreground_when_omitted_or_blank(
    foreground: str | None,
) -> None:
    """未传入或传入空白 foreground 时应与中性亮前景色 #e0e0e0 逐像素完全等价，保持向后兼容。"""
    image = Image.new("RGBA", (4, 4), (224, 224, 224, 128))
    expected = calibrate_dark_background_image(
        image, background="#1e1e2e", foreground=DEFAULT_DARK_BG_CALIBRATION_FOREGROUND
    )

    result = calibrate_dark_background_image(image, background="#1e1e2e", foreground=foreground)

    assert result.tobytes() == expected.tobytes()


@pytest.mark.parametrize("background", ["#f0f4f8", "#ffffff", None, ""])
def test_calibrate_dark_background_is_noop_for_light_or_missing_background(
    background: str | None,
) -> None:
    """浅色背景或未传背景色时，校准函数应零改动跳过。"""
    image = Image.new("RGBA", (4, 4), (192, 202, 245, 128))
    before = image.tobytes()

    result = calibrate_dark_background_image(image, background=background)

    assert result.tobytes() == before


async def test_render_session_passes_optional_background_and_foreground_on_lazy_rasterize(
    tmp_path: Path,
) -> None:
    """延迟单页 rasterize 载荷应透传 spec.background 与 spec.foreground，未设背景色时安全省略两者。"""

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
            spec=PageRenderSpec(width=320, height=400, foreground="#c0caf5", background="#24283b"),
            stylesheet="",
            images={},
        )
        await session.page(1)
        rasterize_jobs = [job for job in worker.jobs if job["action"] == "rasterize"]
        assert len(rasterize_jobs) == 1
        assert rasterize_jobs[0]["background"] == "#24283b"
        assert rasterize_jobs[0]["foreground"] == "#c0caf5"

        await session.paginate(
            "<p>第二页</p>",
            spec=PageRenderSpec(width=320, height=400, foreground="#c0caf5", background=None),
            stylesheet="",
            images={},
        )
        await session.page(1)
        rasterize_jobs = [job for job in worker.jobs if job["action"] == "rasterize"]
        assert len(rasterize_jobs) == 2
        assert "background" not in rasterize_jobs[1]
        assert "foreground" not in rasterize_jobs[1]
    finally:
        await session.close()


def test_render_worker_execute_rasterize_omits_absent_optional_color_kwargs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_execute 分发 rasterize 与 rasterize_cached_page 时，未提供 background/foreground 不应传入多余关键字参数。"""
    import sys
    import types

    import weread_cli.rendering.render_worker as rw

    pdf_calls: list[tuple[Path, int, dict[str, Any]]] = []
    cached_calls: list[tuple[Path, int, str | None, dict[str, Any]]] = []

    def _fake_rasterize(directory: Path, index: int, **kwargs: Any) -> None:
        pdf_calls.append((directory, index, kwargs))

    def _fake_rasterize_cached(
        directory: Path, index: int, doc_token: str | None = None, **kwargs: Any
    ) -> None:
        cached_calls.append((directory, index, doc_token, kwargs))

    fake_native_render = types.ModuleType("weread_cli.rendering.native_render")
    setattr(fake_native_render, "rasterize_cached_page", _fake_rasterize_cached)  # noqa: B010
    monkeypatch.setattr(rw, "rasterize", _fake_rasterize)
    monkeypatch.setitem(sys.modules, "weread_cli.rendering.native_render", fake_native_render)

    # 分支 1：无 chapter.pdf 且含 doc_token，走内存切片 rasterize_cached_page。
    rw._execute(
        {"action": "rasterize", "directory": str(tmp_path), "index": 0, "doc_token": "tok-1"},
        persistent=True,
    )
    rw._execute(
        {
            "action": "rasterize",
            "directory": str(tmp_path),
            "index": 1,
            "doc_token": "tok-1",
            "background": "#1e1e2e",
            "foreground": "#cdd6f4",
        },
        persistent=True,
    )

    # 分支 2：存在 chapter.pdf，走磁盘 PDF rasterize。
    (tmp_path / "chapter.pdf").write_bytes(b"%PDF-1.4")
    rw._execute({"action": "rasterize", "directory": str(tmp_path), "index": 0}, persistent=True)
    rw._execute(
        {
            "action": "rasterize",
            "directory": str(tmp_path),
            "index": 1,
            "background": "#1e1e2e",
            "foreground": "#cdd6f4",
        },
        persistent=True,
    )

    assert cached_calls == [
        (tmp_path, 0, "tok-1", {}),
        (tmp_path, 1, "tok-1", {"background": "#1e1e2e", "foreground": "#cdd6f4"}),
    ]
    assert pdf_calls == [
        (tmp_path, 0, {}),
        (tmp_path, 1, {"background": "#1e1e2e", "foreground": "#cdd6f4"}),
    ]
