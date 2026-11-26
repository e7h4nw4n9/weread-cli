# 长章重复解析性能

**状态：** deferred

**位置：** `src/weread_tui/sync/position_sync.py`

## 复现

每次光标移动保存位置时重新prepare_document，百万字符TXT单次约229ms。

## 验收

按正文版本复用既有映射，单次移动不重新构建整章映射，源坐标及实际时间保持正确。

先建立失败回归，再修复；重构阶段不顺带实现。
