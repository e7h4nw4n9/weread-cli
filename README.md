# 微信读书终端阅读器（weread-cli）

macOS 终端下的微信读书图形阅读器，基于原书 XHTML/CSS 排版渲染书页。

> 运行环境：仅支持 macOS，需使用支持 Kitty Graphics 或 Sixel 协议的终端（推荐 [Ghostty](https://ghostty.org/)）。

## 功能简介

- **账号与凭据**：支持微信扫码登录与官方 API Key 配置，凭据安全存储在 macOS Keychain，支持 `weread logout` 清除本地登录态。
- **书架管理**：按置顶与最近阅读时间排序展示电子书，支持 `R` 一键续读上次阅读的书、`/` 实时搜索过滤、Vim 计数快速跳转，以及通过 `~/.config/weread-cli/config.toml` 配置行号模式（相对/绝对/隐藏）。
- **图形阅读**：保留原书排版、字体层级与插图，支持宽屏自动双页对开、跨章连续翻页、脚注弹窗查看、章内锚点跳转返回，以及 Vim 风格光标定位、流式可视选区与行/段复制（优先写入 macOS 系统剪贴板）。
- **目录与排版调节**：支持层级目录弹窗跳转与搜索，阅读中可实时调整字号、行距与字间距；单书调整后的排版按账号持久化保存，按 `Shift+R`（`R`）可一键还原为本地整体配置。
- **进度同步与离线缓存**：自动记录本地阅读进度并与云端同步，支持有效阅读时长上报及已缓存章节的离线续读。
- **环境诊断**：提供 `weread doctor` 命令检测终端图形协议、字体与排版依赖。

## 常用快捷键

应用内按 `?` 可随时查看并搜索当前页面可用快捷键，按 `q` 或 `Esc` 返回或退出。

- **翻页与章节**：`Space`/`PageDown`/`l`/`→` 下一页，`PageUp`/`h`/`←` 上一页，`[`/`]` 切换上一章/下一章，`t` 打开目录。若希望在 Ghostty 中使用 `Shift+Space` 翻上一页，可在 Ghostty 配置中加入 `keybind = shift+space=text:\x1b[32;2u`。
- **排版与注释**：`+`/`-` 调字号，`Shift+↑`/`Shift+↓` 调行距，`Shift+→`/`Shift+←` 调字间距，`R` 还原默认排版；`c` 进入注释选取模式，`Ctrl+o`/`Backspace` 从章内跳转返回。
- **光标定位与选区复制**：普通阅读态按 `v` 进入**光标定位态**（左侧留白显示混合相对行号），或直按 `Ctrl+v` 进入**可视选区**；支持 `[数字]h/j/k/l`、方向键、`0`/`$`、`w`/`b`/`e`、`{`/`}`、`H`/`M`/`L`、`gg`/`[数字]G`/`G` 与双页模式 `Tab` 切页；光标态支持 `yy`/`[数字]yy` 复制行、`yiw`/`yaw` 复制词、`yip`/`yap` 复制段落以及 `yw`/`ye`/`yb`/`y$`/`y0`/`yj`/`yG`/`ygg` 等 `y + 移动键` 复制（支持前后计数，如 `2yw`/`y2w`），选区态按 `o` 交换首尾端点、`y` 复制选中正文；按 `Esc` 依次清挂起前缀 → 退回光标态 → 退出普通阅读态。

## 安装与运行

### 方式一：GitHub Release 离线安装包（macOS 15+ Apple Silicon）

从 [GitHub Releases](https://github.com/e7h4nw4n9/weread-cli/releases) 下载对应版本的 `.tar.gz` 归档与 `.sha256` 校验文件。需预先安装系统 Pango 与 Python 3.13（例如 `brew install pango python@3.13`）：

```bash
shasum -a 256 -c weread-cli-0.1.0-macos-arm64.tar.gz.sha256
tar -xzf weread-cli-0.1.0-macos-arm64.tar.gz
./weread-cli-0.1.0-macos-arm64/install.sh

weread doctor
weread
```

- **升级**：运行 `weread upgrade`（支持 `--check` 仅检查更新、`--version X.Y.Z` 指定更高版本、`-y` 跳过确认），也可手动下载新版本归档并重新运行 `./install.sh`，本地进度、缓存与凭据自动保留。
- **卸载**：运行 `~/.local/share/weread-cli/uninstall.sh`（如需一并清理本地数据，可先执行 `weread logout` 再加 `--purge-data` 参数）。

### 方式二：源码运行

需要 Python 3.12+、[uv](https://docs.astral.sh/uv/) 及系统 Pango（`brew install pango`）：

```bash
uv sync --dev
uv run weread doctor
uv run weread
```

常用子命令：`weread --help`、`weread --version`、`weread doctor`、`weread upgrade`、`weread upgrade --check`、`weread logout`。

## 本地配置

应用启动时以只读方式加载 `${XDG_CONFIG_HOME:-~/.config}/weread-cli/config.toml`（文件或字段缺省时静默使用内置默认值，不自动写盘）。阅读页排版加载优先级为：**单书排版覆写（按账号保存在本地持久化数据中） > 本地整体配置 > 内置默认值**；在阅读页按 `Shift+R`（`R`）可清除当前书籍的单书覆写并还原为本地整体配置。

```toml
[library]
line_numbers = "relative"          # 书架行号模式：relative | absolute | none

[reader]
font_scale = 1.0                   # 默认阅读字号倍率（0.5–5.0）
line_height = 1.6                  # 默认行距（0.8–5.0）
letter_spacing_scale = 1.0         # 默认阅读字间距倍率（0.0–5.0）
line_width = 36                    # 每行目标汉字数（20–120，0 表示不限制行宽）
page_layout = "auto"               # 宽屏布局策略：auto（自动双页/居中）| center（仅单栏居中）| full（整屏铺满）
margin_y = 24                      # 上下页边距 px（0–200）
margin_x = 32                      # 左右页边距 px（0–200）
# font_family = "'PingFang SC', 'Hiragino Sans GB', 'Heiti SC', sans-serif" # 默认正文字体声明（缺省即使用系统无衬线链）

[logging]
level = "warning"                  # 日志等级：error | warning | info | debug（CLI 参数优先）

[rendering]
protocol = "auto"                  # 图形协议：auto | kitty | sixel
```

## 开发与验证

```bash
uv run ruff check .
uv run mypy
uv run pytest
uv build
```

源码位于 `src/weread_cli/`，测试位于 `tests/`。更多文档见 [术语表](GLOSSARY.md)、[架构决策](docs/adr/) 与 [发版指南](RELEASING.md)。

## 免责声明

1. 本项目为个人非官方开源工具，与腾讯及微信读书无任何关联。
2. 仅供个人学习与技术交流，仅限阅读本人账号拥有合法权限的书籍，禁止用于任何商业用途或违反平台服务条款的行为。
3. 本项目按“现状”提供，不作任何明示或暗示的担保；使用本项目所产生的账号安全、数据或合规风险由使用者自行承担。
