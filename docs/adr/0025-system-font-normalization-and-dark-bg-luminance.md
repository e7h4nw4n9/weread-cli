# 0025: 系统默认正文字体、四类语义备选字体与暗底光栅化亮度校准

## 背景

在暗色终端中长期阅读暴露出两类耦合问题：

1. **字体替换过重且回退分裂**：此前默认正文字体为 `'Songti SC', serif`，`book_style.py` 对未安装的商业原书字体采取“保留原名 + 零散前置 `'Verdana'` + 追加兜底链”，同时楷体/仿宋/等宽分支硬编码回落 `'Songti SC'` 而忽略用户 `[reader].font_family` 配置；此外，未声明 `lang="zh-CN"` 的章节在 macOS Pango 下遇到 `sans-serif`/`serif` 会落入日文 `Hiragino` 字形。
2. **暗底文字感知亮度明显低于同窗口终端文本**：本机 WeasyPrint 70 + PDFium 实测显示，`Songti SC` 在 18–24px 下超过 95% 的笔画像素处于低 alpha 半透明态（`Kaiti SC` / `STFangsong` 有效发光量更低 28%–45%）；而 PDFium 输出的线性覆盖率 alpha 缺少 macOS CoreText 茎干加深，在深色终端背景上按 sRGB 混合会额外损失 20%–42% 物理亮度；同时有色批注对比度下限卡在 `4.5:1`，且原书 `opacity` 与细字重（`100–300`/`lighter`）被原样透传。

## 决策

1. **正文默认改用可控系统无衬线字体链并补齐中文语言属性**：
   - 将**本地整体配置**默认正文字体更新为 `'PingFang SC', 'Hiragino Sans GB', 'Heiti SC', sans-serif`（兼顾无 MobileAsset 的干净 macOS 系统内置字体），并在排版输入层为缺失 `lang` 属性的章节文档补设 `lang="zh-CN"`。
   - 修订 [ADR-0021](./0021-local-config-book-layout-and-reset.md) §4：继续保留 `[reader].font_family` 可选覆写入口，并使全部备选字体族的最终中文兜底统一回落至当前生效的正文字体而非硬编码 `'Songti SC'`。
2. **简化原书排版样式规范化为四类语义备选字体族并收口退化样式**：
   - 剥离未命中备选类别的原书 `font-family` 声明（自然继承正文默认字体），移除未安装商业字体保留逻辑与零散 `'Verdana'` 前置。
   - 仅保留**楷体**、**仿宋**、**宋体/明体**与**等宽**四类语义备选字体族用于正文内注释、批注、引文、古文与代码（楷/仿先以 `'Songti SC'` 与无衬线正文区分再兜底正文默认字体；仅当原书显式声明宋体/明体或单独声明 `serif` 时才归入宋体族，避免无衬线商业字体尾随通用 `serif` 误判）。
   - 将原书 `<400` / `lighter` 细字重钳制为正常字重，剥离 `0 < opacity < 1` 半透明声明（保留 `opacity: 0` 隐藏语义）。**可交互注释**弹窗继续走 Textual 终端原生文本渲染，与图形排版链路保持零耦合原样不动。
3. **暗底光栅化物理线性光逆 sRGB 亮度校准与批注对比度提升**：
   - 在光栅化 `seam`（`rendering/render_worker.py`）仅当终端背景 WCAG 相对亮度 `< 0.2` 且生效前景色亮于背景色（`L(fg) > L(bg)`）时，基于 PDF 页面自带的图像对象边界框排除**正文插图**区域，仅对非插图半透明像素（`0 < alpha < 255`）应用按实际 `(foreground, background)` 构造并缓存的 256 项线性光逆 sRGB 合成 LUT：先经光滑幂次 `cov = (alpha / 255) ** 0.85` 补齐 PDFium 缺失的 macOS CoreText 茎干加深，再二分求解 `relative_luminance(composite_over_background(fg, a_srgb, bg)) == bg_l + cov * (fg_l - bg_l)` 并施加单调非变暗守卫，严格保持 `0`/`255` 不变且在饱和前景色下无过冲；浅色背景或非浅字深底完全跳过。
   - 延迟单页 `rasterize` 任务载荷支持可选 `background` 与 `foreground` 字段（缺省 `background` 时安全跳过校正；有 `background` 但缺省 `foreground` 时回退中性亮前景色 `#e0e0e0`；缺省字段不向下游透传多余关键字参数），严格保持 [ADR-0019](./0019-render-worker-seam-and-native-test-boundary.md) 的 `RenderWorker` 五成员协议向后兼容。
   - 将 `color_contrast` 的有色批注最低可读对比度目标从 `4.5:1` 提升至 `5.5:1`（保色相不变），并在 `macos_native` 渲染契约测试中以保留 alpha 的合成有效亮度断言替代丢弃 alpha 的 RGB 校验。

## 权衡与边界

- **兼容既有字距与缓存模型**：[ADR-0016](./0016-cjk-latin-letter-spacing.md) 的中英文双基准**阅读字间距倍率**实测覆盖 `PingFang SC` 与 `Songti SC`，无需调整字间距基准；**会话渲染缓存**指纹已包含 `font_family` 与 `background`，自然区分新字体与暗底校准产物。
- **不直接把正文默认字重抬升至 `500`**：选用系统无衬线 `Regular` + 温和暗底 alpha 校正，而非强行将正文设为 `Medium`，以保留正文与原书加粗文字的清晰视觉层次。
- **图片保护零跨进程元数据传输**：直接利用 `pypdfium2` 读取 PDF 页面中的图像对象边界框保护**正文插图**，避免把 WeasyPrint 图片坐标经缓存与跨进程载荷往返透传。
