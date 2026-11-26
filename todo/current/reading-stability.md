# 基础阅读稳定性与时长同步

本轮仅整理票据，未开始新增功能实现。

## 当前执行票据

- [01：启动与本地故障诊断收口](reading-stability/issues/01-startup-diagnostics.md)；阻塞于：无（可立即开始）。
- [02：目录与切章期间的云端位置恢复](reading-stability/issues/02-reader-lifecycle.md)；阻塞于：无（可立即开始）。
- [03：缺图占位与图片映射修复](reading-stability/issues/03-image-placeholders.md)；阻塞于：无（可立即开始）。
- [04：首尾页连续翻章](reading-stability/issues/04-continuous-chapters.md)；阻塞于：无（可立即开始）。
- [05：本地有效计时、持久化与 debug 显示](reading-stability/issues/05-local-reading-time.md)；阻塞于：03：缺图占位与图片映射修复。
- [06：当前在线时长上传](reading-stability/issues/06-online-reading-time.md)；阻塞于：05：本地有效计时、持久化与 debug 显示。
- [07：切章、离书和退出的三秒结算](reading-stability/issues/07-bounded-settlement.md)；阻塞于：02：目录与切章期间的云端位置恢复；04：首尾页连续翻章；06：当前在线时长上传。

推荐顺序01→07；01–04可立即开始。其他票据只在阻塞项完成后执行。

## 复核状态

| 范围 | 代码状态 | 自动验证 | 本机验收 | 提交 |
|---|---|---|---|---|
| 启动静默 | 已修改 | 相关测试通过 | 待确认 | 未提交 |
| 切章生命周期 | 局部修复 | 目录恢复缺口已复现 | 待确认 | 未提交 |
| 图片映射 | 普通可见alt已修复 | 隐藏alt失败已复现 | 待确认 | 未提交 |
| 日志 | 基础实现 | 运行时失败隔离缺口已复现 | 待确认 | 未提交 |
| 连续翻章、计时及上传 | 未实现 | 未验收 | 未验收 | 未提交 |

审计运行相关测试51项通过，不代表新增场景或全量回归通过。

## 历史对应

原07的当前在线计时由05–07承接，历史安全补传继续暂缓；O01由02承接。原文保留为历史来源，执行以本索引为准，避免重复实现。Homebrew发布设计15和其他独立优化继续暂缓。
