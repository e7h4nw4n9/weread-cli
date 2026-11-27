# 长章重复解析性能

**状态：** done

**位置：** `src/weread_tui/reading/source_positions.py`、`src/weread_tui/core/positions.py`、`src/weread_tui/sync/position_sync.py`

## 复现

每次光标移动保存位置时重新 prepare_document，百万字符 TXT 单次约 229ms。

## 实现

- 将 `SourceRun.source_spans` 转为不可变 `tuple`、`PreparedDocument.runs` 包装为只读 `MappingProxyType`，保证缓存复用安全。
- `prepare_document` 按 `(正文版本 revision, format_name)` 在内存中做有界 LRU（上限 16）复用，续读位置校验、图形书页初始化与 `PositionSync.record()` 保存本地阅读记录直接复用同一份源位置映射，不重复解析整章原文。

## 验收

- 已补充 `tests/reading/test_source_positions.py` 版本与格式复用、只读不可变性、有界淘汰及 `PositionSync.record()` / `GraphicsScreen` 零重复解析回归测试，**源偏移**、**阅读锚点**、UTF-16 同步偏移与**阅读更新时间**语义保持一致。
