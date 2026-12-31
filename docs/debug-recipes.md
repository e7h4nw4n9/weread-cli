# 诊断与运维速查（debug-recipes）

供排查渲染、缓存、终端协议与 CI/发版问题时按需查阅，避免重复试错。

## 1. 启动与渲染日志核查

- 日志路径：`~/.local/state/weread-cli/weread.log`（使用 `read_file` 按 `StartLine`/`EndLine` 分段读取，勿在沙盒 shell 中直接访问工作区外文件）。
- 首先核对最新一条 `app.start` 与 `render.completed` 记录：
  - `app.start`：`version`（确认是否跑在旧版全局安装）、`config_loaded`（是否命中用户 `config.toml`）、`font_family`、`protocol`、`log_level`；
  - `render.completed`：`page_width`、`page_height`、`cell_width`、`cell_height`、`columns`、`font_scale`、`line_height`、`letter_spacing_scale`、`font_family`、`fg`、`bg`、`protocol`、`cache_hit`、`elapsed_ms`。
- 若 `config_loaded=true` 且字体/行宽异常，直接用 `read_file` 检查 `~/.config/weread-cli/config.toml` 是否硬编码了旧默认值。

## 2. 脱离应用调用 WeasyPrint 与避免终端探测噪音

- 脱离主应用直接执行排版/栅格化脚本时，必须设置动态库路径：

```bash
DYLD_FALLBACK_LIBRARY_PATH=/opt/homebrew/lib:/usr/local/lib .venv/bin/python -c "..."
```

- 仅排查排版/样式时，直接导入 `weread_cli.rendering.*` 模块，避免在非 TTY 脚本中导入 `textual_image`（否则其导入期终端单元格查询会在非交互终端触发 `get_cell_size` 超时 traceback）。
- 较复杂的诊断脚本优先写入临时 `.py` 文件执行，避免单行 `python -c` 多层引号/f-string 转义语法错。

## 3. 读取 `ReadCache` 本地原始阅读缓存

`ReadCache`（`src/weread_cli/storage/read_cache.py`）按账号哈希与 JSON 序列化 key 元组存储原始缓存，优先复用其接口而非手推 SHA-256 路径：

```python
from pathlib import Path
from weread_cli.storage.read_cache import ReadCache

cache = ReadCache(Path.home() / ".cache/weread-cli/reading", account_id="<account_id>")
# 查看目录：cache.directory；读取已缓存条目：cache.load(("chapter", book_id, chapter_uid))
```

## 4. 终端协议与视觉基线验证

- **键盘/焦点协议**：排查快捷键或焦点事件时，先核对 Textual `LinuxDriver` 实际启用的终端协议模式（如 Kitty 键盘协议标志位与多路复用器对 DECSET 1004 焦点事件的转发行为），勿仅以手造转义序列单测作为实机结论。
- **TGP/Sixel 覆层与双流撕裂**：Textual `HeadlessDriver` 会屏蔽真实 `WriterThread` 与双 FD 输出时序；排查闪烁/花屏须使用真实 `pty.openpty()` 捕获并解析输出字节流。
- **字体/暗底亮度调整**：修改字体回退链或暗底 alpha/LUT 校准后，使用原生 WeasyPrint 渲染样例页并对比 macOS CoreText 像素亮度与中英混排 x-height，再定稿参数。

## 5. CI 与发版排障速查

完整发版流程与恢复步骤见 [RELEASING.md](../RELEASING.md)，常见误判提示：

- **触发范围与 Release PR 校验**：`ci.yml` 与 `release.yml` 均仅监听 `main` 分支的 `push`（`release.yml` 另支持 `workflow_dispatch`），不监听 `dev` 或 `pull_request`；Release PR 的免审批校验由 `release.yml` 的 `verify-release-pr` 完成，避免 `dev` 分支或 `github-actions[bot]` PR 产生多余运行与 `action_required` 记录。
- **排查远端运行日志**：`gh` 需读取 `~/.config/gh/config.yml`，执行 `gh run view <id> --log-failed` 或 `gh api` 时需与本地命令拆步运行。

## 6. 规划技能显式调用提示

- `grill-with-docs` 配置了 `disable-model-invocation: true`，不在模型默认技能清单中；需要启动领域文档访谈规划时，直接输入 `/mattpocock-skills:engineering:grill-with-docs`（避免在 `/plan` 文本中口述触发反复搜索插件目录）。
