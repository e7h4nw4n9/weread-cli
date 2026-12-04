# Homebrew 与 GitHub 发布设计

状态：deferred。本轮只保存设计，不执行发布、仓库合并或环境修改。

- 目标 macOS 15+ Apple Silicon，Python 3.13；命令 weread，公式 weread-cli，计划使用 e7h4nw4n9/homebrew-tap。
- 应用和锁定的运行时 wheelhouse 打包 ARM64 归档；Homebrew 提供 Python/Pango，独立 venv 禁用系统 site-packages，pip 离线安装并检查哈希；不引入 PyPI 发布、bottle 或冻结可执行文件。
- 保留远端 GPLv3 许可证及本地、远端双方 Git 历史，不强制推送。仓库计划为 e7h4nw4n9/py-weread。
- Release Please v5 固定提交 45996ed1f6d02564a971a2fa1b5860e934307cf7，首次 0.1.0；fix 升补丁、feat/破坏性改动升次版本，保持 0.x，1.0 另行决定。
- Python 策略更新 pyproject、CHANGELOG 和 uv.lock 对应包版本；manifest/config 为版本来源，首次使用空 manifest。
- 普通 PR 运行源码 CI；Release Please 创建草稿，按返回的提交 SHA 构建、验证、上传，成功后发布并创建 tap PR。草稿未完成时阻止推进版本，支持手动恢复，不覆盖已发布资产。
- 分离创建发布与维护发布 PR 的流程；源仓库与 tap 使用各自最小权限凭据，由用户在 GitHub 配置，不提交密钥。
- CI 临时环境验证安装和升级，归档保留许可证；增加 RELEASING 文档。完整发布验收沿用 13，当前不启动。
