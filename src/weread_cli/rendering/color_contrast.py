"""纯 Python 的 WCAG 2.1 对比度计算与 OKLCH 感知色彩空间保色相自适应模块。"""

import math

# 原书有彩色批注在终端背景上的最低可读对比度（高于 WCAG 2.1 AA 以贴合暗底终端亮度）。
TARGET_ANNOTATION_CONTRAST = 5.5

_GAMUT_SEARCH_ITERATIONS = 24
_LIGHTNESS_SEARCH_ITERATIONS = 28
_ALPHA_SEARCH_ITERATIONS = 24
_TRANSLUCENT_CHROMA_RATIO = 0.5


def parse_background_rgb(background: str | None) -> tuple[float, float, float] | None:
    """将终端背景色字符串 background 解析为 0.0–1.0 sRGB 元组；缺省、无效或全透明返回 None。"""
    if background is None:
        return None
    cleaned = background.strip()
    if not cleaned:
        return None
    if cleaned.startswith("#"):
        hex_part = cleaned[1:]
        if len(hex_part) == 3 and all(char in "0123456789abcdefABCDEF" for char in hex_part):
            return (
                int(hex_part[0] * 2, 16) / 255.0,
                int(hex_part[1] * 2, 16) / 255.0,
                int(hex_part[2] * 2, 16) / 255.0,
            )
        if len(hex_part) == 6 and all(char in "0123456789abcdefABCDEF" for char in hex_part):
            return (
                int(hex_part[0:2], 16) / 255.0,
                int(hex_part[2:4], 16) / 255.0,
                int(hex_part[4:6], 16) / 255.0,
            )
    import tinycss2  # type: ignore[import-untyped]
    from tinycss2.color3 import parse_color  # type: ignore[import-untyped]

    tokens = tinycss2.parse_component_value_list(cleaned)
    meaningful = [token for token in tokens if token.type not in ("whitespace", "comment")]
    if len(meaningful) != 1:
        return None
    parsed = parse_color(meaningful[0])
    if parsed is None or isinstance(parsed, str) or float(parsed.alpha) <= 0.0:
        return None
    return (float(parsed.red), float(parsed.green), float(parsed.blue))


def _srgb_channel_to_linear(channel: float) -> float:
    """将单个 0.0–1.0 范围的 sRGB 通道值 channel 线性化。"""
    clamped = max(0.0, min(1.0, channel))
    if clamped <= 0.04045:
        return clamped / 12.92
    return float(((clamped + 0.055) / 1.055) ** 2.4)


def _linear_channel_to_srgb(channel: float) -> float:
    """将单个 0.0–1.0 范围的线性 RGB 通道值 channel 转换为 sRGB。"""
    clamped = max(0.0, min(1.0, channel))
    if clamped <= 0.0031308:
        return 12.92 * clamped
    return float(1.055 * (clamped ** (1.0 / 2.4)) - 0.055)


def relative_luminance(rgb: tuple[float, float, float]) -> float:
    """按 WCAG 2.1 公式计算 0.0–1.0 sRGB 颜色 rgb 的相对亮度。"""
    r_lin = _srgb_channel_to_linear(rgb[0])
    g_lin = _srgb_channel_to_linear(rgb[1])
    b_lin = _srgb_channel_to_linear(rgb[2])
    return 0.2126 * r_lin + 0.7152 * g_lin + 0.0722 * b_lin


def contrast_ratio(first: tuple[float, float, float], second: tuple[float, float, float]) -> float:
    """按 WCAG 2.1 公式计算两种 sRGB 颜色 first 与 second 之间的对比度。"""
    l_first = relative_luminance(first)
    l_second = relative_luminance(second)
    l_hi = max(l_first, l_second)
    l_lo = min(l_first, l_second)
    return (l_hi + 0.05) / (l_lo + 0.05)


def composite_over_background(
    rgb: tuple[float, float, float],
    alpha: float,
    background: tuple[float, float, float],
) -> tuple[float, float, float]:
    """在 sRGB 空间执行 source-over 合成，返回透明度为 alpha 的 rgb 叠在 background 上的实际显示色。"""
    clamped_alpha = max(0.0, min(1.0, alpha))
    inv = 1.0 - clamped_alpha
    return (
        rgb[0] * clamped_alpha + background[0] * inv,
        rgb[1] * clamped_alpha + background[1] * inv,
        rgb[2] * clamped_alpha + background[2] * inv,
    )


def srgb_to_oklch(rgb: tuple[float, float, float]) -> tuple[float, float, float]:
    """采用 Björn Ottosson 标准矩阵将 0.0–1.0 sRGB 颜色 rgb 转换为 OKLCH (L, C, H 弧度)。"""
    r = _srgb_channel_to_linear(rgb[0])
    g = _srgb_channel_to_linear(rgb[1])
    b = _srgb_channel_to_linear(rgb[2])

    l_lms = 0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b
    m_lms = 0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b
    s_lms = 0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b

    l_cbrt = math.cbrt(l_lms)
    m_cbrt = math.cbrt(m_lms)
    s_cbrt = math.cbrt(s_lms)

    lightness = 0.2104542553 * l_cbrt + 0.7936177850 * m_cbrt - 0.0040720468 * s_cbrt
    a_axis = 1.9779984951 * l_cbrt - 2.4285922050 * m_cbrt + 0.4505937099 * s_cbrt
    b_axis = 0.0259040371 * l_cbrt + 0.7827717662 * m_cbrt - 0.8086757660 * s_cbrt

    chroma = math.hypot(a_axis, b_axis)
    hue = math.atan2(b_axis, a_axis)
    return (lightness, chroma, hue)


def oklch_to_linear_rgb(lightness: float, chroma: float, hue: float) -> tuple[float, float, float]:
    """将 OKLCH 坐标 (lightness, chroma, hue 弧度) 逆变换为线性 sRGB（可能越出 [0, 1]）。"""
    a_axis = chroma * math.cos(hue)
    b_axis = chroma * math.sin(hue)

    l_cbrt = lightness + 0.3963377774 * a_axis + 0.2158037573 * b_axis
    m_cbrt = lightness - 0.1055613458 * a_axis - 0.0638541728 * b_axis
    s_cbrt = lightness - 0.0894841775 * a_axis - 1.2914855480 * b_axis

    l_lms = l_cbrt * l_cbrt * l_cbrt
    m_lms = m_cbrt * m_cbrt * m_cbrt
    s_lms = s_cbrt * s_cbrt * s_cbrt

    r = +4.0767416621 * l_lms - 3.3077115913 * m_lms + 0.2309699292 * s_lms
    g = -1.2684380046 * l_lms + 2.6097574011 * m_lms - 0.3413193965 * s_lms
    b = -0.0041960863 * l_lms - 0.7034186147 * m_lms + 1.7076147010 * s_lms
    return (r, g, b)


def _linear_rgb_to_srgb(linear_rgb: tuple[float, float, float]) -> tuple[float, float, float]:
    """将线性 RGB 三元组 linear_rgb 转换为 0.0–1.0 范围的 sRGB 三元组。"""
    return (
        _linear_channel_to_srgb(linear_rgb[0]),
        _linear_channel_to_srgb(linear_rgb[1]),
        _linear_channel_to_srgb(linear_rgb[2]),
    )


def _in_srgb_gamut(linear_rgb: tuple[float, float, float]) -> bool:
    """判断线性 RGB 坐标 linear_rgb 是否完全位于 [0.0, 1.0] sRGB 色域内。"""
    return (
        0.0 <= linear_rgb[0] <= 1.0 and 0.0 <= linear_rgb[1] <= 1.0 and 0.0 <= linear_rgb[2] <= 1.0
    )


def gamut_map_oklch(lightness: float, chroma: float, hue: float) -> tuple[float, float, float]:
    """将 OKLCH 坐标 (lightness, chroma, hue) 映射到 sRGB 色域，越界时固定色相二分收敛饱和度。"""
    clamped_l = max(0.0, min(1.0, lightness))
    if clamped_l <= 0.0:
        return (0.0, 0.0, 0.0)
    if clamped_l >= 1.0:
        return (1.0, 1.0, 1.0)

    clamped_c = max(0.0, chroma)
    candidate = oklch_to_linear_rgb(clamped_l, clamped_c, hue)
    if _in_srgb_gamut(candidate):
        return _linear_rgb_to_srgb(candidate)

    lo = 0.0
    hi = clamped_c
    for _ in range(_GAMUT_SEARCH_ITERATIONS):
        mid = (lo + hi) * 0.5
        if _in_srgb_gamut(oklch_to_linear_rgb(clamped_l, mid, hue)):
            lo = mid
        else:
            hi = mid

    return _linear_rgb_to_srgb(oklch_to_linear_rgb(clamped_l, lo, hue))


def _quantize_srgb(rgb: tuple[float, float, float]) -> tuple[int, int, int]:
    """将 0.0–1.0 浮点 sRGB 颜色 rgb 量化为 8-bit 整数三元组。"""
    return (
        max(0, min(255, round(rgb[0] * 255.0))),
        max(0, min(255, round(rgb[1] * 255.0))),
        max(0, min(255, round(rgb[2] * 255.0))),
    )


def _dequantize_srgb(rgb_8bit: tuple[int, int, int]) -> tuple[float, float, float]:
    """将 8-bit 整数三元组 rgb_8bit 还原为 0.0–1.0 浮点 sRGB 三元组。"""
    return (rgb_8bit[0] / 255.0, rgb_8bit[1] / 255.0, rgb_8bit[2] / 255.0)


def _quantized_contrast(
    rgb_8bit: tuple[int, int, int],
    alpha: float,
    background: tuple[float, float, float],
) -> float:
    """计算 8-bit 量化色 rgb_8bit 在透明度 alpha 下叠在 background 上的真实显示对比度。"""
    return contrast_ratio(
        composite_over_background(_dequantize_srgb(rgb_8bit), alpha, background), background
    )


def _search_min_lightness_shift(
    l0: float,
    c0: float,
    h0: float,
    *,
    lighten: bool,
    alpha: float,
    background: tuple[float, float, float],
    target_contrast: float,
) -> tuple[int, int, int] | None:
    """固定色相 h0 与透明度 alpha，在提亮或压暗方向二分搜索最小亮度偏移使量化对比度达标。"""
    endpoint_8bit = (255, 255, 255) if lighten else (0, 0, 0)
    if _quantized_contrast(endpoint_8bit, alpha, background) < target_contrast:
        return None

    best_8bit = endpoint_8bit
    lo, hi = (l0, 1.0) if lighten else (0.0, l0)
    for _ in range(_LIGHTNESS_SEARCH_ITERATIONS):
        mid = (lo + hi) * 0.5
        candidate_8bit = _quantize_srgb(gamut_map_oklch(mid, c0, h0))
        if _quantized_contrast(candidate_8bit, alpha, background) >= target_contrast:
            best_8bit = candidate_8bit
            if lighten:
                hi = mid
            else:
                lo = mid
        else:
            if lighten:
                lo = mid
            else:
                hi = mid
    return best_8bit


def adapt_color_for_background(
    red: float,
    green: float,
    blue: float,
    alpha: float,
    background: tuple[float, float, float],
    *,
    target_contrast: float = TARGET_ANNOTATION_CONTRAST,
) -> tuple[tuple[int, int, int], float] | None:
    """按终端背景色 background 对 RGBA 批注色执行保色相按需对比度自适应；已达标返回 None。"""
    orig_alpha = max(0.0, min(1.0, float(alpha)))
    orig_rgb = (
        max(0.0, min(1.0, float(red))),
        max(0.0, min(1.0, float(green))),
        max(0.0, min(1.0, float(blue))),
    )
    if (
        contrast_ratio(composite_over_background(orig_rgb, orig_alpha, background), background)
        >= target_contrast
    ):
        return None

    lighten = contrast_ratio((1.0, 1.0, 1.0), background) >= contrast_ratio(
        (0.0, 0.0, 0.0), background
    )
    l0, c0, h0 = srgb_to_oklch(orig_rgb)

    # 优先保持原透明度不变（按 3 位小数序列化精度对齐），仅在 OKLCH 亮度轴做最小幅度调整。
    eval_alpha = 1.0 if orig_alpha >= 1.0 else round(orig_alpha, 3)
    if eval_alpha > 0.0:
        fixed_alpha_rgb = _search_min_lightness_shift(
            l0,
            c0,
            h0,
            lighten=lighten,
            alpha=eval_alpha,
            background=background,
            target_contrast=target_contrast,
        )
        if fixed_alpha_rgb is not None:
            return (fixed_alpha_rgb, eval_alpha)

    # 半透明色在极限亮度下仍不达标：先求不透明基准饱和度，再二分最小可行 alpha 避免坍缩为纯白/纯黑。
    if orig_alpha < 1.0:
        opaque_rgb = _search_min_lightness_shift(
            l0,
            c0,
            h0,
            lighten=lighten,
            alpha=1.0,
            background=background,
            target_contrast=target_contrast,
        )
        if opaque_rgb is not None:
            _, opaque_chroma, _ = srgb_to_oklch(_dequantize_srgb(opaque_rgb))
            min_chroma = opaque_chroma * _TRANSLUCENT_CHROMA_RATIO

            best_pair: tuple[tuple[int, int, int], float] = (opaque_rgb, 1.0)
            lo_alpha = orig_alpha
            hi_alpha = 1.0
            for _ in range(_ALPHA_SEARCH_ITERATIONS):
                mid_alpha = (lo_alpha + hi_alpha) * 0.5
                # 与 format_adapted_color 的 3 位小数序列化对齐，避免输出四舍五入后跌破目标对比度。
                quantized_alpha = min(1.0, math.ceil(mid_alpha * 1000.0) / 1000.0)
                cand_rgb = _search_min_lightness_shift(
                    l0,
                    c0,
                    h0,
                    lighten=lighten,
                    alpha=quantized_alpha,
                    background=background,
                    target_contrast=target_contrast,
                )
                if cand_rgb is not None:
                    _, cand_chroma, _ = srgb_to_oklch(_dequantize_srgb(cand_rgb))
                    if cand_chroma >= min_chroma:
                        best_pair = (cand_rgb, quantized_alpha)
                        hi_alpha = mid_alpha
                        continue
                lo_alpha = mid_alpha
            return best_pair

    # 极端中灰背景搭配物理不可达自定义目标时，优雅返回可达最高对比度的极值色。
    return ((255, 255, 255) if lighten else (0, 0, 0), 1.0)


def format_adapted_color(rgb_8bit: tuple[int, int, int], alpha: float) -> str:
    """将 8-bit 颜色 rgb_8bit 与透明度 alpha 格式化为标准 CSS #rrggbb 或 rgba(...) 字符串。"""
    red, green, blue = rgb_8bit
    if alpha >= 1.0:
        return f"#{red:02x}{green:02x}{blue:02x}"
    rounded = round(max(0.0, alpha), 3)
    if rounded >= 1.0:
        return f"#{red:02x}{green:02x}{blue:02x}"
    return f"rgba({red}, {green}, {blue}, {rounded:g})"
