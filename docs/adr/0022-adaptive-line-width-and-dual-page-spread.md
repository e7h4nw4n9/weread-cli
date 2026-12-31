# 自适应阅读行宽（汉字数相对单位）与视口层双页对开

## 背景

此前图形阅读页直接以整个终端阅读区的像素宽度作为 WeasyPrint 的 `@page` 尺寸（仅扣除左右固定 `margin_x = 32px`）。在大尺寸宽屏显示器或最大化终端中，正文单行过宽会显著降低阅读效率。

同时本项目的正文像素字号定义为 `font_size = 1.8 * cell_width * font_scale`（1x 屏与 macOS 2x Retina 屏的 `cell_width` 相差约一倍），若以固定像素 `px` 定义行宽，同一份配置在不同 DPI 屏幕或调整字号后每行字数会大幅漂移；此外，若在 WeasyPrint 中改用 CSS `column-count: 2` 实现双栏，会破坏单页纵向单调的 `top/bottom` 坐标假设、复杂电子书样式兼容性与注释/光标定位精度。

## 决策

1. **以汉字数相对单位定义目标行宽，归入只读本地整体配置**：
   - 在 `~/.config/weread-cli/config.toml` 的 `[reader]` 新增 `line_width`（默认 `36`，允许 `0` 表示不限制或 `20–120` 整数）与 `page_layout`（默认 `"auto"`，支持 `"auto"` / `"center"` / `"full"`），沿用 [ADR-0021](./0021-local-config-book-layout-and-reset.md) 的只读配置与单字段非法回退边界，不扩展 SQLite **单书排版覆写**表与阅读页快捷键。
   - 目标内容宽度按默认 1.0 倍**阅读字间距倍率**下的汉字步进基准计算：`line_width × font_size × (1 + 0.16)`。该基准在中文下默认呈现约 36 汉字/行（符合 W3C `clreq` 30–40 字推荐范围），在英文下自然呈现约 70–80 拉丁字符/行（无需另设英文字符数配置），且天然 DPI 无关、随字号等比缩放，同时在运行期微调 `letter_spacing_scale` 时保持版心稳定不抖动。
2. **三档自适应几何与终端列对齐**：
   - 新增纯函数几何模块 `rendering/page_layout.py`，根据视口终端行列数、单元格尺寸、像素字号、`margin_x`、`line_width` 与 `page_layout` 计算 `PageLayoutGeometry`（所有水平槽位严格对齐终端字符列以保证 Kitty/Sixel 清晰度）。
   - 单页目标列宽取 `ceil((目标内容宽 + 2 * margin_x) / cell_width)`，并以净内容区最低尺寸兜底、以视口总列数为上限；双页纯留白中缝列宽取 `max(2, round(font_size / cell_width))`。
   - 当 `page_layout = "full"` 或 `line_width = 0` 时全宽单栏铺满；当 `page_layout = "auto"` 且 `2 * page_cols + gutter_cols <= viewport_cols` 时进入左右**双页对开**并整体居中；其余情况单栏居中（窄屏下自然贴满视口）。
3. **WeasyPrint 单页渲染 + 视口层双页对开，共享会话渲染缓存**：
   - WeasyPrint 始终按单页像素宽度 `page_width` 排独立逻辑页，保持 `page_spans`、`character_cells`、`page_annotations` 与插图缩放语义完全不变。
   - 视口组件 `ContinuousPages` 与覆盖层 `AnnotationOverlay` / `CursorOverlay` 按 `PageLayoutGeometry` 的槽位宽度与 `(x, y)` 偏移定位单页或左右对开两页。
   - 渲染子进程载荷新增可选 `columns` 提示，仅用于首帧同步预栅格化目标对开的左右两页（及后台下一章预渲染双页前两页），**不进入** `RenderFingerprint`；由于单栏居中与**双页对开**使用相同的单页像素宽 `page_width`，窗口跨阈值缩放切换单/双页可直接命中**会话渲染缓存**，免除重新分页。
4. **双页交互与锚点保位约定**：
   - 双页模式下翻页以整个对开（2 页）为单位，顶部状态栏在两页同屏时展示 `第 1-2/N 页`，奇数末页右页留白并展示 `第 N/N 页`。
   - 重排、窗口缩放、注释跳转与返回均对齐至包含目标锚点的对开，且重排不改写**阅读更新时间**；按 `c` 进入**注释选取模式**时一次性为左右两页可见注释统一编号叠印角标。

## 权衡与边界

- 选择「视口层双页对开」而非 CSS `column-count: 2`，牺牲了跨栏流式排版（如单段横跨两栏的杂志样式），但换取了 100% 稳定的电子书分页兼容性、精确的单页坐标映射以及单/双页切换时的缓存零重排复用。
- 不将 `line_width` / `page_layout` 放入运行期快捷键与 SQLite 单书覆写，避免配置面与持久化表结构膨胀；用户如需临时切换宽屏展示可修改 `config.toml` 或直接缩放终端窗口/字号。
