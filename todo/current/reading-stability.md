# 基础阅读稳定性与时长同步

七张票据均已在 `dev` 实现并集成，保留各自独立提交；状态为实现已验证、待本机验收，尚未标记完成。

## 当前执行票据

- [01：启动与本地故障诊断收口](reading-stability/issues/01-startup-diagnostics.md)；阻塞于：无（可立即开始）。
- [02：目录与切章期间的云端位置恢复](reading-stability/issues/02-reader-lifecycle.md)；阻塞于：无（可立即开始）。
- [03：缺图占位与图片映射修复](reading-stability/issues/03-image-placeholders.md)；阻塞于：无（可立即开始）。
- [04：首尾页连续翻章](reading-stability/issues/04-continuous-chapters.md)；阻塞于：无（可立即开始）。
- [05：本地有效计时、持久化与 debug 显示](reading-stability/issues/05-local-reading-time.md)；阻塞于：03：缺图占位与图片映射修复。
- [06：当前在线时长上传](reading-stability/issues/06-online-reading-time.md)；阻塞于：05：本地有效计时、持久化与 debug 显示。
- [07：切章、离书和退出的三秒结算](reading-stability/issues/07-bounded-settlement.md)；阻塞于：02：目录与切章期间的云端位置恢复；04：首尾页连续翻章；06：当前在线时长上传。

原始依赖保留供追踪；本轮已完成全部实现集成，不自动开始其他票据。

## 验证与验收

- 全量回归：357项通过（216.81秒）。
- 类型检查：125文件通过；离线sdist/wheel构建通过。
- 双轴审查：阻断项已修复并复查收口，保留一项非阻断职责耦合建议。
- 七张均待本机验收，06/07另需本人账号真实时长核对；01先前缺口已补齐并通过诊断专项及全量回归。

[详细验证与审查](reading-stability/verification.md) · [本机验收步骤](reading-stability/acceptance.md)

| 票据 | 独立实现提交 | 集成状态 | 本机验收 |
|---|---|---|---|
| 01 | `f873b44` | 已集成并自动验证 | 待验收 |
| 02 | `7e2e857` | 已集成并自动验证 | 待验收 |
| 03 | `d5fcb26` | 已集成并自动验证 | 待验收 |
| 04 | `fb44202` | 已集成并自动验证 | 待验收 |
| 05 | `dbb1acf` | 已集成并自动验证 | 待验收 |
| 06 | `ff94bd5` | 已集成并自动验证 | 待验收 |
| 07 | `1006548` | 已集成并自动验证 | 待验收 |

## 历史对应

原07的当前在线计时由05–07承接，历史安全补传继续暂缓；O01由02承接。原文保留为历史来源，执行以本索引为准，避免重复实现。Homebrew发布设计15和其他独立优化继续暂缓。
