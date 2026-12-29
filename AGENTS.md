# weread-cli

## 验证命令与本机环境

- **代码检查与格式**：`.venv/bin/ruff check .`、`.venv/bin/ruff format --check .`（配置见 `pyproject.toml`，提交前由 `.pre-commit-config.yaml` 校验）。
- **类型检查**：开发迭代可定向运行 `.venv/bin/mypy <path>`，收尾运行全量 `.venv/bin/mypy`（配置见 `pyproject.toml`）。
- **测试分层**：开发迭代运行目标文件 `.venv/bin/pytest tests/<path>.py`（默认 `--tb=short`）；按平台与原生依赖分层可执行跨平台集 `.venv/bin/pytest -q -m "not macos_native"` 或原生专项 `.venv/bin/pytest -q -m macos_native`；全量 `.venv/bin/pytest -q` 仅在最终收尾执行一次（本机实测 1023 条用例约 3 分 42 秒）。
- **慢调度压测**：修改异步或 UI 代码后，使用 `WEREAD_TEST_STRESS_THREAD_DELAY_MS=2 .venv/bin/pytest -q tests/ui/`（或核心异步套件 `tests/ui/test_session_recovery.py tests/ui/test_exit_sync_queue_ui.py tests/ui/test_login_ui.py tests/ui/test_home.py`）注入 2ms 线程池调度延迟以复现 CI 竞态。
- **开发分支与本地分支守卫**：所有代码修改均在 `dev` 分支进行；修改前若当前位于 `main`，先切换到 `dev` 再编辑，禁止直接在 `main` 修改代码。`.pre-commit-config.yaml` 已挂载 `no-direct-commit-to-main` 钩子（`python3 scripts/check_branch_guard.py`，无文件过滤，兼容 git worktree 与沙盒 Git），自动拦截非合并态直接向 `main` 提交；正常合并（`MERGE_HEAD` 存在）自动放行，极端 `revert`/`cherry-pick` 场景可显式使用 `WEREAD_ALLOW_MAIN_COMMIT=1`。
- **沙盒 Git**：沙盒内使用 `/Library/Developer/CommandLineTools/usr/bin/git`（避免 `/usr/bin/git` 触发 `xcode-select` 错）。
- **独立渲染脚本**：脱离应用直接调用 WeasyPrint 时需带 `DYLD_FALLBACK_LIBRARY_PATH=/opt/homebrew/lib:/usr/local/lib`。
- **运行日志**：本机运行与耗时诊断日志位于 `~/.local/state/weread-cli/weread.log`；排查大体积日志时优先派发只读 `research` 子代理提取根因摘要，避免整段原始日志灌入主上下文。

## 导航指针

- **编码规范与硬边界**：仅在 `/code-review` 或改动涉及缓存生命周期、离线 `from_cache`、写回/切章顺序与日志脱敏硬边界时读 `CODING_STANDARDS.md`。
- **相位边界**：规划结束准备 `/implement` 时，若当前上下文已达 `100k+` tokens，先将方案落盘到 `.scratch/<feature>/spec.md`，再 `/clear` 或 `/compact` 后进入实现。
- **只读委托**：代码审查、代码库广度调研与日志排查统一使用只读 `research` 子代理；跨 2 个及以上子系统调研时按子系统并行派发多个窄范围子代理，将单个子代理控制在 `<100k` 上下文。
- **模块入口**：源码按职责分置 `src/weread_cli/`（`account`、`core`、`reading`、`rendering`、`storage`、`sync`、`terminal`、`ui`、`weread`），测试对应 `tests/`；启动与配置见 `README.md`。
- **阅读渲染链路**：改动阅读排版、视口或覆层时按职责直达：`ui/graphics_screen.py`（会话与交互编排）、`ui/continuous_pages.py`（滚动视口与覆层坐标）、`rendering/page_layout.py`（单/双页槽位几何）、`rendering/native_render.py`（WeasyPrint 渲染与缓存指纹）。

## Agent skills

### Issue tracker

使用本地 Markdown 文件在 `.scratch/<feature>/` 下管理规格与票据。详见 `docs/agents/issue-tracker.md`。

### Triage labels

使用默认的 5 个标准分诊标签（`needs-triage`、`needs-info`、`ready-for-agent`、`ready-for-human`、`wontfix`）。详见 `docs/agents/triage-labels.md`。

### Domain docs

单上下文布局（根目录 `GLOSSARY.md` + `docs/adr/`）。详见 `docs/agents/domain.md`。
