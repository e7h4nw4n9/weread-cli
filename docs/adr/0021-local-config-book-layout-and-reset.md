# 本地整体配置扩展、单书排版覆写持久化与阅读页 `Shift+R` 还原

## 背景

[ADR-0020](./0020-library-resume-config-highlight-and-vim-count.md) 引入了遵循 `XDG_CONFIG_HOME` 的只读 `config.toml`，当时仅承载书架行号模式；阅读页的排版参数（**阅读字号倍率**、行距、**阅读字间距倍率**）仍仅存于单次开书内存中，离书或重启即丢失，页边距与正文字体、默认日志等级及终端图形协议也无法通过本地配置定制。

## 决策

1. **只读本地整体配置与按账号隔离单书排版覆写分层**：
   - `~/.config/weread-cli/config.toml` 继续作为启动单次只读加载的**本地整体配置**（不区分账号、缺失不写盘、单字段非法告警并回退内置默认值），新增 `[reader]`（`font_scale`、`line_height`、`letter_spacing_scale`、`margin_y`、`margin_x`、`font_family`）、`[logging]`（`level`）与 `[rendering]`（`protocol`）。
   - `~/.local/share/weread-cli/progress.sqlite3` 新增按 `(account_id, book_id)` 隔离的 `book_layout_preferences` 表承载**单书排版覆写**，仅记录阅读页运行期可实时调节的三元组 `(font_scale, line_height, letter_spacing_scale)`。
   - 加载优先级固定为：**单书排版覆写 > 本地整体配置 > 内置默认值**。
2. **整组快照覆写、确认渲染后落盘与自动回落**：
   - 单书覆写采用整组快照而非逐字段稀疏覆写，使每本书处于清晰的二态模型（「跟随**本地整体配置**」或「使用**单书排版覆写**」）。
   - 实时调节排版经 120ms 防抖且重排**渲染成功**后才写盘，渲染失败仅回滚内存不污染磁盘；若调整后生效的三元组与当前**本地整体配置**完全一致，自动删除该书覆写行使其回到跟随整体配置状态；SQLite 读写异常降级不中断阅读。
3. **阅读页 `Shift+R`（`R`）一键还原**：
   - 在图形阅读页新增 `R` / `shift+r` 绑定，删除当前账号下本书的**单书排版覆写**，将排版参数恢复为**本地整体配置**并保持当前**阅读锚点**重排，不改写**阅读更新时间**、不触发云端同步。
4. **静态排版、日志等级与强制图形协议边界**：
   - `[reader].font_family` 仅覆盖正文基础字体（`html, body`）及启动中文字体自检，不改写**原书排版样式规范化**中楷体、仿宋与等宽字体的回退链，避免自定义字体栈破坏等宽回退；`margin_y`/`margin_x`/`font_family` 同步进入**会话渲染缓存**指纹与净内容区最小尺寸校验。
   - `[logging].level` 在 CLI 入口前置加载并覆盖 `weread`、`weread doctor`、`weread logout` 与渲染子进程，优先级固定为 `CLI --log-level > CLI --debug > config.toml > warning`。
   - `[rendering].protocol` 配置为 `"kitty"` 或 `"sixel"` 时，启动仍探测单元格尺寸与终端前/背景色，但不等待或依赖终端回复图形协议，避免复用器/代理环境下拖慢启动或误报无协议。

## 权衡与边界

- 保持 `config.toml` 只读而不由程序回写，避免引入 TOML 写入依赖与破坏用户手写注释排版；用户运行期个性化调整统一落入账号隔离的 SQLite 持久化层。
- 本次不将封面过滤、预取延迟、缓存条目数或网络/空闲阈值暴露到 `config.toml`，避免配置面过度膨胀。
