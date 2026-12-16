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
- 首版由 `release-please-config.json`（`"initial-version": "0.1.0"`）与空 `.release-please-manifest.json` 锚定为 `0.1.0`；合入 `main` 时请使用保留提交历史的普通合并（而非 Squash/Rebase），确保 `bootstrap-sha` 在 `main` 历史上有效。

工作流运行机制：

1. 每当普通 PR 合入 `main`，`.github/workflows/release.yml` 的 `release-please` 作业自动创建或更新名为 `chore(main): release X.Y.Z` 的 Release PR，自动更新 `pyproject.toml` 与中文分组的 `CHANGELOG.md`。
2. 同作业动态解析 `release-please` 实际创建的 Release PR 分支（兼容含组件后缀的 `release-please--branches--main--components--weread-cli` 命名，并在本次推送未触发 PR 更新时回退查询待合并的 `autorelease: pending` PR），检出后运行 `uv lock` 同步 `uv.lock` 中的项目版本号并校验 `uv lock --check`。
3. 维护者在合并该 Release PR 前，可直接在 PR 中审阅或微调更新说明文案；由于工作流全程仅使用内置 `GITHUB_TOKEN`，机器人推送 `uv.lock` 同步提交不会自动触发 `CI` 工作流，如需在合并前重跑 PR 的 `CI` 检查，可关闭并重新打开该 Release PR（或在 PR 上提交一次更新说明微调）。

## 3. 自动生成可验收的 Draft Release

维护者审阅并合并 Release PR 后，`release.yml` 自动执行：

1. `release-please` 创建对应版本（`vX.Y.Z`）的 **GitHub Draft Release**（草稿状态，尚未对外公开）。
2. `build-and-verify` 在 `macos-15` ARM64 runner 上以只读权限运行全量 `ruff`、`mypy`、`pytest`，调用 `scripts/build_release_bundle.py` 生成：
   - `weread-cli-X.Y.Z-macos-arm64.tar.gz`（含应用 wheel、按 `uv.lock` 锁定的全部 43 个 Python 3.13 运行依赖 wheel、带 SHA-256 的 `requirements.lock.txt`、`LICENSE`、`install.sh`、`uninstall.sh` 与 `BUNDLE_INFO.json`）
   - `weread-cli-X.Y.Z-macos-arm64.tar.gz.sha256`
3. 调用 `scripts/verify_release_bundle.py` 在隔离 `HOME` 中完成归档 SHA-256 校验、篡改 wheel 哈希拦截测试、离线安装、版本比对、中文排版与 PDF 栅格化、原地升级数据保留与标准/彻底卸载测试。
4. 全部通过后，`upload-draft-assets` 复核校验文件并确认目标仍为草稿，将提交 SHA 与 SHA-256 摘要写入草稿正文并上传 `.tar.gz` 与 `.sha256`。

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

确认本机验收记录中的提交 SHA 与归档 SHA-256 与 GitHub Draft Release 完全一致后，在 GitHub Releases 草稿编辑页先核对左上角 Tag 为预期的 `vX.Y.Z`，再点击 **Publish release** 正式发布（或直接使用 `gh release edit "v${VERSION}" --draft=false` 发布）。

> 已公开的 Release 资产严禁覆盖；若发布后发现问题，请通过新的修复 PR 走下一版本号（如 `0.1.1`）。

## 6. 打包或上传失败的恢复步骤

若合并 Release PR 后 `build-and-verify` 或 `upload-draft-assets` 因网络或 runner 抖动失败：

1. 确认目标版本在 GitHub Releases 页面仍处于 **Draft** 状态（或尚未创建）。
2. 在 GitHub Actions 页面选择 **Release Draft** 工作流，选择分支 **`main`** 点击 **Run workflow** 手动触发 `workflow_dispatch`。
3. 工作流会按当前 `main` 的 `pyproject.toml` 版本自动复用已有 Draft Release，重新完成构建、验证并幂等替换草稿资产；若该版本已正式公开，工作流将直接报错终止以防误覆盖。
