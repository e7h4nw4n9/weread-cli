# 空白字符定位

**状态：** deferred

**位置：** `src/weread_tui/rendering/layout_positions.py`

## 复现

样本 <p>甲 <em>乙</em> 丙</p> 的空白光标不在 PageSpan 区间内。

## 验收

每个可移动光标均可定位；停在空白处重排及重启保持原位置。

先建立失败回归，再修复；重构阶段不顺带实现。
