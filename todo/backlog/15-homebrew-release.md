# 15：GitHub 自动打包首发与后续 Homebrew 分发

状态：分两阶段推进。**阶段一（GitHub Actions 自动定版、中文更新说明与可安装归档）已实施，待仓库权限开启与本机 Ghostty 首发验收**；**阶段二（Homebrew Formula 与公开 tap 分发）延后处理**，届时直接复用阶段一产出的 `.tar.gz` 与 `.sha256` 归档。

## 阶段一：自动定版、更新说明与可安装归档（当前优先）

- 基于 `release-please`（`release-please-config.json` + `.release-please-manifest.json`）按中文 Conventional Commits 自动计算版本号（首版 `0.1.0`，`0.x.y` 阶段修复升补丁版、功能或破坏性变更升次版本）并生成中文分组 `CHANGELOG.md`，同步维护 Release PR 中的 `pyproject.toml` 与 `uv.lock`。
- PR 与 `main` 推送自动运行 `.github/workflows/ci.yml`（macOS 15 ARM64）：覆盖 `ruff`、`mypy`、`pytest`、离线锁定归档试打包及隔离 `HOME` 安装/防篡改/原生排版/升级/卸载验证。
- 合并 Release PR 后，`.github/workflows/release.yml` 自动创建 Draft Release（`draft: true`），经只读 `macos-15` 全量校验构建 `weread-cli-<version>-macos-arm64.tar.gz`（含应用 wheel、按 `uv.lock` 锁定的全部 43 个 Python 3.13 运行依赖 wheel、带哈希的 `requirements.lock.txt`、`LICENSE`、`install.sh`、`uninstall.sh` 与 `BUNDLE_INFO.json`）及 `.sha256`，验证通过后由独立 `contents: write` job 上传至草稿；支持 `workflow_dispatch` 失败恢复，严禁覆盖已公开 Release。
- 本机通过 `./install.sh` 安装到 `~/.local/share/weread-cli/venv/` 与 `~/.local/bin/weread`，通过 `~/.local/share/weread-cli/uninstall.sh` 安全卸载（默认保留进度库、缓存、日志与 Keychain，可选 `--purge-data` 彻底清理）。发版与验收步骤见 [RELEASING.md](../../RELEASING.md)。

### 阶段一本地执行票据

1. [01 离线锁定归档、安装/卸载脚本与 CI 适配](../../.scratch/release-packaging/issues/01-ci-metadata-and-offline-bundle.md)（已完成）
2. [02 基于 release-please 的自动定版、更新说明与 Draft Release](../../.scratch/release-packaging/issues/02-release-please-draft-workflow.md)（已完成）
3. [03 本机 Ghostty 验收首发草稿并发布 v0.1.0](../../.scratch/release-packaging/issues/03-ghostty-acceptance-and-publish.md)（待维护者执行）

## 阶段二：Homebrew Formula 与公开 tap 分发（延后处理）

待阶段一首版正式发布稳定后按需启动，直接复用公开 Release 的 `.tar.gz` 与 `.sha256`：

- `e7h4nw4n9/homebrew-tap` 的 Formula 固定公开归档 URL 与 SHA-256，声明 `depends_on arch: :arm64`、`depends_on macos: :sequoia`、`depends_on "python@3.13"` 与 `depends_on "pango"`，使用 `virtualenv_create(libexec, "python3.13", system_site_packages: false, without_pip: true)` 离线校验哈希安装，并通过 `WEREAD_CLI_INSTALL_SOURCE="homebrew"` 与 `WEREAD_CLI_HOMEBREW_LIB` 复用已有运行时机制。
- 延后票据保留于 `.scratch/homebrew-release/issues/`，待启动阶段二时按单临时 tap + 自动 `revision` 升级校验与公开 tap 清理流程复核执行。
