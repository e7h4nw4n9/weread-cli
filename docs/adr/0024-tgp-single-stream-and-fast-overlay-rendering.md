# 0024: TGP 单流串行化、共享覆层双缓冲生命周期与高速热路径渲染

## 背景

在实现**光标定位态**与**可视选区**（见 ADR 0023）后，高频光标跳转场景在真实终端（Ghostty / Kitty）中偶发随机位置高饱和彩色光斑与整页闪烁。经真实 macOS PTY 抓包与逐字节解析（完整诊断数据见 [terminal-graphics-overlay-rendering.md](../research/terminal-graphics-overlay-rendering.md)），确认了三类问题：

1. `textual-image==0.13.2` 主线程直写 `sys.__stdout__` 与 Textual `WriterThread` 后台写 `sys.__stderr__` 并发竞争同一 TTY，导致 UTF-8 占位符、组合变音符与 SGR/APC 序列被劈断，表现为随机彩色光斑；
2. 仅在覆层侧使用 `call_after_refresh` 延迟清理旧图，仍无法阻止主线程直写 `sys.__stdout__` 的 `a=d` 抢跑在 `WriterThread` 写出替换帧 `SYNC_END` 之前，表现为整页瞬时闪空；
3. 单帧热路径约 ~26.2 ms（`PixelData.scaled()` 1:1 冗余 resize ~18.5 ms + 全页行号图层合成 ~3.67 ms + 每次 `refresh(layout=True)` 全屏重排 + 连按无合批），既拖慢响应又放大竞态窗口。

## 决策

1. **TGP 单流 FIFO 串行化与零冗余缩放适配（集中隔离于 `terminal/terminal.py`）**：
   - 新增 `patch_tgp_transport()`：替换 `textual_image.renderable.tgp._send_tgp_message`。当存在活跃非 headless Textual 应用且其驱动已启动 `_writer_thread` 时，经 `prepare_terminal_sequence` 处理后统一写入 `driver.write(sequence)`，使全部 `a=t`、`a=p`、`SYNC_START`、`U+10EEEE`、`SYNC_END` 与延迟 `a=d` 共享同一 `WriterThread` FIFO 队列，物理上消除双 FD 并发撕裂与 `a=d` 抢跑；启动期探测及 headless 测试安全回退 `sys.__stdout__`。
   - 新增 `patch_pixeldata_fast_path()`：当 `PixelData.scaled(width, height)` 目标尺寸与源图 1:1 相等时直接返回 `self`，并将 `PixelData.to_base64()` 的 PNG 压缩等级对齐为 `compress_level=1`。
   - 新增幂等总入口 `patch_graphics_runtime()`，在 `terminal.py` 模块导入及 `startup.py` `initialize_graphics()` 中统一调用。
2. **提取共享无闪烁覆层生命周期组件（`ui/overlay_lifecycle.py`）**：
   - 抽离 `StaleSlotResources`、`detach_slot_renderable`、`DeferredSlotCleaner` 与 `update_slot_image`，供 `SelectionOverlay` 与 `AnnotationOverlay` 共同复用，消除两套覆层重复逻辑与注释选取开关时的抢跑闪屏。
   - 在 `DeferredSlotCleaner.defer_or_release()` 中，先对已挂载槽位同步执行 `_check_refresh()` 将挂起的 `Update`/`Layout` 消息推入 `Screen` 队列，再向同一 `Screen` 注册 `call_after_refresh`，从消息泵顺序上保证旧图 `a=d` 严格晚于替换帧或隐藏帧渲染完成。
   - `update_slot_image()` 在非 Sixel 且槽位可见、几何属性与位图尺寸均未变时，跳过 `slot.image = bitmap` 触发的 `refresh(layout=True)` 全屏重排，直接更新 `slot._image` 并调用 `slot.refresh(layout=False)`。
   - `ContinuousPages.release_images()` 与 `on_unmount()` 对两套覆层统一调用 `clear(immediate=True)`，确保卸载/离书时零挂起回调与零显存泄漏。
3. **行号留白窄条带缓存与连按帧周期合批**：
   - `SelectionOverlay` 将行号绘制改造为仅分配左侧留白宽度的窄 RGBA 条带（`_render_line_number_strip`），按页/行集/当前行/前景色/字号/页高缓存至多 2 页，横向移动直接命中缓存；换页、换行或 `clear()` 时同步 `.close()` 释放旧条带。
   - `GraphicsScreen` 在光标/选区按键处理中通过 `_schedule_selection_paint()` / `call_later(_flush_selection_paint)` 对同一事件循环批次内的连按移动合批，退出、进入或复制时立即取消挂起标志，防止退出后滞后回绘。
4. **真实 macOS PTY 线级回归测试**：
   - 在 `tests/terminal/test_terminal.py` 中新增真实 PTY 集成回归测试，驱动真实 `SelectionOverlay` + `TGPImage` + `LinuxDriver` 在读端背压下高频跳转，逐字节校验主端流并断言 `BROKEN_UTF8`、`CSI_INTERRUPTED_BY_ESC`、`APC_INTERRUPTED_BY_ESC`、`APC_INSIDE_SYNC_FRAME`、`SPLIT_PLACEHOLDER_CLUSTER`、`PREMATURE_DELETE_*` 全部为 0。

## 权衡与边界

- **采用路线 A（单流 + 高速双缓冲）而非现阶段引入 `t=s`/`t=t` 或 `a=f`/`P,Q`**：路线 A 保持 100% 标准 Kitty Unicode Placeholder 与 tmux 透传兼容，不引入宿主机临时文件/共享内存清理风险或终端版本差异，单帧耗时已降至 ~4–5 ms，足以满足流畅跟手交互。若未来在超宽 4K 双页极限场景仍需进一步压榨传输带宽，可在 `terminal.py` 适配层内部渐进演进至路线 B（如本机 `t=t`/`t=s` 或局部脏矩形更新），不影响上层覆层接口。
- **Sixel 协议兼容性**：Sixel 控件保留完整 `slot.image = bitmap` 与 `composite_sixel_edges` 路径，同时自动共享上层行号窄条带缓存与按键合批优化，不重写 Sixel 控件。
- **第三方适配边界**：对 `textual-image==0.13.2` 的全部私有方法补丁严格集中在 `src/weread_cli/terminal/terminal.py`，升级依赖版本时只需审查该单一模块。
