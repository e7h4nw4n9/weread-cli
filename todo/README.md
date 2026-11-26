# 项目待办

本目录是后续工作的唯一执行索引；`.scratch` 原票据保留为历史来源。01–06 已完成。

## 本轮优先执行

- [网页会话续期与图片重登修复：待本机验收](current/web-session-recovery.md)

- [基础阅读稳定性与时长同步：七张票据](current/reading-stability.md)

原07当前在线部分由新05–07承接，O01由新02承接；其他旧待办保持暂缓，本轮以新索引为准。

## 当前交互优化

- [扫码浏览器身份与清除登录](optimization/O10-browser-identity-logout.md)

- [图片会话失效与自动恢复](optimization/O09-image-session-recovery.md)

- [阅读字号、翻页交互与透明背景](optimization/O08-reading-display-navigation.md)

- [统一右上角任务消息](optimization/O07-unified-task-messages.md)
- [精简 TUI 与书架展示](optimization/O06-minimal-tui.md)

## 当前顺序

- [统一同步来源与回执判定](refactor/R01-sync-policy.md)
- [共享写入上下文及类型检查](refactor/R02-write-context.md)
- [按职责分包](refactor/R03-packages.md)

## 后续优化

- [目录弹窗期间同步切换](optimization/O01-modal-sync.md)
- [空白字符定位](optimization/O02-whitespace-anchor.md)
- [跨页重复表头映射](optimization/O03-table-header.md)
- [排版失败提示](optimization/O04-render-error.md)
- [长章重复解析性能](optimization/O05-long-chapter.md)

## 暂缓功能

- [07-adaptive-reading-time-sync](backlog/07-adaptive-reading-time-sync.md)
- [08-vim-graphic-selection](backlog/08-vim-graphic-selection.md)
- [09-personal-annotations-sync](backlog/09-personal-annotations-sync.md)
- [10-community-highlights-thoughts](backlog/10-community-highlights-thoughts.md)
- [11-chapter-search](backlog/11-chapter-search.md)
- [12-settings-cache-management](backlog/12-settings-cache-management.md)
- [13-release-acceptance](backlog/13-release-acceptance.md)
- [14-local-epub-reading](backlog/14-local-epub-reading.md)
- [15-homebrew-release](backlog/15-homebrew-release.md)

每个 milestone 独立验证和提交；不自动开始后续功能票据。

## 历史交付记录（此前重构）

- 源码和测试已按职责迁移，旧内部路径已替换；根CLI与四个操作脚本命令保留。
- 同步来源、回执识别和坐标匹配由 sync/policy.py 统一；模型与SQLite存储解耦。
- 上下文构建由 weread/write_context.py 统一，诊断回调只传脱敏结构。
- 完整回归243项通过；默认mypy覆盖93文件。最终规则收口后再次执行完整回归，243项全部通过（123秒）；109项协议/同步专项、78项入口及协议检查亦通过。
- Git提交因.git/index.lock写权限受限未完成，尚无本轮提交；用户本机 uv build 已成功；wheel 模块完整且与当前源码逐文件一致。
- 原五项缺陷与07–14新功能未实施。独立审查代理因用量限制失败，采用主代理自行复核，未声称完成独立复审。
