# weread-cli

## 验证命令与本机环境

- **代码检查与格式**：`.venv/bin/ruff check .`、`.venv/bin/ruff format --check .`（配置见 `pyproject.toml`，提交前由 `.pre-commit-config.yaml` 校验）。
- **类型检查**：开发迭代可定向运行 `.venv/bin/mypy <path>`，收尾运行全量 `.venv/bin/mypy`（配置见 `pyproject.toml`）。
- **测试分层**：开发迭代运行目标文件 `.venv/bin/pytest tests/<path>.py`（默认 `--tb=short`）；全量 `.venv/bin/pytest -q` 耗时约 5 分钟，仅在最终收尾执行一次。
- **沙盒 Git**：沙盒内使用 `/Library/Developer/CommandLineTools/usr/bin/git`（避免 `/usr/bin/git` 触发 `xcode-select` 错）。
- **独立渲染脚本**：脱离应用直接调用 WeasyPrint 时需带 `DYLD_FALLBACK_LIBRARY_PATH=/opt/homebrew/lib:/usr/local/lib`。
- **运行日志**：本机运行与耗时诊断日志位于 `~/.local/state/weread-cli/weread.log`；排查大体积日志时优先派发只读 `research` 子代理提取根因摘要，避免整段原始日志灌入主上下文。

## 导航指针

- **编码规范与硬边界**：仅在 `/code-review` 或改动涉及缓存生命周期、离线 `from_cache`、写回/切章顺序与日志脱敏硬边界时读 `CODING_STANDARDS.md`。
- **只读委托**：代码审查、代码库广度调研与日志排查统一使用只读 `research` 子代理（保持 `<150k` 上下文且系统提示减半）。
- **模块入口**：源码按职责分置 `src/weread_cli/`（`account`、`core`、`reading`、`rendering`、`storage`、`sync`、`terminal`、`ui`、`weread`），测试对应 `tests/`；启动与配置见 `README.md`。

## Agent skills

### Issue tracker

使用本地 Markdown 文件在 `.scratch/<feature>/` 下管理规格与票据。详见 `docs/agents/issue-tracker.md`。

### Triage labels

使用默认的 5 个标准分诊标签（`needs-triage`、`needs-info`、`ready-for-agent`、`ready-for-human`、`wontfix`）。详见 `docs/agents/triage-labels.md`。

### Domain docs

单上下文布局（根目录 `GLOSSARY.md` + `docs/adr/`）。详见 `docs/agents/domain.md`。
