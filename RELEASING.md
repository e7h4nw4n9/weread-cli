# 发版与验收指南（RELEASING）

本文档说明 `weread-cli` 的自动化定版、更新说明生成、离线锁定归档打包、本机 Ghostty 验收、正式发布与失败恢复流程。

> 当前阶段仅交付 GitHub Release 离线锁定归档（macOS 15+ Apple Silicon / Python 3.13）；Homebrew Formula 与公开 tap 分发将在后续阶段直接复用本阶段产出的 `.tar.gz` 与 `.sha256` 归档。

## 1. 一次性仓库权限配置

首次启用 `release-please` 前，维护者需在 GitHub 仓库页面完成一次设置：

1. 打开 `https://github.com/e7h4nw4n9/weread-cli/settings/actions`。
2. 在 **Workflow permissions** 区域勾选 **Allow GitHub Actions to create and approve pull requests** 并保存。

不需配置额外 PAT 或自定义密钥，工作流全程仅使用内置 `GITHUB_TOKEN`，并按作业最小权限隔离（构建与测试仅 `contents: read`，仅发版与草稿上传步骤具备 `contents: write`）。

## 2. 自动版本号与中文更新说明（`release-please`）

所有合并至 `main` 的提交遵循 Conventional Commits 规范：

- `fix(...)` / `refactor(...)` / `perf(...)`：在 `0.x.y` 阶段升补丁版（如 `0.1.0` → `0.1.1`）。
- `feat(...)` 或破坏性变更（`!:` / `BREAKING CHANGE`）：在 `0.x.y` 阶段升次版本（如 `0.1.0` → `0.2.0`），不会自动跳升 `1.0.0`。
- `chore` / `style` / `test` / `ci`：默认不展示在面向用户的更新说明中。
- 版本基线由 `release-please-config.json`（`bootstrap-sha` 与 `"initial-version": "0.1.0"`）及 `.release-please-manifest.json`（记录当前已发布版本，如 `{".": "0.2.0"}`）锚定；合入 `main` 时请使用保留提交历史的普通合并（而非 Squash/Rebase），确保 `bootstrap-sha` 与历史版本提交在 `main` 历史上有效。

工作流运行机制：

1. 每当普通 PR 或合并提交合入 `main`，`.github/workflows/release.yml` 的 `release-please` 作业自动创建或更新名为 `chore(main): release X.Y.Z` 的 Release PR，通过 `release-please-config.json` 中的 `extra-files`（TOML JSONPath）在**同一个提交内原子更新** `pyproject.toml`、`uv.lock`、`.release-please-manifest.json` 与中文分组的 `CHANGELOG.md`，不再向 PR 分支追加二次 `git push`，彻底消除因二次推送导致的双次 CI 触发与旧提交红叉。
2. 同作业仅通过 `check_pr` 动态解析待校验的 Release PR 分支（兼容含组件后缀的 `release-please--branches--main--components--weread-cli` 命名，并在本次推送未触发 PR 更新时回退查询待合并的 `autorelease: pending` PR），随后交由独立只读下游作业 `verify-release-pr`（`permissions: contents: read`）自动免审批运行 `uv lock --check`、`uv sync --locked --dev --python 3.13`、`ruff check .`、`ruff format --check .`、`mypy` 与 `pytest -q -m "not macos_native"`。
3. 由于工作流全程保持零外部密钥（仅使用内置 `GITHUB_TOKEN`），GitHub 对 `github-actions[bot]` 创建/更新的 Release PR 触发的 `CI` 工作流会默认挂起为唯一 **1 条** `action_required`（不消耗 Runner 配额）。维护者通常直接依据 `verify-release-pr` 绿灯结果审阅或微调更新说明即可；若希望在合并前额外触发包含 macOS 全量单测与离线归档验证的 `CI` 检查，直接在 PR 页面点击该条 `CI` 的 **Approve and run** 即可。合并至 `main` 后，`CI / verify-macos-native`（单 `macos-15` Runner 作业，顺序执行全量 `pytest -q` 与条件化离线归档试打包验证，避免并发申请多台 macOS Runner 排队超时）也会再次兜底。

## 3. 自动生成可验收的 Draft Release

维护者审阅并合并 Release PR 后，`release.yml` 自动执行：

1. `release-please` 依据 `release-please-config.json` 的 `"draft": true` 与 `"force-tag-creation": true` 创建对应版本（`vX.Y.Z`）的 **GitHub Draft Release**（草稿状态，尚未对外公开）并立即落盘实体 Git tag，避免因草稿无实体 tag 导致后续运行回退 `bootstrap-sha` 而误开重复 Release PR（`weread upgrade` 查询 `/releases/latest`，仅感知已公开 Release，不受草稿与 tag 影响；若草稿验收未通过需彻底废弃该版本号，需同步清理远端对应 tag，日常建议按第 5 节直接走下一补丁版）。
2. `build-and-verify` 在 `macos-15` ARM64 runner 上以只读权限运行全量 `ruff`、`mypy`、`pytest`，调用 `scripts/build_release_bundle.py` 生成：
   - `weread-cli-X.Y.Z-macos-arm64.tar.gz`（含应用 wheel、按 `uv.lock` 锁定的全部 Python 3.13 运行依赖 wheel、带 SHA-256 的 `requirements.lock.txt`、`LICENSE`、`install.sh`、`uninstall.sh` 与 `BUNDLE_INFO.json`）
   - `weread-cli-X.Y.Z-macos-arm64.tar.gz.sha256`
3. 调用 `scripts/verify_release_bundle.py` 在隔离 `HOME` 中完成归档 SHA-256 校验、篡改 wheel 哈希拦截测试、离线安装、版本比对、中文排版与 PDF 栅格化、原地升级数据保留与标准/彻底卸载测试。
4. 全部通过后，`upload-draft-assets` 复核 `.sha256` 校验文件并强校验目标仍为草稿态，先清理同名旧资产并完成 `.tar.gz` 与 `.sha256` 全部上传，最后一步再 `PATCH` 草稿元信息（幂等清除历史 `[BUILD FAILED - DO NOT PUBLISH] ` 标题前缀与正文失败警示块、更新构建校验元数据块并严格保留 `tag_name` 与 `target_commitish`）。若构建或上传任一步失败，`mark-draft-failed` 会自动为该 Draft Release 幂等加上 `[BUILD FAILED - DO NOT PUBLISH] ` 标题前缀与顶部失败警示块（附失败运行链接），防止误发空包。

## 4. 下载草稿归档并在本机 Ghostty 验收

Draft Release 资产不可匿名下载，请使用已登录的 `gh` CLI 下载并校验：

```bash
VERSION="0.1.0"
WORK_DIR="$(mktemp -d)"
gh release download "v${VERSION}" \
  --repo e7h4nw4n9/weread-cli \
  --dir "${WORK_DIR}" \
  --pattern "weread-cli-${VERSION}-macos-arm64.tar.gz*"

cd "${WORK_DIR}"
shasum -a 256 -c "weread-cli-${VERSION}-macos-arm64.tar.gz.sha256"
tar -xzf "weread-cli-${VERSION}-macos-arm64.tar.gz"
"./weread-cli-${VERSION}-macos-arm64/install.sh"
```

安装后在**原生 Ghostty** 核对：

1. 确认调用的是离线安装入口而非项目 `.venv`：
   ```bash
   which weread            # 应指向 ~/.local/bin/weread
   weread --version        # 应输出 weread-cli 0.1.0
   weread doctor           # 终端能力、中文排版与栅格化均通过
   ```
2. 若此前使用源码 `uv` 托管 Python 登录过账号，首次切换到归档安装对应的 Python 3.13 时，macOS Keychain 可能弹出一次授权确认（因底层 Python ad-hoc CDHash 变化），点击「始终允许」即可继续沿用 `weread-cli` Keychain 凭据。
3. 按 [网页会话验收](todo/current/web-session-recovery.md#本机验收) 与 [阅读稳定性验收](todo/current/reading-stability/acceptance.md) 使用 `weread --debug` 完成本人账号实测（含图章节、会话恢复、切章续读、跨端位置及至少 60 个有效秒后的官方时长核对）。
4. 记录版本、提交 SHA、归档 SHA-256 与脱敏验收结论；若候选提交或归档发生变化，须重新验收。

### 卸载验收安装包

```bash
# 标准卸载（仅移除虚拟环境与 ~/.local/bin/weread，保留进度库、缓存、日志与 Keychain）
~/.local/share/weread-cli/uninstall.sh

# 如需彻底清理本地数据目录（建议先运行 weread logout 清除 Keychain）
~/.local/share/weread-cli/uninstall.sh --purge-data
```

## 5. 正式发布

正式公开 Draft Release 前，必须逐项核对以下 **3 项发布前硬核对清单**：

1. **工作流全绿**：对应提交在 `main` 上的 `CI`（含 `verify-macos-native` 全量 `pytest -q`）与 `Release Draft`（含 `build-and-verify`、`upload-draft-assets`）全部通过。
2. **标签与草稿状态正常**：Draft Release 的 `tag_name` 为预期的 `vX.Y.Z`，且草稿标题不含 `[BUILD FAILED - DO NOT PUBLISH]` 前缀、正文不含构建失败警示块（`<!-- release-build-status:start -->`）。
3. **归档与校验产物完整一致**：Draft Release 资产同时包含 `weread-cli-X.Y.Z-macos-arm64.tar.gz` 与 `weread-cli-X.Y.Z-macos-arm64.tar.gz.sha256`，且正文记录的提交 SHA 与归档 SHA-256 与本机验收记录完全一致。

核对无误后，在 GitHub Releases 草稿编辑页点击 **Publish release** 正式发布（或直接使用 `gh release edit "v${VERSION}" --draft=false` 发布）。

> 已公开的 Release 资产严禁覆盖；若发布后发现问题，请通过新的修复 PR 走下一版本号（如 `0.1.1`）。

## 6. 打包或上传失败的恢复与草稿自愈流程

若合并 Release PR 后 `build-and-verify` 或 `upload-draft-assets` 失败（且未被取消）：

1. **`mark-draft-failed` 自动防护**：工作流会强校验目标仍为草稿态，幂等为其标题加上 `[BUILD FAILED - DO NOT PUBLISH] ` 前缀，并在正文顶部写入包含失败运行链接的 `<!-- release-build-status:start -->...<!-- release-build-status:end -->` 警示块（同时显式保留 `tag_name` 与 `target_commitish`），防止误发空资产草稿。
2. **重跑或手动恢复**：确认目标版本在 GitHub Releases 页面仍处于 **Draft** 状态（或尚未创建）后，直接重跑失败的 `Release Draft` 运行，或在 GitHub Actions 页面选择 **Release Draft** 工作流、选择分支 **`main`** 点击 **Run workflow** 手动触发 `workflow_dispatch`。
3. **成功自愈清理**：工作流会按当前 `main` 的 `pyproject.toml` 版本自动复用已有 Draft Release，重新完成构建、端到端验证、同名旧资产清理及 `.tar.gz` / `.sha256` 全部上传；全部上传成功后，最后一步 `PATCH` 会自动剥离标题中的 `[BUILD FAILED - DO NOT PUBLISH] ` 前缀、彻底移除正文顶部失败警示块并更新构建校验元数据块。若该版本已正式公开，工作流将直接报错终止以防误覆盖。
