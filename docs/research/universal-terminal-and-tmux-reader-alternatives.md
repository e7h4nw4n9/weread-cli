# 任意终端软件与 `tmux` 等复用器下加载展示阅读页面的替代方案调研

> 调研目标：回答 `weread-cli` 是否存在可在**任意终端软件**以及 **`tmux` / `Zellij` / `GNU Screen` 等终端复用器**中稳定加载和展示阅读页面的替代方案，系统梳理各方案的技术前提、能力边界、一手兼容矩阵与工程权衡。
>
> 证据约束：本报告本地现状严格基于本仓库源码、ADR 与锁定依赖源码；外部协议、终端与复用器能力严格追溯至官方规范、官方文档、官方源码仓库、变更日志及 Unicode 标准码表。凡未在一手资料中证实的细节均已明确标注。

---

## 1. 核心结论摘要（TL;DR）

针对“是否存在可在任意终端软件 + `tmux` 等复用器中加载阅读页面的替代方案”，答案取决于**阅读呈现目标**的界定，必须将两类目标严格区分：

1. **目标一：保留像素级光栅排版（原书 XHTML/CSS 经 WeasyPrint + PDFium 栅格化为整页位图）**
   - **结论：不存在任何可覆盖“任意终端 + `tmux` / `GNU Screen`”的终端图形协议方案。**
   - 终端图形生态在底层呈现结构性分裂：**Kitty / Ghostty 明确拒绝 Sixel**，**Windows Terminal / Foot / VS Code 集成终端支持 Sixel 而不支持 Kitty Graphics Protocol（KGP）**，**Alacritty 与 macOS `Terminal.app` 对 KGP 与 Sixel 均不支持**；而 KGP 面向复用器的核心原语 **Unicode Placeholders（`U=1` / `U+10EEEE`）** 目前仅在 Kitty、Ghostty、新版 iTerm2 中得到完整支持，在 Konsole、WezTerm 稳定版等支持基础 KGP 的终端中依然不可用。
   - 复用器侧同样存在断层：`tmux` 默认关闭 `allow-passthrough`（且原生图像支持依赖编译开关 `--enable-sixel` / `--enable-images` 与较新版本），`GNU Screen` 上游无原生图形协议支持。
   - 若试图把光栅化后的中文书页转成 Unicode 字符马赛克（Half-block / Quadrant / Sextant / Octant / Braille），经定量计算，单页每个汉字仅能分得约 `1.9–3.9` 个等效水平像素，远低于中文字形 `12×12`～`16×16` px 的最低可读点阵门槛，**对整页中文文本阅读完全不可用**。
   - 唯一能同时保留像素级 HTML/CSS 排版又不受终端图形协议约束的路线，是**脱离终端图形面**（方案 D：TUI 控制面 + 本地浏览器 / WebView 外部渲染面），但这会打破纯终端单窗体验，并在 SSH / 无头远程场景下显著受限。

2. **目标二：流式中文文字阅读（终端字符网格排版，放弃同屏多字号/原生 CSS 栅格）**
   - **结论：存在且有成熟路径——方案 A（终端原生字符排版）与方案 C（原生字符正文 + 按能力分层的正文插图渲染）。**
   - 基于 `Textual` / `Rich` 的标准 ANSI/UTF-8 字符网格渲染可在**任意终端软件**（含 macOS `Terminal.app`、Alacritty、Windows Terminal、VS Code 终端）以及 **`tmux`、`Zellij`、`GNU Screen`、SSH** 中实现接近 100% 的通用可用性，并自动完成 `truecolor → 256色 → 16色 ANSI` 色彩降级。
   - 更关键的是，本仓库已建立与渲染形态无关的**正文版本**与**阅读锚点**（`PreparedDocument` / `SourceRun` / `ContentAnchor`，见 `docs/adr/0002-source-anchors.md`）以及无界面依赖的会话协调层（`ReadingSessionCoordinator`），**方案 C** 可在不改写进度存储与云端同步协议的前提下，既作为非图形/复用器环境的通用阅读模式，又可与现有图形模式共享同一套阅读锚点并存。

---

## 2. 本仓库现状诊断（基于一手源码）

### 2.1 当前阅读页对终端与宿主机环境的 7 项强依赖

当前 `weread-cli` 采用「XHTML/CSS → WeasyPrint 70.0 分页 → PDFium 栅格化 PNG → `textual-image==0.13.2`（Kitty TGP / Sixel）整页绘屏 + Pillow 合成覆层」的纯图形阅读架构。逐层检查源码可确认 7 项硬依赖：

| # | 依赖层 | 精确源码位置 | 具体机制与拦截效果 |
| --- | --- | --- | --- |
| 1 | **启动期操作系统硬门禁** | `src/weread_cli/terminal/startup.py:119-120` | `if sys.platform != "darwin":` 直接记录失败项并阻止启动；`src/weread_cli/cli.py:34-39,150-153` 在进入 TUI 前将任何 `report.issues` 视为致命错误以退出码 `1` 终止进程。 |
| 2 | **启动期裸转义序列探针（无复用器封装）** | `src/weread_cli/terminal/startup.py:46-97` | 在 `tty.setcbreak` 模式下直接向 `sys.stdout` 写出未封装的 5 组查询：`ESC _G i=31,s=1,v=1,a=q,t=d,f=24;AAAA ESC \`（KGP 探测）、`ESC [c`（DA1 查 Sixel 属性 `4`）、`ESC [16t`（XTWINOPS 单元格像素尺寸）、`ESC ]10;?` 与 `ESC ]11;?`（OSC 10/11 前背景色）。 |
| 3 | **三项终端回复全为硬前置条件** | `src/weread_cli/terminal/startup.py:134-145` | 即使在 `~/.config/weread-cli/config.toml` 配置 `[rendering].protocol = "kitty"` 或 `"sixel"` 跳过协议探测，仍强要求 `cell_width > 0`、`cell_height > 0`（来自 `CSI 16t`）且 `foreground`、`background` 非空（来自 `OSC 10/11`），缺一即阻断启动。 |
| 4 | **显式禁止文字回退与半块回退** | `src/weread_cli/terminal/startup.py:205-218`<br>`src/weread_cli/terminal/terminal.py:147-149`<br>`src/weread_cli/ui/reader.py:528-532` | `initialize_graphics()` 临时置空 `sys.__stdout__` 绕过 `textual-image` 导入期自动探测，再将 `renderable.Image` 硬绑定为 `TGPImage` 或 `SixelImage`（排除了 `textual-image` 内置的 `HalfcellImage` / `UnicodeImage`）；`has_graphics_protocol()` 仅认可 `(TGPRenderable, SixelRenderable)`；`ReaderScreen.load_chapter()` 明确抛出 `ContentError("图像协议不可用，请退出后运行 weread doctor 检查终端；不提供文字回退。")`。 |
| 5 | **锁定 `textual-image==0.13.2` 的 TGP 仅实现 Unicode Placeholders (`U=1`)** | `.venv/.../textual_image/renderable/tgp.py:25-55,132-133,169-193`<br>`src/weread_cli/terminal/terminal.py:44-100` | `TGPRenderable` 不实现传统直接放置，全部图像均通过 `a=p,U=1` 虚拟放置 + `U+10EEEE` 及 3 个组合变音符（行列与 ID 高 8 位）+ 24-bit RGB 前景色（编码 ID 低 24 位）渲染；受限于 297 个变音符表，单张图最大支持 `297×297` 单元格。且 `terminal.py` 通过猴子补丁将 `_send_tgp_message` 路由至 Textual `driver._writer_thread` 单一 FIFO 流，并修正 `cleanup()` 为 `a=d,d=I,i=<id>,q=2`（见 `docs/adr/0024-tgp-single-stream-and-fast-overlay-rendering.md`）。 |
| 6 | **运行期像素尺寸轮询与整页像素几何** | `src/weread_cli/terminal/terminal.py:158-176`<br>`src/weread_cli/ui/graphics_screen.py:334,430-460,925-927`<br>`src/weread_cli/rendering/page_layout.py:126-183` | `font_size = 1.8 * cell_width * font_scale`，整页像素宽高与单/**双页对开**槽位均按 `cell_width`/`cell_height` 换算；每 0.5 秒通过只读 `TIOCGWINSZ` ioctl（`get_tiocgwinsz()`）检测跨屏像素变化。 |
| 7 | **像素级位图覆层与原生排版子进程** | `src/weread_cli/ui/continuous_pages.py:174-196,235-305`<br>`src/weread_cli/ui/selection_overlay.py:242-334`<br>`src/weread_cli/ui/annotation_overlay.py:79-135`<br>`src/weread_cli/ui/overlay_lifecycle.py:40-128`<br>`src/weread_cli/rendering/native_check.py:24-70` | **光标定位态**、**可视选区**、**阅读行号覆层**与**注释选取模式**角标均通过 Pillow 复制书页 PNG、合成新 RGBA 位图再经 TGP/Sixel 整页重传；Sixel 路径额外依赖 `composite_sixel_edges()`（`rendering/terminal_image.py:8-35`）且无法走免重排快速路径（`overlay_lifecycle.py:53-67`）。启动期还强制拉起 `native_check.py` 验证 Pango、WeasyPrint 70.0、PDFium 与中文正文字体（默认 `Songti SC`）。 |

> **剪贴板补充**：`src/weread_cli/terminal/clipboard.py:47-89,112-131` 在 macOS 下优先调用 `/usr/bin/pbcopy`，失败后回退直接向 TTY 写出裸 `OSC 52`（`\x1b]52;c;<b64>\x1b\\`）。

### 2.2 为什么在非支持终端与 `tmux` / `Zellij` / `GNU Screen` 中失败或错位

1. **在非图形终端（如 macOS `Terminal.app`、Alacritty）中**：
   - `startup.py:46-48` 发出的 KGP APC 与 DA1 均不返回图形能力，直接卡死在启动检查；即使强行配置 `rendering.protocol = "kitty"` 或 `"sixel"`，终端也无法解析相应控制序列，页面表现为空白或乱码。
2. **在 `tmux` 中失败的叠加链条**：
   - **第一关（启动探测即失败）**：尽管 `textual-image==0.13.2` 的 `tgp.py` 在发送图像时调用了 `prepare_terminal_sequence()`（内部检测 `os.environ.get("TMUX")` 并包裹 `\x1bPtmux;...\x1b\\`，见 `textual_image/_tmux.py:3,19-21`），但本仓库 `startup.py:46-48` 的启动探测序列**未做任何 `tmux` DCS 透传包裹**。`tmux` 会拦截或吞没裸 `\x1b_G...` APC 查询；且 `tmux` 默认 `allow-passthrough off`，即便包裹也会被拦截。
   - **第二关（单元格像素与颜色查询异常）**：老版本或特定外层终端下的 `tmux` 对 `CSI 16t`、`TIOCGWINSZ` 的 `ws_xpixel`/`ws_ypixel` 可能返回 `0` 或超时，导致 `startup.py:138-145` 报错，或运行期 `refresh_terminal_capabilities()`（`terminal.py:170`）返回 `None`。
   - **第三关（Sixel 与 TrueColor 链路差异）**：`textual_image/renderable/sixel.py:83-91` **未调用** `prepare_terminal_sequence()`，强依赖 `tmux` 本身以 `--enable-sixel`/`--enable-images` 编译启用原生 Sixel；而 TGP 的 `U+10EEEE` 占位符依赖 24-bit RGB 前景色传递 `image_id` 低 24 位（`tgp.py:185`），若 `tmux` 未启用 `Tc`/`RGB` 透传，前景色被量化为 256 色，终端将因找不到对应 `image_id` 而只显示缺字框或空白。
   - **第四关（双流/清屏与切窗重绘）**：`allow-passthrough` 仅盲转发 APC 负载而不理解 KGP 图像生命周期，在 `tmux` 切窗、分屏缩放或 `copy-mode` 滚动时，外层终端显存状态与 `tmux` 虚拟屏幕状态易失步（详见第 3.2.1 节）。
3. **在 `Zellij` 与 `GNU Screen` 中**：
   - `Zellij` 0.31.0 起支持原生 Sixel、0.45.0（2026 年 8 月）起支持原生 KGP，但前提是外层宿主终端支持对应协议，且本仓库启动期的 `CSI 16t` / `OSC 10/11` 与 `U=1` 占位符在 `Zellij` 下的完整组合兼容**未在本仓库实测证实**（`startup.py:136` 当前提示也要求退出终端复用器）。
   - `GNU Screen` 上游无原生 Sixel 或 KGP 支持，也不维护图形图像缓冲区，当前图形渲染链路完全不可用。

> **既有文档一手勘误记录**：本仓库既有调研文档 [`docs/research/terminal-graphics-overlay-rendering.md`](terminal-graphics-overlay-rendering.md) 第 60 行表格中将 Ghostty 对 Sixel 的状态记为「兼容（非首选）」。经本次核查 Ghostty 官方 GitHub 仓库（[Discussion #2496](https://github.com/ghostty-org/ghostty/discussions/2496)、[Issue #5832](https://github.com/ghostty-org/ghostty/issues/5832)），**Ghostty 明确不支持 Sixel 且官方表态不计划支持**，仅支持 Kitty Graphics Protocol。后续架构决策应以该一手事实为准。

### 2.3 仓库内已存在的降级先例与架构接缝

尽管当前阅读页强绑定图形渲染，但本仓库在领域层已经沉淀了高度清晰、与像素渲染解耦的架构资产：

1. **独立于分页与渲染后端的规范化正文与阅读锚点（核心接缝）**：
   - `src/weread_cli/reading/source_positions.py:95-250` 将原始 XHTML / TXT 解析为 `PreparedDocument`（含稳定**正文版本** `revision` 与有序 `SourceRun` 映射），且已为每个**正文片段**附加 `paragraph_id`、`hard_breaks_before`、`whitespace_before`、`preserve_newlines`（见 `src/weread_cli/core/positions.py:25-46`、`docs/adr/0002-source-anchors.md`）。
   - `ContentAnchor(run_id, text_offset, revision)`（`core/positions.py:16-23`）与分页方式、像素尺寸、终端类型完全无关——这意味着**无论后端是 WeasyPrint 位图还是终端字符网格，均可读写完全一致的本地 SQLite 进度与云端 UTF-16 坐标**。
2. **已存在的纯文本块解析器（未接阅读视图）**：
   - `src/weread_cli/reading/document.py:34-95` 的 `parse_content()` 已可将 `ChapterDocument`（HTML 与 TXT）按出现顺序解析为 `list[str | ImageReference]`，并过滤 `<head>/<script>/<style>` 与 `qqreader-footnote` 脚注标记（目前用于图片资源抽取链路）。
   - 此外 `docs/adr/0002-source-anchors.md:11` 曾留有历史设计注记：「文字诊断视图的主动章节选择记录章首，精确文字滚动与跨模式位置对齐留给文字模式票据」，表明领域模型设计之初即为跨模式锚点对齐预留了概念基础。
3. **无界面依赖的阅读会话协调器与输入状态机**：
   - `src/weread_cli/reading/session_coordinator.py`、`src/weread_cli/reading/reading_resume.py`、`src/weread_cli/reading/reading_clock.py`、`src/weread_cli/reading/annotation_navigator.py`、`src/weread_cli/ui/selection_input.py` 与 `src/weread_cli/ui/keybindings.py` 均不依赖 `textual-image` 或图形协议。
4. **登录页的图形/字符自动降级先例**：
   - `src/weread_cli/ui/login.py:31-45,148-171` 已在二维码展示中实现了 `if has_graphics_protocol(): ... else: qr.update(qr_text(url))`，使用半高字符 `" ▄▀█"` 作为非图形终端降级方案。
5. **现有 `RenderWorker` 接缝的边界限制**：
   - `src/weread_cli/rendering/graphics_render.py:127-150` 与 `docs/adr/0019-render-worker-seam-and-native-test-boundary.md` 定义的 `RenderWorker` 协议仍以「输入像素宽高 → 输出 PNG 路径 + 像素坐标 `PageSpan`」为契约。因此，若新增字符排版阅读器，接缝不应强塞在 `RenderWorker` 内部，而应上移至 `ReaderScreen`（`src/weread_cli/ui/reader.py:528-571`）调度具体阅读视口屏幕（`GraphicsScreen` vs 新的字符/混合阅读屏幕）的层级。

---

## 3. 候选替代方案全景调研

### 3.1 方案 A：终端原生纯文本 / 富文本排版渲染（Character-cell TUI）

#### 技术原理
绕过 WeasyPrint / PDFium / 终端图像协议，直接在 Python 进程内将微信读书章节 XHTML/TXT（结合 `PreparedDocument` 与规范化样式信息）解析为结构化块与行内样式树（标题、段落、引用块、列表、代码块、表格、强调/斜体/彩色批注、脚注标记、插图占位），再按终端实际字符列数与行数进行 CJK 宽字符折行与分页（或双栏并排），交由 Textual / Rich 输出纯 ANSI/UTF-8 字符网格。

#### 一手规范与框架能力核查（Textual 6.12.0 / Rich 15.0.0）
- **色彩系统自动探测与无损降级**：
  - 查阅本机锁定版本 `rich==15.0.0` 源码 `Console._detect_color_system()`（与 [Rich Console 文档](https://rich.readthedocs.io/en/stable/console.html) 一致）：优先检测 `COLORTERM`（`truecolor`/`24bit` → `ColorSystem.TRUECOLOR`），否则按 `$TERM` 后缀匹配 `256`（`ColorSystem.EIGHT_BIT`）或回退 `ColorSystem.STANDARD`（16 色 ANSI），在非 TTY 或 `dumb` 终端返回 `None`。Rich 渲染层会自动将任意 24-bit RGB 颜色量化映射到当前色彩空间，无需业务代码维护多套调色板。
  - 根据 [Textual 官方 FAQ / 文档](https://textual.textualize.io/FAQ/)，Textual 完整支持 Linux、macOS 与 Windows（Windows Terminal），并在 `Terminal.app` 等 256 色终端下自动降级运行（注：macOS Tahoe 起内置 `Terminal.app` 已新增 24-bit TrueColor 支持，旧版 macOS `Terminal.app` 为 256 色）。
- **`tmux` 兼容性与配置边界**：
  - 在 `tmux` 中，Textual/Rich 字符渲染原生可用，无需开启 `allow-passthrough` 或任何特殊编译选项。
  - 若希望在 `tmux` 中保留 24-bit 真彩与鼠标滚动，依据 [tmux 官方 Wiki/手册](https://github.com/tmux/tmux/wiki/FAQ) 与 Textual 文档，通常只需标准终端配置（如 `set -g default-terminal "tmux-256color"`、`set -as terminal-overrides ",xterm*:Tc"` 或 `terminal-features '*:RGB'`，以及 `COLORTERM=truecolor`、`set -g mouse on`）；即便用户**完全不配置 `tmux.conf`**，Rich 也会平滑退化至 256 色/16 色正常阅读，不会报错或错位。
- **SGR 文本修饰与下划线/批注兼容边界**：
  - 检查本机 `rich==15.0.0` 的 `rich.style.Style._style_map`：
    `{0: '1'(bold), 1: '2'(dim), 2: '3'(italic), 3: '4'(underline), 4: '5'(blink), 6: '7'(reverse), 8: '9'(strike), 9: '21'(underline2), ...}`。
  - 标准 ANSI `SGR 1/2/3/4/7/9` 与前/背景色在几乎全部现代与传统终端、`tmux`、`Zellij`、`GNU Screen` 中通用（少数极简终端可能将 `italic` 渲染为反显或忽略 `dim`，但绝不破坏字符网格对齐）。
  - 对于波浪下划线（`SGR 4:3`，常用于划线/批注区分）与独立下划线颜色（`SGR 58`），该扩展源自 [Kitty Styled Underlines 协议](https://sw.kovidgoyal.net/kitty/underlines/)：`Rich` 的 `Style` 当前不原生生成冒号子参数 `4:3`；在 `tmux` 中也需外层终端支持并配置 `Smulx` / `Setulc` 或 `terminal-features '*:usstyle'`（见 [tmux 源码/文档](https://github.com/tmux/tmux)），否则可能被忽略或退化为普通下划线。因此生产实现应以**标准 ANSI 下划线（`SGR 4`）+ 背景色/前景色高亮**作为通用兜底，将 `SGR 4:3` 视为可选增强。
- **CJK 宽字符折行陷阱（一手工程细节）**：
  - 字符排版依赖 Unicode East Asian Width（`W`/`F` 占 2 列，`Na`/`H` 占 1 列）。但 `East_Asian_Width = Ambiguous (A)` 字符（如部分中文书常见破折号、引号、希腊字母、序号 `①②`）以及带变体选择符（`U+FE0E`/`U+FE0F`）的 Emoji，在不同终端与不同版本 `wcwidth` / 终端字体中宽度存在 1 列 vs 2 列的差异，可能导致行尾错位。需在排版层对 `Ambiguous` 字符做明确策略（如统一宽度表或保守留白）并在 `tmux` / 主流终端核验。

#### 能力边界与权衡
- **优势**：
  - **100% 终端与复用器通用性**：支持任意终端软件（含 `Terminal.app`、Alacritty、Windows Terminal、VS Code、PuTTY 等）、`tmux`、`Zellij`、`GNU Screen`、SSH 远程会话，零额外用户配置；
  - **亚毫秒级响应与零闪烁**：无 PNG 编解码、无位图合成、无跨 FD 图形字节流撕裂风险；**光标定位态**、**可视选区**、**阅读行号覆层**与**注释选取模式**直接以字符单元 SGR 样式渲染；
  - **原生字体清晰度与轻量依赖**：由宿主终端原生矢量字体引擎渲染中文，无需绑定 WeasyPrint / Pango / PDFium / macOS `Songti SC`，天然跨平台（macOS / Linux / Windows）。
- **硬限制**：
  - **单一字号与单一等宽网格**：终端无法在同一画面内混排大号标题字体、常规正文宋体、引用楷体与小号上标脚注，也无法实现连续像素级**阅读字号倍率**和**阅读字间距倍率**调节（字号缩放只能依赖宿主终端自身 `Cmd +`/`-`，行距只能以整行空行调节）；
  - **非纯文本内容受限**：**正文插图**无法在纯字符模式下直接显示（只能显示 `[插图: alt]` 占位）；复杂多列 HTML 表格在窄屏下折行困难；LaTeX/MathML 数学公式、内嵌 SVG 图表与扫描版/固定版式/漫画类电子书无法保真呈现。

---

### 3.2 方案 B：终端图形协议的跨终端与复用器兼容方案

#### B1. Kitty Graphics Protocol (KGP) + Unicode Placeholders (`U=1`, `U+10EEEE`) + 复用器透传

- **一手协议机制（[Kitty Graphics Protocol 官方规范](https://sw.kovidgoyal.net/kitty/graphics-protocol/#unicode-placeholders)）**：
  - 传统直接放置（Direct placement）由终端按当前光标坐标在图形层贴图，复用器（尤其是 `tmux`）无法感知其边界，分屏、滚动、清屏时图像会穿帮、残影或错位。
  - **Unicode Placeholders（`a=p,U=1`）** 专为复用器与 TUI 布局引擎设计：先通过 APC（`\x1b_G...\x1b\\`）传输图像并创建虚拟放置（`U=1`），随后在屏幕字符网格中输出由 `U+10EEEE` + 组合变音符（编码行号、列号与 `image_id` 高 8 位）组成的普通文本，并用 **24-bit RGB 前景色**编码 `image_id` 低 24 位（本仓库锁定的 `textual-image==0.13.2` 正是仅实现了该模式，见 `tgp.py:169-193`）。
- **隐藏硬前提（常被忽略）**：
  - 因为 `image_id` 低 24 位编码在 `SGR 38;2;R;G;B` 前景色中，**KGP Unicode Placeholders 强依赖全链路 24-bit TrueColor 无损透传**。在 `tmux` 中若未配置 `Tc`/`RGB` 导致前景色被降级为 256 色，终端解码出的 `image_id` 会失真，图像完全不显示。
- **复用器一手支持现状**：
  - **`tmux`（[github.com/tmux/tmux](https://github.com/tmux/tmux)）**：
    - `tmux 3.2` 起引入 `allow-passthrough` 选项（默认 `off` 出于安全考虑），后续版本支持 `on` 与 `all`（允许非活跃/后台 pane 透传）；应用必须将每段 APC 包裹在 `\x1bPtmux;...\x1b\\` 中并将内部所有 `\x1b` 双写为 `\x1b\x1b`。
    - 据 `tmux` 仓库 `CHANGES` 演进记录，`tmux 3.4` 引入 `--enable-sixel` 编译选项，近期演进（至 `tmux 3.9` 分支/变更）进一步将其扩展为 `--enable-images` 以探索原生接收、裁剪与滚动 KGP 图像；但该特性依赖较新版本及发行版编译开关，非用户默认存量环境可假定存在。
    - 即使启用 `allow-passthrough on`，`tmux` 本身仍不解析透传 APC 的显存生命周期，多 pane / 切窗 / 跨端 `attach` 时显存清理与 `CSI 16t` / `TIOCGWINSZ` 像素查询依然脆弱。
  - **`Zellij`（[zellij.dev](https://zellij.dev/documentation/) / [zellij-org/zellij](https://github.com/zellij-org/zellij)）**：
    - `Zellij 0.45.0`（2026 年 8 月发布）正式新增原生 KGP 支持（配置项 `support_kitty_graphics_protocol`），按 pane 追踪放置、支持缩放/重排/滚回/浮动窗裁剪；但仍要求外层宿主终端支持 KGP。关于 `Zellij 0.45.0` 对 `U=1` Unicode Placeholders 全子集及 `weread-cli` 高频双缓冲覆层的实测兼容性，**未在一手资料中证实**。
  - **`GNU Screen`（[GNU Screen 官方手册](https://www.gnu.org/software/screen/manual/)）**：
    - 上游不支持原生 KGP，也不具备现代图形协议追踪能力，无法承载整页图形阅读。
- **核心回答：KGP + Unicode Placeholders 能否满足“任意终端 + `tmux`”？**
  - **不能。** 它同时卡在三个不可绕过的层级：
    1. **宿主终端层**：Alacritty、macOS `Terminal.app`、Foot、Windows Terminal（[Issue #8389](https://github.com/microsoft/terminal/issues/8389) 长期未落地）、VS Code 集成终端均不支持 KGP；即便支持基础 KGP 的 Konsole 也不支持 `U=1` 占位符，WezTerm 的 `U=1` 支持亦处于演进/PR 阶段（稳定版遇到 `U+10EEEE` 会报缺字警告 `No fonts contain glyphs for these codepoints: \u{10eeee}`，见 `wezterm/wezterm` 议题与 `textual_image/renderable/__init__.py:20-21` 源码注释）。
    2. **复用器层**：`tmux` 默认关闭 `allow-passthrough` 且依赖 `Tc` 真彩透传与像素尺寸探测；`GNU Screen` 完全不支持。
    3. **探测协议层**：嵌套复用器会拦截裸控制序列探测，启动期探测与运行期 `TIOCGWINSZ` 像素更新缺乏统一标准。

#### B2. Sixel 图形协议

- **协议来源与一手机制（[DEC VT340 规范](https://vt100.net/docs/vt3xx-gp/chapter14.html) / [xterm XTSMGRAPHICS](https://invisible-island.net/xterm/ctlseqs/ctlseqs.html)）**：
  - 通过 `DCS` 序列（`\x1bP<P1>;<P2>;<P3>q... \x1b\\`）按每 6 行像素为一条带（sixel band）编码调色板索引位图，使用 RLE 压缩（`!N<char>`）。
- **复用器一手支持现状**：
  - **`tmux`**：`tmux 3.4` 起通过编译选项 `./configure --enable-sixel`（后续统一为 `--enable-images`）原生解析 Sixel、按 pane 裁剪并在重绘/滚动时托管图像；但该能力**依赖编译时开关**（部分系统包管理器或旧版发行版未开启），且外层宿主终端必须支持 Sixel。
  - **`Zellij`**：`Zellij 0.31.0` 起原生支持 Sixel，通过查询宿主终端 DA1 与 `XTSMGRAPHICS` 决定是否向下游通告 Sixel 能力。
  - **`GNU Screen`**：上游不支持原生 Sixel（仅存在第三方社区补丁分支如 `arakiken` 维护版本，不可作为通用前提）。
- **宿主终端分裂（致命死锁）**：
  - 支持 Sixel：iTerm2、WezTerm、Foot、Konsole、Windows Terminal（v1.22+ 起原生支持）、VS Code 集成终端（需开启 `terminal.integrated.enableImages` 与 GPU 加速）。
  - **明确不支持 Sixel**：
    - **Kitty**：作者 Kovid Goyal 明确拒绝实现 Sixel（认为其调色板受限、缺乏真透明与高效传输机制，见 [kovidgoyal/kitty](https://github.com/kovidgoyal/kitty)）；
    - **Ghostty**：官方明确不支持且不计划支持 Sixel（见 [ghostty-org/ghostty Discussion #2496](https://github.com/ghostty-org/ghostty/discussions/2496)、[Issue #5832](https://github.com/ghostty-org/ghostty/issues/5832)）；
    - **Alacritty**：上游明确不实现内联图形协议（见 [alacritty/alacritty Issue #910](https://github.com/alacritty/alacritty/issues/910)）；
    - **macOS `Terminal.app`**：不支持。
  - 这意味着 **Sixel 阵营与 Kitty/Ghostty 阵营天然互斥**，无法单靠 Sixel 覆盖任意终端，且对 `Terminal.app` / Alacritty 依然无解。
- **面向交互式书页覆层的硬约束**：
  1. **调色板上限与量化开销**：DEC VT340 为 16 色，现代终端常见上限为 **256 色**（部分终端经 `XTSMGRAPHICS` 扩展至 1024 色），`textual-image==0.13.2`（`textual_image/_sixel.py:21,196-198`）固定量化至 `MAX_COLORS = 256` 色，彩色插图与抗锯齿彩字存在量化色带与额外 CPU 编码耗时；
  2. **无原生半透明 Alpha 混合**：Sixel 仅支持 `P2=1`（0-bit 保持底色不变的二值全透明，见 `_sixel.py:253-262`），不支持逐像素 Alpha 混合，因此本仓库被迫对整页执行 `composite_sixel_edges()` 预混合抗锯齿边缘（`rendering/terminal_image.py:8-35`），且透明纸面在主题切换或叠层时更脆弱；
  3. **无图像 ID、无双缓冲、传输体积大**：Sixel 没有像 KGP 那样的 `image_id` 显存复用与原子切换，每次光标移动或选区变更都需重新量化并推送整张书页的 ASCII 编码 Sixel 流（单页常达数百 KB 至数 MB），且无法走 `overlay_lifecycle.py:53-67` 的免重排快速路径，在**光标定位态**长按连跳或 SSH 高延迟链路下极易卡顿与整块闪烁。

#### B3. iTerm2 Inline Images Protocol (`OSC 1337`)

- **一手协议规范（[iTerm2 Inline Images 文档](https://iterm2.com/documentation-images.html)）**：
  - 使用专有 `OSC 1337` 序列：`ESC ] 1337 ; File=[arguments]:[base64 data] BEL/ST`（大文件可用 `MultipartFile` 分片），直接内联 PNG/JPEG/GIF 等格式。
- **支持范围**：
  - 主要支持终端为 **iTerm2**、**WezTerm** 与 **VS Code 集成终端**（基于 `xterm.js` image addon，需启用 `terminal.integrated.enableImages`）；Konsole 存在部分支持与修复记录（[KDE Invent MR !599](https://invent.kde.org/utilities/konsole)）。
  - **Kitty、Ghostty、Alacritty、Foot、macOS `Terminal.app`、Windows Terminal** 均不支持或未将其作为目标协议。
- **复用器与覆层局限**：
  - 在标准 `tmux` 下需 `allow-passthrough` + DCS 封装，且缺乏虚拟占位符与坐标锚定机制，分屏裁剪与滚动极易错位；虽然 iTerm2 提供专有 `tmux -CC` 控制模式集成（[iTerm2 tmux Integration 文档](https://iterm2.com/documentation-tmux.html)），但该方案强绑定 iTerm2 自身，无法通用。
  - 协议缺少图像 ID、显存复用、虚拟占位符与精确删除原语，难以承载 `weread-cli` 的高频光标/选区/角标双缓冲覆层。

#### B4. Unicode 字符马赛克 / 伪图形渲染（Half-blocks / Quadrants / Sextants / Octants / Braille）

- **一手原理与字符集标准**：
  - 利用 Unicode 块元素结合每格前景色 + 背景色（2 色/格）在纯文本网格中拼出子像素马赛克。代表实现为 [Chafa](https://hpjansson.org/chafa/) 与 `textual-image==0.13.2` 内置的 `HalfcellImage`（`textual_image/renderable/halfcell.py:74-76`）和 `UnicodeImage`（`unicode.py:15-21`）。
  - 各子像素字符集标准来源：
    - **Half-blocks（`▀` `U+2580`、`▄` `U+2584`）**：`1×2` 子像素/格，Unicode 1.1 Block Elements，字体覆盖几乎 100%；
    - **Quadrants（`▖`–`▟`，`U+2596`–`U+259F`）**：`2×2` 子像素/格，Unicode 1.1 Block Elements，覆盖广泛；
    - **Sextants（`U+1FB00`–`U+1FB3B`）**：`2×3` 子像素/格，[Unicode 13.0 Symbols for Legacy Computing](https://www.unicode.org/charts/PDF/U1FB00.pdf)，Chafa 通过 `--symbols sextant` 支持，但大量系统默认等宽字体缺字；
    - **Octants（`U+1CD00`–`U+1CDE5`）**：`2×4` 子像素/格，[Unicode 16.0 Symbols for Legacy Computing Supplement](https://www.unicode.org/charts/PDF/Unicode-16.0/U160-1CC00.pdf)（2024 年 9 月发布，Chafa 在 [Issue #201](https://github.com/hpjansson/chafa/issues/201) 跟进），终端字体覆盖目前极低；
    - **Braille（`U+2800`–`U+28FF`）**：`2×4` 点阵/格，但物理字形为离散圆点而非无缝像素块，且点间留白导致文字笔画断裂。

- **定量分辨率瓶颈计算（为什么完全无法用于阅读光栅化中文整页）**：
  - 取 `weread-cli` 典型单页排版几何（依据 `GLOSSARY.md:33,38` 与 `rendering/page_layout.py:153-161`）：默认**目标行宽** `36` 汉字/行、1.0 倍字号下 1 汉字约占 `1.8` 列宽，加上页边距，典型单页视口约 **`70 列 × 40 行`**（每页约 `25` 行正文，每行 `36` 汉字）。
  - 对比中文字形客观可读点阵基准：经典点阵汉字最低勉强辨识门槛为 **`12×12` px**（复杂繁体/多笔画字已开始粘连），GB 2312 标准清晰阅读基准为 **`16×16` px**（HZK16）。

| 字符马赛克模式 | 单格等效子像素（宽×高） | `70×40` 格整页等效像素 | 36 字×25 行下每汉字分得像素 | 达到 `12×12` 最低可读所需格数/字 | `120×40` 大屏全屏最多容纳汉字数 | 字体兼容与视觉缺陷 |
| --- | --- | --- | --- | --- | --- | --- |
| **Half-block（`▀▄`）** | `1 × 2` | `70 × 80` px | **`1.94 × 3.2` px** | `12 列 × 6 行` | ~`60` 字（10 字×6 行） | 通用，但中文整页彻底糊成色块 |
| **Quadrant（`▖..▟`）** | `2 × 2` | `140 × 80` px | **`3.89 × 3.2` px** | `6 列 × 6 行` | ~`120` 字（20 字×6 行） | 每格仅 2 色，笔画严重阶梯化 |
| **Sextant（`U+1FB00`）** | `2 × 3` | `140 × 120` px | **`3.89 × 4.8` px** | `6 列 × 4 行` | ~`200` 字（20 字×10 行） | 多种终端字体缺字；仍远低于可读线 |
| **Octant（`U+1CD00`）** | `2 × 4` | `140 × 160` px | **`3.89 × 6.4` px** | `6 列 × 3 行` | ~`260` 字（20 字×13 行） | Unicode 16.0 字体覆盖极差 |
| **Braille（`U+2800`）** | `2 × 4`（离散点） | `140 × 160` 点 | **`3.89 × 6.4` 点** | `6 列 × 3 行` | ~`260` 字（点状断裂） | 点隙破坏中文横竖笔画连续性 |
| *对照：原生字符排版（方案 A）* | *宿主 OS 矢量字体全 DPI* | *Retina 级矢量字形* | ***原生矢量满分辨率*** | *`2 列 × 1 行`* | ***~`1200–2000` 字*** | *100% 锐利可读* |

- **结论**：Unicode 马赛克方案**绝不适合**承接 WeasyPrint 光栅化后的整页中文阅读；但非常适合作为**正文插图**在非图形终端/`tmux` 下的内联预览降级层（以及已落地的半高字符登录二维码 `ui/login.py:31-45`）。

---

### 3.3 方案 C：混合渲染架构（原生字符文本正文 + 按能力分层的插图渲染）

#### 架构设计
将“正文阅读”与“图片显示”解耦：
- **正文层（100% 通用）**：走方案 A 的原生字符网格排版引擎（Textual/Rich），支持标题层级、引用缩进、代码块、列表、原书有彩色批注自适应高亮、行内脚注标记、`target line_width`（直接按 `line_width × 2` 显示列计算）、宽屏双栏并排（两个字符栏 + 中缝留白）、Vim **光标定位态** / **可视选区** / **阅读行号覆层** / **注释选取模式**（全部用原生 SGR 样式亚毫秒绘制）。
- **插图层（按运行时能力自动分层）**：
  1. **Tier 1（高保真）**：宿主终端原生支持 KGP（含 `U=1`）或 Sixel（且非阻断性复用器）时，仅对**正文插图**节点使用图形渲染；
  2. **Tier 2（通用伪图形）**：在不支持图形协议的终端、`Terminal.app`、Alacritty 或未开启透传的 `tmux` / `GNU Screen` 下，插图降级为 Half-block（`textual-image` 已内置 `HalfcellImage`）或可选 Sextant（如 Chafa）预览；
  3. **Tier 3（纯文本/外部查看）**：纯文本 `[插图: alt · 按 o 查看]` 占位符，在支持本机 GUI 的环境可按快捷键交由系统查看器（如 macOS `open` / Quick Look）打开已缓存的本地图片文件。
- **与现有图形引擎的关系**：方案 C 既可以作为独立通用引擎，更可以与现有 WeasyPrint + PDFium + KGP/Sixel 图形引擎**双后端并存**——例如：支持图形协议的原生终端默认（或可配置）使用高保真图形阅读页，非图形终端、`tmux` / `GNU Screen` / SSH 或显式切换模式时自动进入混合字符阅读页。

#### 与本仓库现状的架构契合度与改造成本评估

| 维度 | 与本仓库现有架构的契合度 | 改造成本与技术难点 |
| --- | --- | --- |
| **阅读锚点与进度同步**（`0002-source-anchors.md`） | **极高**：`PreparedDocument`、`SourceRun`、`ContentAnchor`、SQLite `ProgressStore`、云端 UTF-16 映射（`cloud_positions.py`）与 `ReadingSessionCoordinator` 均可 **100% 复用**，图形模式与字符模式之间切回同一本书可精确保位。 | 中低：字符分页器需产出与图形模式同契约的 `(run_id, start, end) → (page, line)` 映射（可复用 `PageMap` 或抽离像素坐标字段为可选）。 |
| **启动检查与依赖治理**（`0003-renderer-adapters.md`、`startup.py`） | **中等**：当前 `startup.py` 与 `cli.py` 将 macOS、图形协议、单元格像素、OSC 10/11 与 Pango/WeasyPrint 全部硬绑定在启动门禁。 | 中等：需拆分「通用基础检查」与「图形引擎按需检查」，将 `rendering.mode`（如 `auto` / `graphics` / `text`）纳入 `config.toml` 配置模型，且在字符模式下容忍无像素尺寸与无 OSC 10/11。 |
| **HTML/CSS 字符排版与双页对开**（`0022`） | **中高**：`page_layout.py` 的单/双栏切换思想可直接复用（字符模式下以显示列宽直接计算，不再依赖 `cell_width`）。 | 中高：需新建一套严谨的 XHTML → 字符行排版器，准确处理块级/行内元素、原书彩色批注（可复用 `rendering/color_contrast.py`）、表格折行、CJK `wcwidth` 与 `SourceRun` 逐字符偏移对齐（特别需确保跨页长段与实体展开字符的锚点精确）。 |
| **Vim 光标、选区与注释交互**（`0023`） | **极高**：`TextSelectionSession`（或去像素化重构）、`SelectionInputController`、`AnnotationNavigator`、`keybindings.py` 可高度复用，且彻底消除 Pillow 位图合成与 TGP 双缓冲复杂度。 | 中低：`reading/text_selection.py` 当前以 `x/top/width/height` 像素字段定位列感（`curswant`），字符模式下只需将列坐标设为字符显示列、行坐标设为行号即可直接复用绝大多数 Vim 移动与纯文本还原逻辑。 |
| **排版参数与单书覆写兼容**（`0021`） | **存在语义差异**：图形模式支持连续 `font_scale`、`line_height`、`letter_spacing_scale`，字符模式字号由宿主终端控制，行距只能离散化（如 `0`/`1` 空行）。 | 中低：需明确字符模式下 `+`/`-` 等快捷键行为（禁用提示或映射为行宽/空行切换），并确保字符模式不覆盖图形模式的 SQLite **单书排版覆写**记录。 |
| **字符页内嵌图形插图** | **视分层策略而定**：若在非图形/`tmux` 环境仅采用 Half-block + 外部查看，无需引入任何协议复杂度；若希望在字符页内同时混排 KGP/Sixel 插图，则仍需处理滚动裁剪与 `tmux` 透传隔离。 | 低（纯 Half-block/占位符）至中高（支持字符页内嵌 KGP/Sixel 滚动裁剪）。 |

---

### 3.4 方案 D：终端控制面 + 外部渲染面（脱离终端图形限制）

#### 形态拆解
1. **本地 loopback HTTP 服务 + 系统浏览器阅读面**：`weread-cli` 的 TUI 保留在任意终端 / `tmux` 中负责登录、书架、目录、进度管理与控制，打开书籍时在 `127.0.0.1:<ephemeral_port>` 启动本地 HTTP/WebSocket 服务，由系统浏览器渲染章节原始 XHTML/CSS 与已缓存本地图片。
   - *注*：Textual 官方生态提供 [`textual-serve`](https://github.com/Textualize/textual-serve)，但其方向相反——它是把整个 Textual TUI 通过 WebSocket 串流到浏览器里运行，并不能解决终端内的图形协议限制。
2. **原生轻量 WebView 窗口**：由 Python 进程拉起本机 WebView（如 macOS `WKWebView` / `pywebview`）作为独立阅读窗口，终端仅作启动器或侧边控制面。

#### 客观权衡与定位冲突
- **优势**：彻底摆脱所有终端图形协议、复用器与字符网格限制；浏览器引擎原生支持完整 CSS、多字体、真矢量缩放、MathML、SVG、复杂表格、固定版式与系统原生鼠标选字，甚至无需维护 WeasyPrint + PDFium + `textual-image` 整条光栅化与覆层链路。
- **硬伤与定位边界**：
  - **破坏终端阅读器核心心智**：用户不得不在终端窗口与浏览器/GUI 窗口之间切换焦点，违背“在终端内完成阅读”的工具定位；
  - **SSH / 远程 `tmux` / 无头主机受限**：远端服务器无法直接弹出本机浏览器或 WebView，用户必须额外配置 SSH 端口转发并手动在本地浏览器访问；
  - **安全与同步复杂度显著上升**：本地 HTTP 端口需引入一次性随机鉴权 Token、严格绑定 `127.0.0.1`、防范 DNS Rebinding / CSRF 泄露私人书籍正文与登录态，同时还要在浏览器端重建快捷键、**阅读锚点**追踪、窗口获焦状态回传（用于**有效阅读时长**统计）及离线缓存桥接。

---

## 4. 综合对比矩阵

### 4.1 矩阵一：主流终端软件（10 款）× 图形与样式能力一手支持矩阵

> 说明：`✅` 官方原生支持；`⚠️` 部分支持、需显式开启或存在关键缺口；`❌` 官方明确不支持或尚未落地。

| 终端软件 | KGP 基础协议 | KGP `U=1` Unicode 占位符 | Sixel 协议 | iTerm2 `OSC 1337` | 24-bit TrueColor | SGR `4:3` 波浪下划线 | 一手信源与关键备注 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| **Kitty** | ✅ | ✅ | ❌ | ❌ | ✅ | ✅ | [Kitty Graphics Protocol](https://sw.kovidgoyal.net/kitty/graphics-protocol/)、[Underlines](https://sw.kovidgoyal.net/kitty/underlines/)；作者明确拒绝 Sixel。 |
| **Ghostty** | ✅ | ✅ | ❌ | ❌ | ✅ | ✅ | [ghostty.org/docs](https://ghostty.org/docs)、[Discussion #2496](https://github.com/ghostty-org/ghostty/discussions/2496)、[Issue #5832](https://github.com/ghostty-org/ghostty/issues/5832)；明确不计划支持 Sixel。 |
| **iTerm2** | ✅（3.5/3.6+） | ✅（近期版本） | ✅ | ✅ | ✅ | ✅ | [iterm2.com/documentation-images.html](https://iterm2.com/documentation-images.html)；支持三协议，但 `U=1` 边界版本依赖较新发行版。 |
| **WezTerm** | ⚠️（需配置开启） | ⚠️（演进中） | ✅ | ✅ | ✅ | ✅ | [wezterm.org](https://wezterm.org/)；需 `enable_kitty_graphics = true`，稳定版遇 `U+10EEEE` 报缺字警告，`U=1` 仍随 PR/nightly 演进（亦见 `textual_image/renderable/__init__.py:21`）。 |
| **Konsole** | ✅ | ❌ | ✅ | ⚠️ | ✅ | ✅ | [invent.kde.org/utilities/konsole](https://invent.kde.org/utilities/konsole)；支持基础 KGP 与 Sixel，但**不支持 `U=1` Unicode Placeholders**（`textual_image` 因此默认优先 Sixel）。 |
| **Foot** | ❌ | ❌ | ✅ | ❌ | ✅ | ✅ | [codeberg.org/dnkl/foot](https://codeberg.org/dnkl/foot)；上游专注 Sixel，不支持 KGP。 |
| **Windows Terminal** | ❌ | ❌ | ✅（v1.22+） | ❌ | ✅ | ⚠️（未在一手资料中证实完整 `4:3` 状态） | [microsoft/terminal](https://github.com/microsoft/terminal)；v1.22 起原生支持 Sixel，KGP（[Issue #8389](https://github.com/microsoft/terminal/issues/8389)）仍未落地。 |
| **VS Code 集成终端** | ❌ | ❌ | ⚠️（需开启设置） | ⚠️（需开启设置） | ✅ | ✅（xterm.js 支持） | [VS Code Terminal 文档](https://code.visualstudio.com/docs/terminal/appearance) / [xtermjs/xterm.js](https://github.com/xtermjs/xterm.js)；基于 `xterm.js` image addon，需启用 `terminal.integrated.enableImages` 与 GPU 加速。 |
| **Alacritty** | ❌ | ❌ | ❌ | ❌ | ✅ | ✅（近期版本支持下划线样式，未在一手资料中逐项核对全部子类型） | [alacritty/alacritty Issue #910](https://github.com/alacritty/alacritty/issues/910)；上游明确不内置任何像素图形协议。 |
| **macOS `Terminal.app`** | ❌ | ❌ | ❌ | ❌ | ⚠️（macOS Tahoe 新增；旧版仅 256 色） | ❌（未在一手资料中证实支持） | Textual 官方文档标注旧版仅 256 色；完全不支持任何终端位图图形协议。 |

### 4.2 矩阵二：主流终端复用器 × 图形协议与查询机制一手支持矩阵

| 复用器 | KGP 支持现状 | Sixel 支持现状 | `OSC 1337` | 像素尺寸 / 颜色查询与典型陷阱 | 一手信源 |
| --- | --- | --- | --- | --- | --- |
| **`tmux`** | ⚠️ **双路径受限**：<br>1. 透传路径（3.2+）：需用户手动设 `allow-passthrough on/all` + 应用做 `\x1bPtmux;...\x1b\\` 包裹 + 启用 `Tc`/`RGB` 真彩 + 宿主终端支持 `U=1`；<br>2. 原生图像路径（3.9 `--enable-images` 演进）：依赖最新源码/编译开关，非存量默认。 | ⚠️ 3.4+ 支持 `./configure --enable-sixel`（后归入 `--enable-images`），可原生裁剪与重绘，但依赖编译开关且要求外层终端支持 Sixel（Ghostty/Kitty 不可用）。 | ⚠️ 仅透传且易错位；深度支持限于 iTerm2 专有 `tmux -CC` 控制模式。 | 历史版本 `TIOCGWINSZ` 返回 `ws_xpixel/ws_ypixel = 0`；裸 APC 探测会被拦截；`OSC 10/11` 2.6+ 起由 tmux 内部缓存管理，高延迟 SSH 下偶有应答泄漏风险。 | [tmux/tmux](https://github.com/tmux/tmux)、[tmux CHANGES](https://github.com/tmux/tmux/blob/master/CHANGES) |
| **`Zellij`** | ✅ **0.45.0（2026-08）起原生支持**：按 pane 追踪、裁剪与滚动（配置项 `support_kitty_graphics_protocol`），仍要求外层终端支持 KGP。*对 `U=1` 高频双缓冲的实测兼容未在一手资料中证实。* | ✅ **0.31.0 起原生支持**：动态探测宿主 DA1/`XTSMGRAPHICS` 后按需通告，要求外层终端支持 Sixel。 | ❌（未在一手资料中证实原生支持） | 仅对外层支持对应协议的终端生效，无法在 `Terminal.app` / Alacritty 上凭空启用图形。 | [zellij.dev 文档与发布说明](https://zellij.dev/documentation/)、[zellij-org/zellij](https://github.com/zellij-org/zellij) |
| **`GNU Screen`** | ❌ 上游不支持 | ❌ 上游不支持（仅第三方非官方分支） | ❌ 上游不支持 | 拦截或破坏现代图形与真彩查询，仅适合纯字符网格 TUI。 | [GNU Screen 手册](https://www.gnu.org/software/screen/manual/) |

### 4.3 矩阵三：候选替代方案工程综合对比

| 评估维度 | 现行纯图形方案（WeasyPrint + KGP/Sixel） | 方案 A：原生字符排版（Textual/Rich） | 方案 B1：KGP + `U=1` + 透传增强 | 方案 B2：Sixel 跨端扩展 | 方案 B4：整页 Unicode 马赛克 | 方案 C：字符正文 + 分层插图（可与图形双后端共存） | 方案 D：TUI 控制 + 外部浏览器/WebView |
| --- | --- | --- | --- | --- | --- | --- | --- |
| **任意终端软件开箱可用** | ❌（强依赖 Kitty/Ghostty 等） | **✅ 100%** | ❌（仅 ~3 款完整支持 `U=1`） | ❌（Kitty/Ghostty/Alacritty/Terminal.app 均不行） | ✅（但文字不可读） | **✅ 100%** | ✅（但脱离终端窗口） |
| **`tmux` / `Zellij` / `Screen` 零配置可用** | ❌ | **✅ 100%** | ❌（需 `allow-passthrough` + `Tc`，Screen 不行） | ⚠️（需编译开关且 Screen 不行） | ✅（不可读） | **✅ 100%**（正文零配置；插图自动降级） | ⚠️（远程/SSH `tmux` 需端口转发） |
| **SSH / 跨平台（Linux/Win）** | ❌（硬锁 macOS + Pango） | **✅ 天然跨平台** | ⚠️（高延迟传输重） | ❌（带宽大、闪烁严重） | ✅（不可读） | **✅ 字符模式天然跨平台** | ❌（无头/SSH 体验割裂） |
| **中文整页可读性与排版保真** | ★★★★★（原书字体/多字号/CSS） | ★★★★☆（矢量清晰，但单字号/等宽网格） | ★★★★★ | ★★★★☆（256 色限制） | ★☆☆☆☆（**物理不可读**） | ★★★★☆（字符模式）/ ★★★★★（双后端图形模式） | ★★★★★（完整浏览器排版） |
| **插图 / 表格 / 公式 / 固定版式** | ★★★★★ | ★☆☆☆☆（仅文本与占位） | ★★★★★ | ★★★★☆ | ★★☆☆☆（插图勉强可辨轮廓） | ★★★☆☆（字符模式插图分级预览；公式/固定版式受限） | ★★★★★ |
| **Vim 光标/选区/注释覆层体验** | ★★★★☆（经 ADR-0024 优化至 ~4–5 ms，复杂度高） | **★★★★★（亚毫秒、零闪烁、极简）** | ★★★★☆（复用器下易失步） | ★★☆☆☆（整页重编码卡顿闪烁） | ★★☆☆☆ | **★★★★★（字符模式亚毫秒原生样式）** | ★★★★☆（浏览器原生选字，但需重建 Vim 快捷键） |
| **与本仓库锚点/同步架构契合度** | 基准实现 | **极高**（复用 `PreparedDocument` / `ContentAnchor`） | 极高（局部改探测与透传） | 高（已有路径） | 无意义 | **极高**（可与现有图形引擎共用锚点并存） | 中（需双向同步协议与鉴权） |
| **整体工程改造成本** | — | 中等 | 低（但**无法解决核心诉求**） | 低（但**无法解决核心诉求**） | 低（**方案不可行**） | 中等～中高（视双后端与插图分层深度） | 高（引入 HTTP/安全/双端状态机） |

---

## 5. 后续进入 `/grill-with-docs` 需拍板的 5 个关键决策分叉点

本调研仅厘清事实与权衡，不替产品做最终决策。若后续进入方案设计与规格访谈，建议优先围绕以下 5 个分叉点拍板：

1. **核心产品取舍：通用可读优先 vs 像素级排版优先？**
   - 若核心诉求是“在**任意终端 + `tmux` / `GNU Screen` / SSH** 中都能直接看书”，技术上唯一成立的终端内路线是**字符正文引擎（方案 A / C）**；若只追求“扩大高保真图形模式在 `tmux` + Ghostty/Kitty/iTerm2 下的可用性”，则只需修补 `startup.py` 的 `tmux` 透传探测与配置引导（B1 局部增强），但必须明确接受 Alacritty、`Terminal.app`、Windows Terminal、VS Code、GNU Screen 与默认配置 `tmux` 仍不可用。
2. **演进架构形态：双后端并存 vs 单引擎演进？**
   - **选项 2a（双后端并存）**：保留现有 WeasyPrint 图形引擎供 Ghostty / Kitty 等高保真终端使用，新增字符/混合阅读引擎（方案 C）作为非图形终端与复用器的默认后端（通过 `config.toml` 如 `rendering.mode = "auto" | "graphics" | "text"` 可控），两者共享 `ContentAnchor` 与云端同步。
   - **选项 2b（统一为单一字符/混合主引擎）**：放弃维护两套阅读 UI 与重排/覆层代码，牺牲原书多字号与固定版式还原，换取极低维护成本与全平台轻量安装。
3. **字符模式下的正文插图策略做到哪一层？**
   - **最小可用层（Tier 3）**：仅展示 `[插图: alt]` 文本占位 + 按键调用本机图片查看器（零图形依赖、零复用器问题）；
   - **内置伪图形层（Tier 2）**：在页内用 Half-block（直接复用已安装的 `textual-image` `HalfcellImage`，无需新依赖）渲染插图预览 + 支持外部打开原图；
   - **全能力分层（Tier 1+2+3）**：在支持的终端中于字符页内混排 KGP/Sixel 插图，不支持时回退 Half-block/占位（工程复杂度最高，涉及文本滚动与图形裁剪同步）。
4. **字符模式与图形模式的功能/交互对齐边界**
   - 字符模式下是否需要保留**双页对开**（双栏字符并排）、**光标定位态** / **可视选区**（或允许终端原生鼠标拖选）、**注释选取模式**（文本内联角标）？
   - 对于无法在字符网格连续生效的排版项（`font_scale`、`letter_spacing_scale`、`font_family`），快捷键是提示不支持还是映射到字符模式语义（如行宽/段距），以及 SQLite **单书排版覆写**如何隔离避免污染图形模式参数？
5. **是否借机解除 macOS 与原生图形依赖的强绑定？**
   - 若落地不依赖 WeasyPrint/PDFium 的字符阅读模式，是否同时放开 `startup.py:119` 的 macOS 硬拦截、将 `weasyprint`/`pypdfium2` 调整为可选依赖或延迟检查，使 `weread-cli` 得以在 Linux / SSH 远程服务器 / WSL 环境中直接运行（需一并评估 `keyring` 凭据存储与 `pbcopy`/OSC 52 的跨平台行为）？

---

## 6. 一手信源索引

### 6.1 本仓库源码与文档
- 启动探针与环境检查：[`src/weread_cli/terminal/startup.py`](../../src/weread_cli/terminal/startup.py)（L31–97, L111–186, L205–228）
- 终端协议适配与单流补丁：[`src/weread_cli/terminal/terminal.py`](../../src/weread_cli/terminal/terminal.py)（L44–100, L147–176）
- 剪贴板适配：[`src/weread_cli/terminal/clipboard.py`](../../src/weread_cli/terminal/clipboard.py)（L47–89, L112–131）
- CLI 入口门禁：[`src/weread_cli/cli.py`](../../src/weread_cli/cli.py)（L16–51, L146–170）
- 配置模型：[`src/weread_cli/core/config.py`](../../src/weread_cli/core/config.py)（L12–45, L72–98, L410–429）
- 阅读加载宿主与回退拒绝：[`src/weread_cli/ui/reader.py`](../../src/weread_cli/ui/reader.py)（L528–571）
- 图形阅读页与视口/覆层：[`src/weread_cli/ui/graphics_screen.py`](../../src/weread_cli/ui/graphics_screen.py)（L332–460, L562–650, L925–927）、[`src/weread_cli/ui/continuous_pages.py`](../../src/weread_cli/ui/continuous_pages.py)（L159–196, L235–305）、[`src/weread_cli/ui/selection_overlay.py`](../../src/weread_cli/ui/selection_overlay.py)、[`src/weread_cli/ui/annotation_overlay.py`](../../src/weread_cli/ui/annotation_overlay.py)、[`src/weread_cli/ui/overlay_lifecycle.py`](../../src/weread_cli/ui/overlay_lifecycle.py)
- 登录半高字符二维码降级先例：[`src/weread_cli/ui/login.py`](../../src/weread_cli/ui/login.py)（L31–45, L148–171）
- 规范化正文、阅读锚点与选区模型：[`src/weread_cli/reading/source_positions.py`](../../src/weread_cli/reading/source_positions.py)、[`src/weread_cli/reading/document.py`](../../src/weread_cli/reading/document.py)、[`src/weread_cli/core/positions.py`](../../src/weread_cli/core/positions.py)、[`src/weread_cli/reading/text_selection.py`](../../src/weread_cli/reading/text_selection.py)
- 渲染管线与原生自检：[`src/weread_cli/rendering/graphics_render.py`](../../src/weread_cli/rendering/graphics_render.py)（L127–150）、[`src/weread_cli/rendering/page_layout.py`](../../src/weread_cli/rendering/page_layout.py)、[`src/weread_cli/rendering/terminal_image.py`](../../src/weread_cli/rendering/terminal_image.py)、[`src/weread_cli/rendering/native_check.py`](../../src/weread_cli/rendering/native_check.py)
- 领域术语与既有 ADR / 调研：[`GLOSSARY.md`](../../GLOSSARY.md)、[`docs/adr/0002-source-anchors.md`](../adr/0002-source-anchors.md)、[`docs/adr/0003-renderer-adapters.md`](../adr/0003-renderer-adapters.md)、[`docs/adr/0019-render-worker-seam-and-native-test-boundary.md`](../adr/0019-render-worker-seam-and-native-test-boundary.md)、[`docs/adr/0022-adaptive-line-width-and-dual-page-spread.md`](../adr/0022-adaptive-line-width-and-dual-page-spread.md)、[`docs/adr/0023-reader-vim-cursor-selection-copy.md`](../adr/0023-reader-vim-cursor-selection-copy.md)、[`docs/adr/0024-tgp-single-stream-and-fast-overlay-rendering.md`](../adr/0024-tgp-single-stream-and-fast-overlay-rendering.md)、[`docs/research/terminal-graphics-overlay-rendering.md`](terminal-graphics-overlay-rendering.md)

### 6.2 锁定第三方依赖一手源码（本机 `.venv` 实查）
- `textual-image==0.13.2`：`textual_image/_terminal.py`、`textual_image/_tmux.py`、`textual_image/renderable/__init__.py`、`textual_image/renderable/tgp.py`、`textual_image/renderable/sixel.py`、`textual_image/renderable/halfcell.py`、`textual_image/renderable/unicode.py`、`textual_image/_sixel.py`
- `rich==15.0.0`：`rich.console.Console._detect_color_system`、`rich.style.Style._style_map`
- `textual==6.12.0`

### 6.3 外部官方规范、仓库与文档
- Kitty Graphics Protocol（含 Unicode Placeholders）：<https://sw.kovidgoyal.net/kitty/graphics-protocol/#unicode-placeholders>
- Kitty Styled Underlines 扩展规范：<https://sw.kovidgoyal.net/kitty/underlines/>
- `tmux` 官方仓库与变更日志：<https://github.com/tmux/tmux>、<https://github.com/tmux/tmux/blob/master/CHANGES>
- `Zellij` 官方文档与仓库：<https://zellij.dev/documentation/>、<https://github.com/zellij-org/zellij>
- GNU Screen 官方手册：<https://www.gnu.org/software/screen/manual/>
- Ghostty 文档与 Sixel 官方立场：<https://ghostty.org/docs>、<https://github.com/ghostty-org/ghostty/discussions/2496>、<https://github.com/ghostty-org/ghostty/issues/5832>
- WezTerm 官方文档与仓库：<https://wezterm.org/>、<https://github.com/wezterm/wezterm>
- iTerm2 图像协议、专有转义序列与 tmux 集成文档：<https://iterm2.com/documentation-images.html>、<https://iterm2.com/documentation-escape-codes.html>、<https://iterm2.com/documentation-tmux.html>
- Alacritty 官方仓库（图形协议议题）：<https://github.com/alacritty/alacritty/issues/910>
- Foot 官方仓库：<https://codeberg.org/dnkl/foot>
- Konsole 官方仓库：<https://invent.kde.org/utilities/konsole>
- Windows Terminal 官方仓库（Sixel 与 KGP Issue #8389）：<https://github.com/microsoft/terminal>、<https://github.com/microsoft/terminal/issues/8389>
- VS Code 集成终端文档与 `xterm.js`：<https://code.visualstudio.com/docs/terminal/appearance>、<https://github.com/xtermjs/xterm.js>
- DEC VT340 Sixel 规范与 xterm 控制序列（`XTSMGRAPHICS`）：<https://vt100.net/docs/vt3xx-gp/chapter14.html>、<https://invisible-island.net/xterm/ctlseqs/ctlseqs.html>
- Chafa 官方文档与 Unicode 16.0 议题：<https://hpjansson.org/chafa/>、<https://github.com/hpjansson/chafa/issues/201>
- Unicode 标准码表（Symbols for Legacy Computing & Supplement）：<https://www.unicode.org/charts/PDF/U1FB00.pdf>、<https://www.unicode.org/charts/PDF/Unicode-16.0/U160-1CC00.pdf>
- Rich / Textual / `textual-serve` 官方文档与仓库：<https://rich.readthedocs.io/en/stable/console.html>、<https://textual.textualize.io/FAQ/>、<https://github.com/Textualize/textual-serve>
