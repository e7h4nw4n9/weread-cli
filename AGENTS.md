# weread-cli

## 验证流水线与本机环境

- **标准验证顺序**：修改跨模块公共签名或键位时先 `rg` 全仓测试调用点；开发迭代跑定向单测、`.venv/bin/ruff check .`、`.venv/bin/ruff format --check .` 与定向 `.venv/bin/mypy <path>`；完成 `/code-review` 并修完所有发现后，收尾再统一执行一次全量 `.venv/bin/mypy` 与全量 `.venv/bin/pytest -q`（按平台可先分层跑 `-m "not macos_native"` 或 `-m macos_native`）；改动异步或 UI 代码后须执行慢调度压测 `WEREAD_TEST_STRESS_THREAD_DELAY_MS=2 .venv/bin/pytest -q tests/ui/`。
- **开发分支守卫**：所有代码修改均在 `dev` 分支进行；若当前位于 `main`，先切换到 `dev` 再编辑。`.pre-commit-config.yaml` 已挂载 `no-direct-commit-to-main` 及兼容 `git worktree` 的共享 `.venv` 检查包装器（`scripts/run_repo_venv_tool.py`），正常提交禁止使用 `--no-verify`。
- **沙盒命令与外部边界**：沙盒内使用 `/Library/Developer/CommandLineTools/usr/bin/git`（避免 `/usr/bin/git` 触发 `xcode-select` 错）；`git` 写操作（锁 `.git/`）与 `gh` 命令需与测试/构建拆步单独执行；读取工作区外配置或日志（`~/.config/weread-cli/`、`~/.local/state/weread-cli/`）直接使用 `read_file`。
- **运行日志**：本机运行与耗时诊断日志位于 `~/.local/state/weread-cli/weread.log`；排查大体积日志时使用 `read_file` 配合 `StartLine`/`EndLine` 从末尾分段读取（派发只读 `research` 子代理排查日志时同样仅用 `read_file`，勿在沙盒 shell 中访问工作区外路径）。

## 导航指针

- **编码规范与硬边界**：在 `/code-review` 或改动涉及缓存生命周期、离线 `from_cache`、写回/切章顺序、日志脱敏、终端协议/视觉基线与瞬态覆层时读 `CODING_STANDARDS.md`。
- **相位边界**：规划或复杂诊断输出完整方案后，只要改动跨越 ≥2 个子系统或已历经多轮日志/抓包排查，先将方案落盘到 `.scratch/<feature>/spec.md`，再建议新开会话或 `/clear` 后进入 `/implement`。
- **只读与并行委托**：代码审查、代码库广度调研与日志排查优先派发只读 `research` 子代理（跨 ≥2 个子系统按子系统并行）；并行实现子代理建议同时活跃 ≤2 路，主代理只消费结构化摘要，不通读子代理原始 transcript。
- **模块入口**：源码按职责分置 `src/weread_cli/`（`account`、`core`、`reading`、`rendering`、`storage`、`sync`、`terminal`、`ui`、`weread`），`tests/` 按同名子目录镜像对应（另含 `tests/packaging/`、`tests/support/`）；启动与配置见 `README.md`。
- **阅读渲染链路**：改动阅读排版、视口或覆层时按职责直达：`ui/graphics_screen.py`（会话与交互编排）、`ui/continuous_pages.py`（滚动视口与覆层坐标）、`rendering/page_layout.py`（单/双页槽位几何）、`rendering/native_render.py`（WeasyPrint 渲染与缓存指纹）。
- **诊断与运维速查**：脱离应用调用 WeasyPrint、读取 `ReadCache`、核对 CoreText 亮度/字号基线、PTY 线协议抓包或排查 CI/发版状态时读 `docs/debug-recipes.md`。

## Agent skills

### Issue tracker

使用本地 Markdown 文件在 `.scratch/<feature>/` 下管理规格与票据。详见 `docs/agents/issue-tracker.md`。

### Triage labels

使用默认的 5 个标准分诊标签（`needs-triage`、`needs-info`、`ready-for-agent`、`ready-for-human`、`wontfix`）。详见 `docs/agents/triage-labels.md`。

### Domain docs

单上下文布局（根目录 `GLOSSARY.md` + `docs/adr/`）。详见 `docs/agents/domain.md`。
