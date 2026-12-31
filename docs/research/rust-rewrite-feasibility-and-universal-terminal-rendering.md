# Rust 重写 `weread-cli` 可行性与任意终端 / `tmux` 通用阅读渲染调研

> 调研目标：严格基于一手信源回答两个核心问题——（1）**Rust 是否有能力实现 `weread-cli` 目前现有的全部功能**；（2）**能否在任意终端软件以及 `tmux` 等终端复用器中加载和显示阅读页面**，并客观对比「在现有 Python 仓库增补字符渲染后端」与「使用 Rust 重写」的真实工程收益与代价。
>
> 证据约束：本仓库现状严格核对自本仓库源码、`pyproject.toml`、`GLOSSARY.md`、ADR 及前序调研 [`docs/research/universal-terminal-and-tmux-reader-alternatives.md`](universal-terminal-and-tmux-reader-alternatives.md)；Rust 生态与外部协议能力严格追溯至官方仓库源码/README/Issue、docs.rs 官方文档、协议规范及 Unicode 标准。凡未在一手资料中证实的细节均明确标注。

---

## 1. 核心结论摘要（TL;DR）

1. **前置边界（编程语言 ≠ 终端物理能力）**：
   - 将实现语言从 Python 换成 Rust，**完全不会改变终端软件与复用器的图形协议物理边界**。无论应用由 Python 还是 Rust 编写，向 TTY 吐出的都是相同的 ANSI / APC / DCS 控制序列；在不支持图形协议的终端（macOS `Terminal.app`、Alacritty）、未配置透传的 `tmux` 或 `GNU Screen` 中，Rust 同样无法凭空渲染像素级整页位图。
   - 因此，要在**任意终端软件 + `tmux` / `Zellij` / `GNU Screen` / SSH** 中稳定显示阅读页面，**前提是切换渲染范式（光栅位图 → 字符网格排版）**，而非切换编程语言。

2. **Rust 是否有能力实现 `weread-cli` 现有全部功能？（必须按渲染目标拆分回答）**：
   - **目标 A｜通用字符网格排版版（含可选分级插图预览）——✅ 完全可行，且体验与分发优势明显**：
     - 微信读书全部通信协议、分片校验与反混淆算法（纯 MD5 / SHA-256 / 异或哈希 / Base64，**不涉及复杂专有加密**）、共享 Cookie 续期协调、SQLite 持久化、防陈旧写回同步队列、**阅读锚点**（`ContentAnchor` / `SourceRun`）、扫码二维码、Vim **光标定位态** / **可视选区** / **阅读行号覆层** / **注释选取模式**，在 Rust 生态均有成熟一手 crate 支撑。
     - 字符模式彻底解除了 macOS / Pango / Cairo / WeasyPrint / PDFium 依赖，可做到**跨平台单二进制分发、毫秒级启动、任意终端与 `tmux` 零配置 100% 可用**。代价是本质性放弃同屏多字号/原书 CSS 像素布局、连续**阅读字号倍率**/**阅读字间距倍率**，以及公式/复杂表格/固定版式的像素还原。
   - **目标 B｜1:1 复刻现行像素级 HTML/CSS 分页光栅排版（WeasyPrint 70.0 + PDFium + 逐字素像素坐标）——❌ 纯 Rust 生态目前不可行**：
     - **最大硬缺口在于纯 Rust 生态目前不存在生产级 HTML + CSS Paged Media（`@page`）分页光栅化引擎**：
       - `blitz`（Dioxus Labs）处于 beta / early-adopter 阶段，面向交互式 Web/应用 UI，不支持 CSS Paged Media 分页模型，也缺乏与 Pango `pango_layout_index_to_pos` 等价的分页字素像素坐标契约；
       - `typst` 虽是纯 Rust 高质量中文分页引擎，但**没有 HTML/CSS 导入布局能力**（其实验性 HTML 特性是方向相反的 HTML 导出），将任意出版商 EPUB XHTML+CSS 无损转译为 Typst 标记语言工程上不可行，且核心库处于 pre-1.0 无 API 稳定性保证；
       - `taffy` + `parley`/`cosmic-text` + `tiny-skia`/`resvg` 均为底层积木，拼出完整 CSS 级联/盒模型/表格/浮动/`@page` 分页引擎等同于重写半个浏览器；
       - 若借助 `chromiumoxide`（外部 Chrome/Chromium）、`wry`（系统 GUI WebView）或 `pdfium-render`（动态链接 `libpdfium`），不仅依然解决不了“任意终端 + `tmux`”显示问题，还会直接抵消 Rust 单二进制零外部依赖的核心优势。

3. **为了解决“任意终端 + `tmux` 阅读”，Python 增补后端 vs Rust 重写**：
   - 若核心诉求只是**尽快在任意终端与 `tmux` 中看书**，在现有 Python 仓库内基于已沉淀的 `PreparedDocument` / `ContentAnchor` / `ReadingSessionCoordinator` 增补字符渲染屏幕（前序调研方案 C），**改造成本远低于重写全部 ~2.03 万行高边界正确性代码与 1023 条测试**，且可与现有 WeasyPrint 图形模式双后端并存。
   - 若战略目标是**彻底转向跨平台单二进制（macOS / Linux / Windows / SSH 服务器零环境配置一键安装）、愿意放弃或重构像素级图形阅读模式**，Rust 重写才具备清晰的长期架构收益；否则单纯为了支持 `tmux` 而全量重写属于高风险、低短期 ROI 的路线。

---

## 2. 核心前置澄清：编程语言 vs 终端/复用器物理边界

在评估 Rust 之前，必须先厘清一个常见误区——把**「换语言（Python → Rust）」**与**「换渲染范式（整页光栅位图 → 字符网格排版）」**混为一谈。

前序调研 [`docs/research/universal-terminal-and-tmux-reader-alternatives.md`](universal-terminal-and-tmux-reader-alternatives.md) 第 3–4 节已基于 10 款主流终端软件与 3 款终端复用器的一手协议规范论证完毕，此处仅提炼决定 Rust 架构边界的三项物理铁律（不再重复铺陈终端矩阵）：

1. **像素图形协议分裂是终端宿主层事实，与客户端语言无关**：
   - Kitty 与 Ghostty 官方明确不支持且不计划支持 Sixel；Foot、Windows Terminal（v1.22+）、VS Code 集成终端支持 Sixel 而不支持 Kitty Graphics Protocol（KGP）；Alacritty 与 macOS `Terminal.app` 对 KGP、Sixel、iTerm2 `OSC 1337` 均不支持。
   - 即使在 KGP 阵营内部，TUI 复用器安全渲染依赖的 **Unicode Placeholders（`a=p,U=1` / `U+10EEEE`）** 也仅在 Kitty、Ghostty、新版 iTerm2 完整可用，Konsole 不支持、WezTerm 稳定版仍存在兼容性缺口，且该机制强依赖全链路 24-bit TrueColor 无损透传以传递 `image_id`。
2. **复用器拦截机制不因客户端换成 Rust 而消失**：
   - `tmux` 默认 `allow-passthrough off`，盲透传时缺乏显存生命周期感知，原生图像支持（`--enable-sixel` / `--enable-images`）依赖较新版本与编译开关；`GNU Screen` 上游完全不支持原生图形协议；`Zellij` 虽于 0.31.0 支持 Sixel、0.45.0 支持 KGP，但仍要求外层宿主终端支持对应协议。
   - 此外，前序调研第 3.2 节（B4）的定量测算表明：将整页光栅化中文书页压缩为 Unicode 块马赛克（Half-block / Quadrant / Sextant / Octant / Braille）时，每汉字仅分得 `1.9–3.9` 个等效水平像素，远低于中文字形 `12×12`～`16×16` px 的可读下限——**无论用 Python 还是 Rust 编码马赛克，整页中文位图均物理不可读**。
3. **结论**：
   - **能覆盖“任意终端软件 + `tmux` / `Zellij` / `GNU Screen` / SSH”的终端内渲染范式，只有标准 ANSI/UTF-8 字符网格排版**（可选叠加按能力分层的正文插图降级，或在支持图形协议的原生终端保留图形双后端）。
   - Rust 的真实价值在于**运行时性能、静态单二进制跨平台分发、编译期类型/并发安全以及去重型原生渲染栈**，而不是突破终端协议的物理边界。

---

## 3. 本仓库现有功能与外部依赖全量盘点（基于源码核实）

截至当前版本（`pyproject.toml:7`，`0.2.0`），本仓库 `src/weread_cli/` 共包含 9 个职责清晰的子包与 CLI 入口，源码总计 **20,278 行**（`find src/weread_cli -name "*.py"` 实测），核心设计沉淀在 `docs/adr/0001`–`0024` 与 `GLOSSARY.md` 中。以下逐模块盘点真实能力、关键算法与精确源码位置：

### 3.1 模块功能全量清单

| 模块 | 代表文件与精确行号 | 现有核心功能与具体算法/边界（一手核实） |
| --- | --- | --- |
| **CLI 与环境门禁** | `cli.py:16-316`<br>`terminal/startup.py:46-228` | 子命令：`weread`（启动阅读器，支持 `--debug`/`--log-level`/`-V`）、`weread doctor`（环境诊断）、`weread logout`（清凭据留数据）、`weread upgrade`（`--check`/`--version`/`-y` 原地自升级）。启动期硬锁 `sys.platform == "darwin"`，发 5 组裸转义序列探测 KGP/Sixel、`CSI 16t` 像素单元格尺寸、`OSC 10/11` 前背景色，并拉起原生排版自检；显式拒绝无图形协议时的文字回退（`ui/reader.py:528-532`）。 |
| **微信读书读协议与内容解码** | `weread/constants.py:3-8`<br>`weread/chapter_protocol.py:13-86`<br>`weread/web_reader.py:82-259`<br>`weread/provider.py:522-790` | **双通道通信**：① 官方只读网关 `https://i.weread.qq.com/api/agent/gateway`（Bearer **API Key**，拉取 `/shelf/sync` 书架、`/book/chapterinfo` 目录、`/book/getprogress` 云端进度）；② 网页端 `https://weread.qq.com`（Cookie + `X-Vid`/`X-Skey`，拉取章节页内嵌 `window.__INITIAL_STATE__` 获取 `psvts`/`pclts`、并发请求 EPUB 分片 `e_0`/`e_1`/`e_3` 与样式 `e_2` 或 TXT 分片 `t_0`/`t_1`）。<br>**全部协议算法已实查**：`encode_id()`（MD5 + 9 位十进制分块 hex / UTF-8 hex + 3 位 MD5 校验尾）、`signature()`（排序 URL 编码 + 双路 `0x15051505` 异或位移哈希）、`verify_fragment()`（32 位 MD5 载荷前缀校验）、`decode_content()`（按尾部字节转 4 进制数字生成逆序成对字节交换表 + URL-safe Base64 + UTF-8 严格解码）。**不涉及 AES/RSA 等专有加密，也不含 SVG 加密字体反混淆**。 |
| **正文插图资源包与安全校验** | `weread/resources.py:23-329` | 调用 `/web/book/chapterInfos` 获取章节 `tar` 资源包地址，内存安全解包 `zip`/`tar`（拒绝路径遍历、同名冲突与 >64 MB 载荷），按并发上限 4 下载直链图片；严格执行 HTTPS + 允许域/同源白名单（外链重定向绝不带 Cookie，最多 6 跳）与 Pillow 实际像素解码校验（上限 1600 万像素防解压炸弹）。 |
| **微信读书写回协议（重要实查边界）** | `weread/write_protocol.py:11-102`<br>`weread/write_context.py:14-80`<br>`weread/write_client.py:66-280` | **进度与时长写回**：通过 `web_app_id()`（UTF-16-LE `×131` 哈希）、`enter_payload()` 与 `reading_payload()`（含 `sha256(ts + rn + token)`）向 `/web/book/read` 提交 UTF-16 章内偏移与**有效阅读时长**；支持 `/web/getConfig` 补取计时 token。<br>**划线/书签/想法边界核实**：`write_client.py:253-276` 与 `write_protocol.py:25-31` 已在协议层实现 `add_highlight`（`/web/book/addBookmark`）、`remove_highlight`（`/web/book/removeBookmark`）、`add_thought`（`/web/review/add`）、`delete_thought`（`/web/review/delete`）与 `annotation_range()`，但经全量检索 `src/weread_cli/ui/`，**当前交互界面尚未暴露划线/书签/想法的创建、展示或删除功能**，阅读页实际写入云端的能力仅为阅读位置与阅读时长。 |
| **账号、扫码与会话续期** | `account/auth.py:32-106`<br>`account/web_session.py:58-208`<br>`account/credentials.py:16-99`<br>`account/browser_identity.py:9-66`<br>`account/account.py:30-134` | 匿名扫码握手（`/r/weread-skills` → `/api/auth/getLoginUid` → 60s 长轮询 `/api/auth/getLoginInfo`，支持手机四位 OTP 验证码与 300s 过期）；**网页会话**与 **API Key** 独立判活；`WebSessionState` 共享 Cookie 状态机（RFC 6265 `Max-Age`/`Expires` 过期墓碑、拦截跨账号 `wr_vid` 响应、同步 `X-Skey`）；`WereadProvider` 锁内单次**网页会话续期**（`/web/login/renewal`）与写前/续期后 `/api/skills/apikeyGet` 同账号双重核对；通过 `/usr/bin/osascript`（JXA）与 Chrome `Info.plist` 读取**浏览器身份**；仅启用 macOS Keychain 持久化凭据（不可用时仅存内存）。 |
| **规范化正文、阅读锚点与领域会话** | `reading/source_positions.py:95-383`<br>`core/positions.py:16-46`<br>`reading/cloud_positions.py`<br>`reading/session_coordinator.py`<br>`reading/reading_resume.py`<br>`reading/reading_clock.py`<br>`reading/annotation_navigator.py`<br>`reading/text_selection.py:1-765` | `SourceParser`（基于标准库 `HTMLParser`）生成与动态图片 URL 无关的规范化**正文版本**（SHA-256）及 `SourceRun` 映射（含 `paragraph_id`、`hard_breaks_before`、`whitespace_before`、`preserve_newlines`），支撑与分页无关的**阅读锚点** `ContentAnchor(run_id, text_offset, revision)` 和云端 UTF-16 坐标双向换算；无 UI 依赖的 `ReadingSessionCoordinator`、书架 `R` 续读策略、**有效阅读时长**聚焦/空闲计时器、**注释跳转栈**（LIFO）、**光标定位态**与**可视选区**纯领域状态机（完整 Vim 移动 `h/j/k/l`/`0`/`$`/`w`/`b`/`e`/`{`/`}`/`H`/`M`/`L`/`gg`/`G`/`Tab`、文本对象 `yy`/`yiw`/`yaw`/`yip`/`yap`/`y+motion` 与前后计数倍增、中英文词界与原文纯文本还原）。 |
| **图形排版、样式规范化与缓存** | `rendering/book_style.py:1-330`<br>`rendering/color_contrast.py:1-298`<br>`rendering/letter_spacing.py:1-237`<br>`rendering/page_layout.py:126-183`<br>`rendering/native_render.py:1-381`<br>`rendering/glyph_positions.py:1-48`<br>`rendering/render_worker.py:1-130`<br>`rendering/session_render_cache.py`<br>`rendering/terminal_image.py:8-35`<br>`rendering/native_check.py:24-88` | **原书排版样式规范化**（`tinycss2` 解析外部与内联 CSS，归类楷体/仿宋/等宽、钳制相对字号 `0.75–1.8em`、剥离行距字距、剥离无彩色回落终端前景色）；纯数学 **WCAG 2.1 AA（≥4.5）+ OKLCH 保色相自适应标注配色**；CJK/标点/Latin 三分类双基准**阅读字间距倍率**；自适应**目标行宽**（默认 36 汉字）与宽屏**双页对开**槽位几何；长驻子进程 JSON 协议隔离 **WeasyPrint 70.0** 分页、**Pango CFFI `pango_layout_index_to_pos`** 提取逐字素像素矩形、**PDFium**（`pypdfium2`）切片栅格化透明 PNG；离书即焚的**会话渲染缓存**；Sixel 边缘 Alpha 预混合。 |
| **离线存储与防陈旧写回同步** | `storage/progress.py:39-581`<br>`storage/reading_time.py:1-56`<br>`storage/read_cache.py:1-37`<br>`storage/image_cache.py`<br>`sync/position_sync.py:1-1176`<br>`sync/exit_queue.py:1-144`<br>`sync/policy.py` | SQLite `progress.sqlite3`（5 张表：`reading_progress`、`position_sync`、`reading_time`、`last_opened_book`、`book_layout_preferences`）；账号隔离原子替换 JSON **原始阅读缓存**（书架/目录/章节原文/原书样式）与图片缓存；`PositionSync` 实现**写入意图**先落盘、超时/未知回执只读回核实不重放旧报文、**同步回执**指纹识别、陈旧尝试自动让位与错误脱敏分类；`BookExitSyncQueue` 实现按 `(account_id, book_id)` 同书串行离书后台回传与重开/退出有界等待。 |
| **配置、日志、自升级与终端集成** | `core/config.py:1-466`<br>`core/paths.py:1-39`<br>`core/diagnostics.py:1-182`<br>`core/upgrade.py:1-335`<br>`terminal/terminal.py:44-176`<br>`terminal/clipboard.py:47-131` | XDG 路径规范（注意在 macOS 上仍显式优先 `XDG_*` 或回退 `~/.config`/`~/.local/share`/`~/.local/state`/`~/.cache`）；只读 TOML **本地整体配置**（逐字段强校验与中文告警回退）；脱敏轮转诊断日志；GitHub Releases `macos-arm64` 离线包 SHA-256 校验原地自升级；TGP 单流猴子补丁与运行期 `TIOCGWINSZ` 像素轮询；剪贴板（`pbcopy` 优先，失败回退裸 `OSC 52`）。 |
| **TUI 全套交互界面** | `ui/keybindings.py:1-260`<br>`ui/app.py`、`ui/login.py`<br>`ui/library.py`、`ui/catalogue.py`<br>`ui/search.py`、`ui/help_screen.py`<br>`ui/graphics_screen.py`（1560 行）<br>`ui/continuous_pages.py`<br>`ui/*_overlay.py`、`ui/annotation_modal.py` | 基于 Textual 6.x：扫码登录页（含半高字符二维码降级）；书架页（置顶/阅读时间排序、相对/绝对/隐藏行号、防抖 `/` 搜索、`R` 一键续读、`r` 刷新、Vim 数字前缀列表导航）；层级目录页（搜索/定位当前章）；居中快捷键帮助弹窗（动态置顶当前模块、支持搜索）；命令面板（`Ctrl+p` 退出登录）；图形阅读页（单/双页对开翻页、字号/行距/字间距实时调节与 `R` 还原单书覆写、静默预缓存下一章、`c` **注释选取模式** + 弹窗/章内跳转、`v`/`Ctrl+v` **光标定位态**/**可视选区** + Pillow 位图合成光标/选区/行号/角标覆层）。 |

### 3.2 当前直接外部依赖与原生运行时绑定（`pyproject.toml:13-23`）

当前项目虽为 Python 包，但运行期强绑定一组沉重的非 Python 原生依赖：
- **Python 锁定依赖**：`textual>=6,<7`、`typer>=0.19,<1`、`httpx>=0.28,<1`、`keyring>=25,<26`、`qrcode>=8,<9`、`textual-image[textual]==0.13.2`、`pillow>=11,<13`、`weasyprint==70.0`（间接引入 `tinycss2`、`cffi` 等）、`pypdfium2>=5.15,<6`。
- **宿主机原生二进制与动态库**：Pango / Cairo / HarfBuzz / GLib / GDK-PixBuf（macOS 通过 Homebrew 动态库或离线 bundle 注入 `DYLD_FALLBACK_LIBRARY_PATH`）、PDFium（`libpdfium`）、macOS 系统字体（默认 `Songti SC`）、macOS Keychain、`/usr/bin/pbcopy`、`/usr/bin/osascript`。

---

## 4. Rust 对现有功能的逐模块实现能力调研（一手信源核查）

### 4.1 TUI 框架、输入系统与任意终端 / `tmux` 通用渲染

#### 4.1.1 `ratatui` + 终端后端（`crossterm` / `termion` / `termwiz`）
- **跨平台与复用器通用性（[ratatui.rs Backends](https://ratatui.rs/concepts/backends/)、[docs.rs/ratatui](https://docs.rs/ratatui/)）**：
  - `ratatui` 默认使用 **`crossterm`** 后端，完整支持 macOS、Linux、Windows（Windows Terminal / ConPTY），通过标准 ANSI/UTF-8 字符网格渲染，天然兼容任意终端软件（含 macOS `Terminal.app`、Alacritty、VS Code 终端）以及 `tmux`、`Zellij`、`GNU Screen` 和 SSH 会话，零额外终端配置。
  - `termion` 仅支持 Unix/Linux（不支持 Windows）；`termwiz`（源自 WezTerm）提供更强的终端序列解析能力，适合高阶转义控制场景；内置 `TestBackend` 可直接用于内存级快照单测（类似 Textual Pilot 测试能力）。
  - **渲染模型差异**：Textual 是类似 Web DOM + CSS 的保留模式（Retained-mode）框架（自带容器布局、滚动区、焦点链、输入框、弹窗、命令面板）；`ratatui` 是**立即模式（Immediate-mode）帧缓冲框架**，每帧 diff 仅写出变化单元格，性能极高（微秒至亚毫秒级），但防抖搜索输入框、弹窗焦点栈、命令面板、滚动视口等均需自行组织状态机或引入社区组件（如 `tui-textarea`）。
- **一手陷阱 1：色彩不会自动降级（与 Python `Rich` 的关键差异）**：
  - 查阅 [Ratatui 官方 Recipes — Choose Colors for Every Terminal](https://ratatui.rs/recipes/render/color-support/) 与 [ratatui/ratatui](https://github.com/ratatui/ratatui) 源码/文档：**`ratatui` + `crossterm` 默认不执行 `Color::Rgb` 到 256/16 色的运行时自动量化降级**。在不支持 24-bit TrueColor 的终端（如旧版 macOS `Terminal.app`、未开启 `Tc`/`RGB` 的 `tmux` 或传统 `GNU Screen`）中直接输出 `Color::Rgb`，会出现颜色失真、闪烁或文本不显示。
  - 工程落地时，必须主动引入终端能力探测 crate（官方推荐 [`termprofile`](https://crates.io/crates/termprofile) 或 `supports-color`），在启动期判定色彩层级，并将 `color_contrast.py` 算出的自适应 RGB 批注色与界面主题显式量化为 `Color::Indexed`（256 色）或标准 16 色，同时提供 `--color` 覆写开关。
- **一手陷阱 2：CJK 双宽字符折行与帧缓冲残影**：
  - 查阅 [`ratatui/ratatui` Issue #293（RFC: Text Wrapping）](https://github.com/ratatui/ratatui/issues/293)、[Issue #2679（双宽字素折行边界越界）](https://github.com/ratatui/ratatui/issues/2679) 及 [Issue #2585（CJK/宽字符缓冲 diff 残影）](https://github.com/ratatui/ratatui/issues/2585)：
    1. `ratatui` 内置 `Paragraph::wrap` 历史设计以英文空格分词为主，对中文长段落与双宽字符边界处理存在缺陷，**不可直接拿内置 `Paragraph` 承载高质量中文书籍排版**；
    2. 当 `unicode-width` 与 `tmux` 或宿主终端对 `East_Asian_Width = Ambiguous`（如破折号、引号、带圆圈序号 `①②`）或带 `U+FE0F` 变体选择符的 Emoji 宽度判断不一致时，会触发单元格漂移（stale cell drift），导致翻页或光标移动后残留半个汉字。
  - 工程对策：阅读视口必须自建按 grapheme cluster 显式写入单元格的自定义 `Widget`，明确处理宽字符占位格与行尾留白，并在切页/退出模式时对脏区做防御性清格。

#### 4.1.2 双后端与正文插图分级降级（`ratatui-image` 与 `viuer`）
若希望在字符阅读页内嵌**正文插图**或支持图形协议双后端，Rust 生态两个主力 crate 的一手现状如下：
- **`ratatui-image`（已迁入 `ratatui` 组织，原 [`benjajaja/ratatui-image`](https://github.com/benjajaja/ratatui-image)，[docs.rs/ratatui-image](https://docs.rs/ratatui-image/)）**：
  - **支持协议**：统一封装 Kitty Graphics Protocol（含虚拟放置 / Unicode Placeholders）、Sixel、iTerm2（`OSC 1337`）以及通用纯文本 **`Halfblocks`**（`▀`/`▄` + 24-bit 前背景色）回退；内置 `Picker` 自动探测终端协议与像素字号，并通过跳过已覆盖区域的单元绘制避免 Ratatui 每帧重绘冲掉图形层。
  - **一手实查限制（尤其在 `tmux` 下）**：
    1. 尽管 `ratatui-image` 已实现按每个 Kitty 数据分片动态包裹 `tmux` DCS 透传序列（`\x1bPtmux;...\x1b\\` 且内部 ESC 双写），但**依然强制要求用户手动配置 `set -g allow-passthrough on/all`**，否则 `tmux` 直接拦截；
    2. 在 `tmux` 弹窗（如 `display-popup`）或部分复用器会话中，像素宽高查询常返回 `0x0`，导致图形协议回退或缩放错乱；
    3. 在特定终端版本（如旧版 Ghostty 稳定版）与 `tmux` 组合下，Unicode Placeholders 曾出现单元格宽高比计算偏差导致图像水平压扁；
    4. 回退 `Halfblocks` 虽可在任意终端与 `tmux` 零配置显示插图预览，但在即时重绘 TUI 中 CPU 与字节流开销显著高于原生图形协议，且同样无法用于承载整页中文阅读。
- **`viuer`（[`atanunq/viuer`](https://github.com/atanunq/viuer)）**：
  - 按 `Sixel`（近期支持纯 Rust `icy_sixel`）→ `iTerm2` → `Kitty` → `Halfblocks` 顺序自动探测输出；同样受 `tmux` `allow-passthrough` 与 Sixel 编译开关约束。更重要的是 `viuer` 面向命令行直接打印图片，缺乏面向 `ratatui` 帧缓冲的避让与裁剪协调机制，不适合直接嵌入复杂交互式 TUI 视口。

### 4.2 字符网格阅读排版引擎（实现任意终端 + `tmux` 通用阅读页）

如果目标是在任意终端与 `tmux` 中稳定展示阅读页面，Rust 在字符网格排版链路上拥有非常扎实、高性能的一手组件：

| 子环节 | 推荐一手 Crate（官方仓库 / docs.rs） | 能力与工程细节核实 |
| --- | --- | --- |
| **HTML5 / XHTML 解析与 DOM 查询** | [`html5ever`](https://github.com/servo/html5ever)（Servo）<br>[`scraper`](https://github.com/rust-scraper/scraper)（[docs.rs/scraper](https://docs.rs/scraper/)） | `html5ever` 是浏览器级 WHATWG HTML5 解析器；`scraper` 在其上叠加 `selectors` 提供 CSS 选择器查询。相比 Python 标准库 `HTMLParser`（`source_positions.py:115`），对畸形 EPUB XHTML 容错更强、速度数量级更快。注意若要精确复刻**正文版本**与**源偏移**（`SourceRun` 的原始字符坐标），需要对接底层 tokenizer 或在输入流记录源码字节偏移（`html5ever` 高层树构建不直接暴露原始字节跨度，需特别设计）。 |
| **原书 CSS 解析与规范化** | [`lightningcss`](https://github.com/parcel-bundler/lightningcss)（[docs.rs/lightningcss](https://docs.rs/lightningcss/)） | 基于 Servo `cssparser` 与 `selectors`，极速解析外部样式表与内联样式、完整支持 CSS 色彩解析与 AST 变换，可干净替代当前 `tinycss2` 实现 `book_style.py` 的样式清洗，并结合自写 ~150 行纯 Rust 数学函数复刻 `color_contrast.py`（WCAG 2.1 + OKLCH 感知自适应）。 |
| **字素簇与终端显示宽度** | [`unicode-segmentation`](https://docs.rs/unicode-segmentation/)（UAX #29）<br>[`unicode-width`](https://docs.rs/unicode-width/)（UAX #11） | `unicode-segmentation` 保证按扩展字素簇（Extended Grapheme Cluster）切片，避免把组合变音符或 Emoji ZWJ 截断；`unicode-width` 提供默认 `width()` 与 `width_cjk()`（处理 East Asian Ambiguous 字符 1 列 vs 2 列，见 docs.rs 文档），需结合终端实测策略统一处理破折号、中文引号与序号。 |
| **中文折行与标点避头尾（禁则处理）** | [`unicode-linebreak`](https://docs.rs/unicode-linebreak/)（UAX #14）<br>[`icu_segmenter`](https://docs.rs/icu_segmenter/)（ICU4X）<br>[`textwrap`](https://docs.rs/textwrap/) | `unicode-linebreak` 实现基础 UAX #14 断行机会；`icu_segmenter` 提供区域感知的 `LineSegmenter`，支持 CJK 严格/宽松行首行尾禁则（避头尾标点，如禁止 `，。！？》」` 落于行首、禁止 `《「（` 落于行尾）。`textwrap` 虽集成 `unicode-width` 适合简单文本，但中文书籍需要同时保留行内多样式 span、脚注角标以及每个显示字符到 `SourceRun(run_id, text_offset)` 的精确反向映射，**更适合基于 `icu_segmenter` + `unicode-width` 自建专用段落折行与分页器**。 |

#### 字符网格模式对本仓库现有阅读特性的双向影响
- **比现行位图模式更直接、更简洁的能力**：
  1. **锚点与 Vim 选区彻底去像素化**：在图形模式中，本仓库不得不通过 WeasyPrint → Pango CFFI `pango_layout_index_to_pos`（`glyph_positions.py:9-45`）反查每个字素的像素矩形，再由 Pillow 复制整页 PNG 合成反色光标/半透明选区/左侧行号/注释角标，并打单流补丁避免 TGP 撕裂（`ADR-0024`）。在字符网格模式下，排版器产出的每个可见单元天然就是 `(line_idx, col_idx) ↔ (run_id, text_offset, paragraph_id)`，**光标定位态**、**可视选区**、**阅读行号覆层**与**注释选取模式**均退化为 `ratatui::buffer::Cell` 的 SGR 前/背景色覆写，延迟降至微秒级且彻底零闪烁。
  2. **双页对开与目标行宽天然契合**：默认**目标行宽** `36` 汉字直接映射为 `72` 终端列；宽屏下只需将终端视口左右切分为两块 `72` 列区域 + 居中留白中缝，即可实现字符级**双页对开**（`Tab` 左右页切光标、跨栏选区与连续相对行号逻辑完全复用）。
- **必然产生本质性降级的能力（与语言无关）**：
  1. 终端等宽网格无法在同屏混排不同字号与字体族（标题大号、正文宋体、引用楷体/仿宋、小号上标脚注只能退化为加粗/斜体/缩进/变色/方括号 `[注]` 区分）；
  2. **阅读字号倍率**（`+`/`-`）与**阅读字间距倍率**（`Shift+←`/`→`）无法在终端内连续像素调节，行距只能按整行空行离散切换；
  3. 复杂多列 HTML 表格在窄屏易错乱，LaTeX/MathML 数学公式、内嵌 SVG 图表与扫描版/固定版式电子书无法保真；
  4. **正文插图**在非图形终端或默认 `tmux` 中只能降级为 Half-block 粗略预览或 `[插图: alt]` 文本占位 + 外部查看器打开。

### 4.3 像素级 HTML/CSS 分页光栅化（若要 1:1 复刻 WeasyPrint + PDFium 图形模式）

这是评估“Rust 能否实现全部现有功能”时**最容易被高估、必须用一手证据证伪**的领域。本仓库现行图形引擎的核心契约包含四项高门槛能力：（1）完整 HTML + 外部/内联 CSS 级联与规范化；（2）**CSS Paged Media（`@page`）多页精确分页**；（3）**高质量中文字体回退、Pango 级字形塑形与逐字素像素坐标回传**（`glyph_positions.py`）；（4）将目标页快速栅格化为透明底 PNG。

逐一核查 Rust 生态全部候选方案的一手资料，结论如下：

| 候选方案 | 核心技术栈 | 一手状态与能力边界 | 能否 1:1 替代 WeasyPrint 70.0 + PDFium？ |
| --- | --- | --- | --- |
| **`blitz`**<br>([DioxusLabs/blitz](https://github.com/DioxusLabs/blitz)) | `stylo`（CSS 级联）+ `taffy`（布局）+ `parley`（文本）+ `vello`/`anyrender`（渲染） | 官方定位为 **beta / early-adopter**，面向轻量 Web/应用 UI 渲染，提供无头截图示例（`examples/screenshot.rs`，支持 CPU 软渲染）。但一手资料明确显示：**CSS Paged Media（`@page`、分页断行）并非其核心目标与支持范围**；内联文本样式（如 Issue `#1171`）与复杂 CJK 排版仍在持续完善中；且无现成的分页文档模型与 `index_to_pos` 级逐字素坐标提取契约。 | **❌ 不能**（无 CSS 分页模型，成熟度与 CJK 出版排版缺口显著）。 |
| **`typst`**<br>([typst/typst](https://github.com/typst/typst)、[docs.rs/typst-render](https://docs.rs/typst-render/)) | 纯 Rust 排版编译器 + `typst-render`（PNG/SVG 输出） | 拥有极佳的纯 Rust 分页引擎与原生中文排版能力（仅少数 `clreq` 细节持续改进），可直接渲染每页为 PNG/SVG。但存在两大硬边界：① **Typst 不具备 HTML+CSS 导入与布局引擎**（其实验性 `typst-html` 是向 HTML **导出**），把出版商任意 EPUB XHTML+CSS（复合选择器、嵌套容器、表格、行内样式、SVG）无损转译成 Typst 源码几乎不可行，复杂版式保真度必然大幅流失；② 核心 crate 处于 pre-1.0，官方明确**不承诺 Rust 嵌入 API 稳定性**（需精确锁定版本并自行实现底层 `World` trait）；③ 逐字素精确像素坐标反查与 `SourceRun` 映射需深度耦合其内部布局帧（`Frame`）结构，升级即断（具体外部公开稳定 API **未在一手资料中证实**）。 | **❌ 不能 1:1 复刻任意原书 XHTML+CSS**（仅适合“放弃原书 CSS、按语义重写固定模板重排”，且嵌入维护成本高）。 |
| **纯 Rust 底层组件自研** | [`taffy`](https://github.com/DioxusLabs/taffy) + [`parley`](https://github.com/linebender/parley) / [`cosmic-text`](https://github.com/pop-os/cosmic-text) + [`tiny-skia`](https://github.com/linebender/tiny-skia) / [`resvg`](https://github.com/linebender/resvg) | 逐一核实官方 README：`taffy` 仅实现 Flexbox/Grid/Block 布局，不含内联富文本与分页；`parley`（HarfRust + Fontique + ICU4X，CJK/泰文复杂断行需启用 `complex-scripts` feature）与 `cosmic-text` 仅处理文本塑形与段落折行（`cosmic-text` 的 `FontSystem::new` 全量扫系统字体亦存在明显启动开销）；`tiny-skia` 仅为极简 CPU 2D 绘图原语；`resvg` 仅渲染 SVG 而非 HTML/CSS。 | **❌ 工程上不可行**（自行补齐 CSS 级联、盒模型、表格、浮动与 `@page` 分页等同于重写半个浏览器/WeasyPrint）。 |
| **FFI / 外部引擎桥接** | [`pdfium-render`](https://github.com/ajrcarey/pdfium-render)、[`chromiumoxide`](https://github.com/mattsse/chromiumoxide) / [`headless_chrome`](https://github.com/rust-headless-chrome/rust-headless-chrome)、[`wry`](https://github.com/tauri-apps/wry) | ① `pdfium-render` 仅动态链接外部 `libpdfium` 渲染已有 PDF，**不解决 HTML/CSS 分页**，且受运行时库版本与 ~2 GB/65536 px 分配上限约束；<br>② `chromiumoxide` / `headless_chrome` 通过 CDP 驱动外部 Chrome/Chromium 二进制，HTML/CSS/CJK 渲染最完整，但需数百 MB 外部浏览器运行时、重内存与重进程管理；<br>③ `wry` 绑定系统原生 WebView（macOS `WKWebView` / Linux `WebKitGTK` / Windows `WebView2`），依赖 GUI 窗口事件循环（`winit`/`tao`/GTK），**无法用于无头 SSH/终端内离屏光栅化**。 | **⚠️ 仅 CDP 驱动外部 Chromium 可达到同等排版保真**，但彻底丧失轻量单二进制优势，且仍受终端图形协议限制无法在任意终端/`tmux` 中显示。 |

**小节结论**：截至本次一手调研核实，**不存在“纯 Rust、零外部重型运行时、可 1:1 复刻 WeasyPrint 70.0 CSS Paged Media 中文分页与字素坐标提取”的生产级方案**。

### 4.4 其余核心非渲染模块（网络、协议、加密、存储、终端集成、分发）

除像素级 HTML/CSS 分页外，本仓库其余全部核心模块在 Rust 中均具备非常成熟的工业级生态，但有若干**一手兼容陷阱**需提前识别：

| 功能模块 | 对应 Rust Crate（一手来源） | 能力与兼容细节核实 |
| --- | --- | --- |
| **HTTP / TLS / Cookie 会话** | [`reqwest`](https://docs.rs/reqwest/)（`rustls` + `cookies`）+ `tokio` | `rustls` 纯 Rust TLS 零 OpenSSL 系统库依赖；通过实现 [`reqwest::cookie::CookieStore`](https://docs.rs/reqwest/latest/reqwest/cookie/trait.CookieStore.html) trait，可完整复刻 `web_session.py` 的 RFC 6265 过期墓碑、`wr_vid` 跨账号拦截、请求代次与 `X-Skey` 同步；隔离网关/网页/无状态外链下载三个 `reqwest::Client` 连接池设计直观清晰。 |
| **协议编解码、哈希与资源包** | [`md-5`](https://docs.rs/md-5/)、[`sha2`](https://docs.rs/sha2/)、[`base64`](https://docs.rs/base64/)、[`url`](https://docs.rs/url/)、[`serde_json`](https://docs.rs/serde_json/)、[`tar`](https://docs.rs/tar/)、[`flate2`](https://docs.rs/flate2/)、[`zip`](https://docs.rs/zip/)、[`image`](https://docs.rs/image/) | 100% 覆盖 `chapter_protocol.py`、`write_protocol.py`、`resources.py` 全部算法（`encode_id`/`signature`/`verify_fragment`/`decode_content`/`web_app_id`/`reading_payload`）、`tar`/`zip` 内存安全解包与图片像素尺寸防炸弹校验。 |
| **本地数据库与配置** | [`rusqlite`](https://docs.rs/rusqlite/)（`features = ["bundled"]`）<br>[`serde`](https://docs.rs/serde/) + [`toml`](https://docs.rs/toml/) | `rusqlite` 的 `bundled` 特性将 SQLite 静态编入二进制，无外部动态库依赖，可直接复用现行 `progress.sqlite3` 5 张表的表结构与事务语义（含短超时锁冲突处理）。<br>**⚠️ 路径兼容陷阱**：[`directories`](https://github.com/dirs-dev/directories-rs) crate 明确遵循各 OS 规范，在 macOS 上映射到 `~/Library/Application Support` 而**不读取 `XDG_CONFIG_HOME` / `~/.config`**（见官方 Issues `#47`、`#62`）。若要与本仓库 `core/paths.py:9-39` 现有用户数据目录保持无缝兼容，应自行读取 `XDG_*` 环境变量并回退 `~/.config`/`~/.local/share`/`~/.cache`。 |
| **凭据存储与浏览器身份** | [`keyring`](https://github.com/open-source-cooperative/keyring-rs)（原 `hwchen/keyring-rs`） | 原生对接 macOS Keychain、Windows Credential Manager 与 Linux Secret Service / 内核 `keyutils`。**⚠️ 无头 Linux/SSH 注意点**：桌面 D-Bus Secret Service（如 `gnome-keyring`）在无头 SSH 环境下常失败或阻塞，需启用 Linux `keyutils` 后端或回退至当前会话内存（与现有 `CredentialStore` 语义一致）。另：`browser_identity.py` 在非 macOS 平台可直接提供跨平台默认 Chrome UA。 |
| **登录二维码终端展示** | [`qrcode`](https://docs.rs/qrcode/)（`qrcode::render::unicode::Dense1x2`） | `Dense1x2` 原生将纵向 2 个模块压缩为 1 个半高 Unicode 块字符（`▀`/`▄`/`█`/` `），与现行 `ui/login.py:31-45` 降级逻辑完全等价，在任意终端与 `tmux` 中 100% 可扫码。 |
| **剪贴板（本机 + 远程）** | [`arboard`](https://github.com/1Password/arboard) + 自写 `OSC 52` | `arboard` 覆盖 macOS（NSPasteboard）、Windows 与 Linux（X11 / Wayland 原生协议，内存保留）；在无头 SSH 或 `arboard` 不可用时，回退输出 `OSC 52`，并可在检测到 `$TMUX` 时自动执行 `\x1bPtmux;\x1b\x1b]52;c;<b64>\x07\x1b\\` 透传（弥补当前 `terminal/clipboard.py:112-131` 仅发裸 `OSC 52` 的不足）。 |
| **CLI、诊断日志与自升级** | [`clap`](https://docs.rs/clap/)、[`tracing`](https://docs.rs/tracing/) + `tracing-appender` | `clap` 对应 `typer`；`tracing` 配合自定义脱敏 formatter 与轮转文件实现 `core/diagnostics.py`；若脱离 WeasyPrint/Pango/PDFium 静态打包，GitHub Releases 仅需分发各平台单二进制压缩包（`macos-arm64`/`macos-x86_64`/`linux-x86_64`/`linux-aarch64`/`windows-x86_64`），`weread upgrade` 复杂度骤降。 |

---

## 5. 综合可行性矩阵与「Python 增补后端 vs Rust 重写」客观对比

### 5.1 按功能模块划分的 Rust 可行性总表

> 说明：`✅` 成熟可行（零核心缺口）；`⚠️` 有条件可行（存在已知陷阱或体验降级）；`❌` 纯 Rust 生态当前不可行。

| 功能模块 | 现有 Python 实现 | Rust 通用字符排版版（任意终端 + `tmux`） | Rust 1:1 像素光栅版（复刻 WeasyPrint + PDFium） | 关键缺口 / 一手工程注意事项 |
| --- | --- | --- | --- | --- |
| **微信读书读写协议与内容解码** | `httpx` + 标准库（纯数学/哈希/Base64） | **✅ 完全可行** | **✅ 完全可行** | 算法简单明确，零专有加密；需自写 `reqwest::CookieStore` 复刻过期墓碑与跨账号防护。 |
| **扫码登录、续期协调与凭据存储** | `qrcode` + `keyring`（仅 macOS） | **✅ 完全可行**（跨平台增强） | **✅ 完全可行** | `qrcode::Dense1x2` 通用可读；无头 Linux SSH 需处理 `keyring-rs` D-Bus 阻塞并回退 `keyutils`/内存。 |
| **本地 SQLite、离线缓存与防陈旧同步队列** | `sqlite3` + `PositionSync` + `BookExitSyncQueue` | **✅ 完全可行** | **✅ 完全可行** | `rusqlite(bundled)` 可直接兼容现有 `progress.sqlite3`；macOS 路径须自行守住 XDG 约定，避免 `directories` 改走 `~/Library`。 |
| **阅读页渲染（任意终端 + `tmux` 通用显示）** | ❌ 当前硬锁 KGP/Sixel + macOS | **✅ 100% 通用可用** | **❌ 物理不可行**（受终端图形协议矩阵限制） | 字符版需显式做 `termprofile` 色彩降级（Ratatui 不自动降级 RGB）并自建 CJK `icu_segmenter` 折行器（避开 `Paragraph` 双宽缺陷）。 |
| **HTML/CSS 像素级分页、多字体与连续字号/字距** | WeasyPrint 70.0 + Pango + PDFium | **⚠️ 本质性降级**（退化为等宽字符样式） | **❌ 纯 Rust 生态无成熟引擎** | `blitz` 不支持 CSS Paged Media 且在 beta；`typst` 不支持 HTML+CSS 导入且 API 不稳定；引入外部 Chromium/PDFium 则失去单二进制优势。 |
| **自适应标注配色（WCAG 2.1 + OKLCH）** | `color_contrast.py`（纯数学） | **✅ 完全可行**（需映射至 256/16 色兜底） | **✅ 完全可行** | 纯数学公式易移植，256 色终端需量化后再次校核可读对比度。 |
| **正文插图显示** | WeasyPrint 内嵌 + KGP/Sixel | **⚠️ 分级降级**（`ratatui-image` Halfblocks / 外部查看器 / 支持端图形） | **⚠️ 受限**（仅支持 KGP/Sixel 终端或配通 `tmux`） | `ratatui-image` 在 `tmux` 下仍强依赖 `allow-passthrough` 且偶发 `0x0` 尺寸/缩放问题；通用最稳为 Halfblocks + 外部打开。 |
| **双页对开、Vim 光标/选区/行号覆层与注释选取** | Pillow 位图合成 + TGP 单流补丁 | **✅ 完全可行且更简单**（亚毫秒原生 Cell 样式） | **❌ 依赖缺失的逐字素像素坐标引擎** | 字符模式下彻底免除 `pango_layout_index_to_pos` 与位图覆层复杂度，直接与 `SourceRun` 一一对应。 |
| **打包分发与跨平台能力** | macOS 离线 bundle（含 Pango/Cairo/WeasyPrint/PDFium） | **✅ 极优**（全平台单二进制、毫秒级启动） | **❌ 退化**（仍需捆绑外部 Chromium 或原生渲染库） | 单二进制分发红利仅在**不捆绑重型像素排版引擎**时成立。 |

### 5.2 直接回答两个核心问题

#### 问题一：Rust 是否有能力实现 `weread-cli` 目前现有的全部功能？
- **若以“功能业务语义 + 任意终端/`tmux` 通用阅读体验”衡量（通用字符网格排版版）**：**✅ 有完全能力实现，且在启动速度、跨平台（Linux / Windows / SSH）、单二进制分发、Vim 光标/选区响应速度上全面优于现状。**唯一不可避免的功能缩水是物理层面的“等宽字符网格限制”（无多字号/多字体混排、无连续像素字号与字距调节、插图与复杂表格/公式降级），但这属于渲染范式取舍而非 Rust 能力短板。
- **若要求“纯 Rust 1:1 复刻现有像素级 HTML/CSS 分页光栅阅读页（WeasyPrint 70.0 + Pango 字素定位 + PDFium）”**：**❌ 目前不能。**纯 Rust 生态缺少生产级 CSS Paged Media 排版引擎；强行桥接外部 Chromium 或原生 WebView 会破坏轻量终端工具定位，且依然无法解决任意终端和 `tmux` 的显示问题。

#### 问题二：为了在任意终端与 `tmux` 中显示阅读页面，Rust 重写 vs Python 仓库增补字符后端的真实收益与代价

| 对比维度 | 路线 1：现有 Python 仓库增补字符/混合渲染后端（前序调研方案 C） | 路线 2：Rust 全量重写（Ratatui 字符/混合引擎） |
| --- | --- | --- |
| **解决“任意终端 + `tmux` 阅读”的速度** | **高（增量改造）**：复用全部 90%+ 非渲染代码、SQLite、同步状态机与 1023 条既有测试，集中攻关 XHTML 字符折行器、字符阅读 Screen 与启动检查解耦。 | **低（全量重构）**：须从零重写 20,278 行代码中的全部协议、Cookie 墓碑、续期锁、防陈旧写回、有效时长账本、Vim 选区与全部 TUI 交互页面，并重建等价测试护城河。 |
| **与现有高保真图形模式并存能力** | **✅ 天然双后端并存**：Ghostty / Kitty 用户继续享受 WeasyPrint 像素排版，Alacritty / `Terminal.app` / `tmux` / SSH 自动切入字符模式，共享同一套 `ContentAnchor` 精准续读。 | **❌ 难以并存**：纯 Rust 无法提供同等 WeasyPrint 像素图形后端，实质上等于**放弃高保真像素排版模式**（除非保留外挂渲染进程，维护双栈成本反而更高）。 |
| **跨平台与打包分发体验** | **中**：解除 macOS 锁与将 WeasyPrint/PDFium 设为可选依赖（如 `weread-cli[graphics]`）后，纯字符模式可在 Linux/Windows 通过 `uv`/`pipx` 快速安装，但仍依赖 Python ≥3.12 运行时；启用图形模式仍需系统 Pango/Cairo。 | **极高**：单个静态/近静态原生二进制（~5–15 MB 量级），`curl`/Homebrew/Scoop 一键落地，支持 macOS / Linux / Windows / 精简 SSH 服务器，零 Python 版本与动态库折腾。 |
| **运行时性能、内存与启动体验** | **良好**：字符模式摆脱 WeasyPrint/PDFium 后帧率已流畅，但 Python + Textual 冷启动仍需数百毫秒且常驻内存数十 MB。 | **极优**：个位数毫秒冷启动、极低内存占用、大章节 HTML 解析与折行微秒至毫秒级完成，弱性能 VPS/SSH 体验极佳。 |
| **隐性工程风险** | 中低：主要风险集中在中文字符宽度/折行边界对齐与双后端配置语义隔离。 | **高**：本仓库大量稳定性来自 `ADR-0002`–`0024` 踩坑沉淀（如 `PositionSync` 1,176 行并发边界、续期防串账号、Cookie 过期墓碑、`TextSelection` 765 行边界），全量重写极易在边缘状态重新引入已修复缺陷；且需自建 Ratatui 色彩降级层、输入框/弹窗组件与完整测试矩阵。 |

---

## 6. 进入 `/grill-with-docs` 前需拍板的 4 个关键决策分叉点

1. **产品核心体验锚点：是否愿意放弃高保真像素级 HTML/CSS 排版？**
   - 如果仍希望在 Ghostty / Kitty 等终端保留原书多字号、楷体/宋体/仿宋混排与像素级插图/表格（双后端并存），**Rust 目前不具备纯生态替代 WeasyPrint 的能力**，留在 Python 仓库增补字符后端是唯一低成本双赢路径；
   - 如果决定彻底转向“通用字符网格为主”的跨平台终端阅读器，Rust 重写才进入实质候选区间。
2. **驱动力确认：首要目标是“尽快在 `tmux`/任意终端读上书”，还是“打造零依赖单二进制跨平台产品”？**
   - 若核心痛点只是 `tmux`、Alacritty、`Terminal.app` 或 SSH 上打不开书页，Python 增补字符后端即可 100% 解决该痛点，无需承担全量重写风险；
   - 若核心痛点同时包含 Python 环境/WeasyPrint 原生库安装门槛高、冷启动慢以及希望分发全平台单二进制，则 Rust 具备长期架构价值。
3. **字符模式下的功能裁剪与对齐底线**
   - 若选择字符排版路线（无论 Python 还是 Rust），必须先定义：**正文插图**做哪一层（纯 `[插图]` + 外部打开 / `Halfblocks` 预览 / `ratatui-image` 全协议分层）、是否保留字符版**双页对开**与完整 Vim **可视选区**，以及原书 `font_scale` / `letter_spacing_scale` 在字符模式下如何降级或隔离。
4. **若未来选择 Rust，演进方式是“全新仓/并行原型”还是“核心平滑迁徙”？**
   - 鉴于 `progress.sqlite3` 5 张表结构与 XDG 路径规范（`~/.config/weread-cli`、`~/.local/share/weread-cli`）已稳定，若评估走 Rust 路线，需明确是否要求新实现 **100% 兼容既有本地数据库、配置文件与 Keychain 凭据格式**（直接影响是否避开 `directories` crate 的 macOS 路径默认值以及如何复用现有验收用例）。

---

## 7. 一手信源索引

### 7.1 本仓库一手源码与文档
- 依赖与项目元数据：[`pyproject.toml`](../../pyproject.toml)（L1–78）
- 领域术语与既有调研：[`GLOSSARY.md`](../../GLOSSARY.md)、[`docs/research/universal-terminal-and-tmux-reader-alternatives.md`](universal-terminal-and-tmux-reader-alternatives.md)
- CLI 入口与环境门禁：[`src/weread_cli/cli.py`](../../src/weread_cli/cli.py)（L16–316）、[`src/weread_cli/terminal/startup.py`](../../src/weread_cli/terminal/startup.py)（L46–228）、[`src/weread_cli/terminal/clipboard.py`](../../src/weread_cli/terminal/clipboard.py)（L47–131）
- 微信读书协议与数据层：[`src/weread_cli/weread/constants.py`](../../src/weread_cli/weread/constants.py)、[`src/weread_cli/weread/chapter_protocol.py`](../../src/weread_cli/weread/chapter_protocol.py)（L13–86）、[`src/weread_cli/weread/web_reader.py`](../../src/weread_cli/weread/web_reader.py)（L82–259）、[`src/weread_cli/weread/write_protocol.py`](../../src/weread_cli/weread/write_protocol.py)（L11–102）、[`src/weread_cli/weread/write_context.py`](../../src/weread_cli/weread/write_context.py)（L14–80）、[`src/weread_cli/weread/write_client.py`](../../src/weread_cli/weread/write_client.py)（L66–280）、[`src/weread_cli/weread/resources.py`](../../src/weread_cli/weread/resources.py)（L23–329）、[`src/weread_cli/weread/provider.py`](../../src/weread_cli/weread/provider.py)（L1–800）
- 账号与会话层：[`src/weread_cli/account/auth.py`](../../src/weread_cli/account/auth.py)、[`src/weread_cli/account/web_session.py`](../../src/weread_cli/account/web_session.py)、[`src/weread_cli/account/credentials.py`](../../src/weread_cli/account/credentials.py)、[`src/weread_cli/account/browser_identity.py`](../../src/weread_cli/account/browser_identity.py)、[`src/weread_cli/account/account.py`](../../src/weread_cli/account/account.py)
- 领域阅读与锚点层：[`src/weread_cli/reading/source_positions.py`](../../src/weread_cli/reading/source_positions.py)、[`src/weread_cli/reading/text_selection.py`](../../src/weread_cli/reading/text_selection.py)
- 渲染与排版层：[`src/weread_cli/rendering/native_render.py`](../../src/weread_cli/rendering/native_render.py)、[`src/weread_cli/rendering/glyph_positions.py`](../../src/weread_cli/rendering/glyph_positions.py)、[`src/weread_cli/rendering/render_worker.py`](../../src/weread_cli/rendering/render_worker.py)、[`src/weread_cli/rendering/native_check.py`](../../src/weread_cli/rendering/native_check.py)、[`src/weread_cli/rendering/book_style.py`](../../src/weread_cli/rendering/book_style.py)、[`src/weread_cli/rendering/color_contrast.py`](../../src/weread_cli/rendering/color_contrast.py)、[`src/weread_cli/rendering/letter_spacing.py`](../../src/weread_cli/rendering/letter_spacing.py)
- 存储、同步与基础设施：[`src/weread_cli/storage/progress.py`](../../src/weread_cli/storage/progress.py)、[`src/weread_cli/storage/reading_time.py`](../../src/weread_cli/storage/reading_time.py)、[`src/weread_cli/storage/read_cache.py`](../../src/weread_cli/storage/read_cache.py)、[`src/weread_cli/sync/position_sync.py`](../../src/weread_cli/sync/position_sync.py)、[`src/weread_cli/sync/exit_queue.py`](../../src/weread_cli/sync/exit_queue.py)、[`src/weread_cli/core/config.py`](../../src/weread_cli/core/config.py)、[`src/weread_cli/core/paths.py`](../../src/weread_cli/core/paths.py)、[`src/weread_cli/core/diagnostics.py`](../../src/weread_cli/core/diagnostics.py)、[`src/weread_cli/core/upgrade.py`](../../src/weread_cli/core/upgrade.py)、[`src/weread_cli/ui/keybindings.py`](../../src/weread_cli/ui/keybindings.py)、[`src/weread_cli/ui/search.py`](../../src/weread_cli/ui/search.py)

### 7.2 外部官方仓库、文档与标准
- **TUI 与终端图形**：
  - Ratatui 官方文档与后端说明：<https://ratatui.rs/concepts/backends/>、<https://docs.rs/ratatui/>
  - Ratatui 色彩降级官方指南与 `termprofile`：<https://ratatui.rs/recipes/render/color-support/>、<https://crates.io/crates/termprofile>
  - Ratatui 文本折行与 CJK 双宽字符官方议题：<https://github.com/ratatui/ratatui/issues/293>、<https://github.com/ratatui/ratatui/issues/2679>、<https://github.com/ratatui/ratatui/issues/2585>
  - `ratatui-image` 官方仓库与文档：<https://github.com/benjajaja/ratatui-image>（已迁入 `ratatui` 组织）、<https://docs.rs/ratatui-image/>
  - `viuer` 官方仓库：<https://github.com/atanunq/viuer>
- **HTML / CSS 解析与 Unicode CJK 排版**：
  - `html5ever`：<https://github.com/servo/html5ever>
  - `scraper`：<https://github.com/rust-scraper/scraper>、<https://docs.rs/scraper/>
  - `lightningcss`：<https://github.com/parcel-bundler/lightningcss>、<https://docs.rs/lightningcss/>
  - Unicode 宽度与断行/分段标准库：<https://docs.rs/unicode-width/>、<https://docs.rs/unicode-segmentation/>、<https://docs.rs/unicode-linebreak/>、<https://docs.rs/icu_segmenter/>、<https://docs.rs/textwrap/>
- **像素级 HTML/CSS 分页与渲染引擎调研**：
  - `blitz`（Dioxus Labs）：<https://github.com/DioxusLabs/blitz>
  - `typst` 与 `typst-render`：<https://github.com/typst/typst>、<https://typst.app/docs/>、<https://docs.rs/typst-render/>
  - 底层布局/文本/2D 渲染栈：<https://github.com/DioxusLabs/taffy>、<https://github.com/linebender/parley>、<https://github.com/pop-os/cosmic-text>、<https://github.com/linebender/tiny-skia>、<https://github.com/linebender/resvg>
  - FFI / 外部浏览器与 WebView 桥接：<https://github.com/ajrcarey/pdfium-render>、<https://github.com/mattsse/chromiumoxide>、<https://github.com/rust-headless-chrome/rust-headless-chrome>、<https://github.com/tauri-apps/wry>
- **网络、存储、凭据、目录与剪贴板**：
  - `reqwest`（`rustls` & `CookieStore`）：<https://docs.rs/reqwest/>
  - `rusqlite`（`bundled`）：<https://docs.rs/rusqlite/>
  - `directories-rs`（macOS 路径立场）：<https://github.com/dirs-dev/directories-rs>（Issues `#47`、`#62`）
  - `keyring-rs`：<https://github.com/open-source-cooperative/keyring-rs>
  - `arboard`：<https://github.com/1Password/arboard>
  - `qrcode`（`Dense1x2`）：<https://docs.rs/qrcode/>
