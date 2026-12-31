# 终端图形覆层渲染：双 FD 字节流撕裂、异步刷帧竞态与高性能双缓冲调研

## 1. 问题背景

图形阅读页在**光标定位态**与**可视选区**模式下高频跳转（如长按 `j`/`k`/`w`/`e`/`}` 或双页反复按 `Tab`）时，在 Ghostty / Kitty 等支持 Kitty Terminal Graphics Protocol（TGP）的终端上偶发两类视觉故障：

1. **不定位置的高饱和彩色光斑/乱码**：随机出现在书页任意 `(row, col)`；
2. **整页瞬时闪烁**：光标或选区更新瞬间整张覆层图像闪白/闪空一帧。

## 2. 真实 macOS PTY 抓包根因实证

通过在真实 macOS PTY 上将 `sys.__stdin__`、`sys.__stdout__`、`sys.__stderr__` 绑定至同一 PTY slave，驱动真实 `SelectionOverlay` + `TGPImage` + Textual `LinuxDriver` 在读端轻背压下执行高频跳转，并逐字节解析主端原始字节流，实证了两项独立根因：

### 2.1 根因一：双 FD 跨线程并发写同一 TTY 导致字节流撕裂（随机彩色光斑根因）

- `textual-image==0.13.2`（`textual_image/renderable/tgp.py`）在主线程将全部 Kitty TGP 控制序列（`a=t` 4KB 分片、`a=p`、`a=d`）直接同步写入 `sys.__stdout__` 并 `flush()`；
- Textual `LinuxDriver` 通过独立后台线程 `WriterThread` 将同步更新帧（`\x1b[?2026h` + 30–60KB `U+10EEEE` Unicode 占位符网格 + `\x1b[?2026l`）异步写入 `sys.__stderr__`；
- 两条文件描述符指向同一 TTY，内核行规程/PTY 缓冲在背压下发生交错写入，主线程的 `a=d` 或下一帧 `a=t` 分片强行切入 `WriterThread` 正在写出的字节流中间，触发以下线级异常：
  - `BROKEN_UTF8`：劈断 4 字节 `U+10EEEE`（`f4 8e | bb ae`）或 3 字节行/列/MSB 组合变音符（`ea 9b | b0`）；
  - `CSI_INTERRUPTED_BY_ESC` / `APC_INTERRUPTED_BY_ESC`：未闭合的 SGR `\x1b[38;2;R;G;Bm` 或 TGP APC 序列被另一路 `ESC` 截断；
  - `APC_INSIDE_SYNC_FRAME`：TGP APC 控制序列落入 `\x1b[?2026h ... \x1b[?2026l` 同步帧内部；
  - `SPLIT_PLACEHOLDER_CLUSTER`：占位符与其 3 个组合变音符被拆散。
- 由于 Kitty Unicode 占位符通过随机 24-bit 前景色 `rgb(R,G,B)` 编码 `image_id` 低 24 位，被撕裂的字符与孤立变音符在终端以该随机高饱和前景色渲染，表现为随机位置彩色光斑。

### 2.2 根因二：`call_after_refresh` 与 `WriterThread` 异步排空竞态（整页闪烁根因）

- 即使在覆层侧通过 `call_after_refresh` 延迟释放旧图，Textual 的 `call_after_refresh` 仅保证替换帧已**入队** `WriterThread._queue`，并不保证已写出 TTY；
- 若清理逻辑仍在主线程直写 `sys.__stdout__`，`a=d,d=I,i=<old_id>,q=2` 仍会抢跑在 `WriterThread` 写完替换帧 `SYNC_END` 之前到达终端，触发 `PREMATURE_DELETE_VISIBLE_IMAGE`，导致终端立即擦除屏幕当前仍显示的旧图；
- 此外，当槽位采用 `refresh(layout=False)` 局部重绘时，若未先同步执行 `slot._check_refresh()` 将 `messages.Update(slot)` 推入 `Screen` 队列，直接调用 `slot.call_after_refresh` 会因 `InvokeLater` 优先于 `Widget._on_idle` 导致清理回调提前触发。

### 2.3 对照假设证伪表

| 假设编号 | 假设内容 | 实证结果 | 依据 |
| --- | --- | --- | --- |
| H1 | 主线程 `sys.__stdout__` 与 `WriterThread` `sys.__stderr__` 双 FD 并发写同一 TTY 撕裂字节流 | **证实（彩色光斑主因）** | 真实 PTY 抓包复现 `BROKEN_UTF8`、`CSI_INTERRUPTED_BY_ESC`、`APC_INSIDE_SYNC_FRAME`、`SPLIT_PLACEHOLDER_CLUSTER`；全量路由至 `WriterThread` 后全部归零 |
| H2 | `call_after_refresh` 后主线程直写 `a=d` 抢跑在 `WriterThread` 写出替换帧之前 | **证实（整页闪烁主因）** | 真实 PTY 抓包复现 `PREMATURE_DELETE_VISIBLE_IMAGE`；单流 FIFO 串行化 + `slot._check_refresh()` 先行入队后归零 |
| H3 | 磁盘 PNG 被覆盖或底图 Alpha 损坏导致光斑 | **证伪** | 覆层仅操作内存副本，从不改写磁盘缓存 PNG，且合成位图单元测试像素校验完全一致 |
| H4 | Ghostty 有界图像存储淘汰导致闪空 | **已排除（既有缺陷已修）** | `patch_tgp_cleanup()` 已修正为标准 `a=d,d=I,i=<id>,q=2`，有界显存回归测试确认零泄漏 |
| H5 | 单帧 PIL/编码耗时过长放大竞态窗口并拖慢连按 | **证实（重要放大器）** | 基线实测单帧约 ~26.2 ms，其中 `PixelData.scaled()` 无条件 resize 占 ~18.5 ms，全页行号合成占 ~3.67 ms |

## 3. 覆层热路径耗时基线（本机实测）

针对典型单页位图（`1200×1600 → 800×880`），优化前单帧耗时约 **~26.2 ms**，主要热点如下：

1. **`textual-image` `PixelData.scaled()` 无条件缩放与双拷贝（~18.5 ms/帧）**：即便源图与目标像素 1:1 相等，仍无条件执行 `Image.resize()` 与整图拷贝；
2. **`_draw_line_numbers()` 全页 RGBA 图层分配与全页 `alpha_composite`（~3.67 ms/帧）**：横向移动同行字符时行号完全未变仍每帧重绘整页尺寸图层；
3. **`slot.image = bitmap` 强制 `refresh(layout=True)`**：同几何尺寸下每次光标移动都触发全屏布局重排；
4. **`on_key` 无帧周期合批**：长按连发按键时单帧内重复执行多次 PIL 合成与图像替换。

## 4. 终端图形协议传输与更新策略对比矩阵

结合 Kitty Graphics Protocol 官方规范及 Ghostty（1.3.x / 1.4.0）、WezTerm、tmux 透传行为，对可选渲染演进路线评估如下：

| 方案 | 协议原语 | Kitty 官方规范 | Ghostty（1.3.x / 1.4.0） | WezTerm | tmux 透传 | 适用结论 |
| --- | --- | --- | --- | --- | --- | --- |
| **路线 A（本期采用）**：单流 FIFO + 双缓冲 `U=1` + 零冗余缩放 + 留白行号缓存 + 连按合批 | `a=t`（PNG `compress_level=1`）+ `a=p,U=1` + 帧后 `a=d,d=I,i=<old_id>,q=2` | 完整标准支持 | 1.3.x 与 1.4.0 均完整支持 `U=1` 与 `d=I,i=<id>` 显存释放 | 支持标准 TGP 传输/放置与删除（Unicode Placeholder 随版本演进） | 完整兼容（沿用 `prepare_terminal_sequence`） | **当前最优**：彻底消除撕裂与闪烁，单帧降至 ~4–5 ms |
| 同 ID 原地覆盖 | 复用同一 `i=<id>` 重传 `a=t` | 规范允许覆盖，但跨分片传输未完成前存在状态切换窗口 | 1.3.x/1.4.0 下覆盖期间无双缓冲隔离 | 行为依赖单帧完整性 | 依赖透传缓冲分片合并 | 相比双缓冲 `U=1` 无原子切换优势，不采用 |
| 局部脏矩形帧更新 | `a=f` 动画帧 / `P,Q` 局部合成 | 完整规范定义，需维护显存帧与合成状态机 | 1.3.x 动画/局部合成支持不完整，1.4.0 仍有实现差异风险 | 对 `a=f` / `P,Q` 动画帧合成支持不完整 | 较脆弱，状态失步难恢复 | 本期不引入，仅作为未来极限优化备选 |
| 本地共享内存 / 临时文件传输 | `t=s` / `t=t` | 仅限本机同宿主机；需客户端遵循临时文件前缀/清理约定 | 1.3.x/1.4.0 均支持本机 `t=t`/`t=s`，但不适用于 SSH 远程会话 | 支持 `t=t`/`t=s`，同样仅限本机 | 跨远程/容器复用器受限 | 本期不引入，留作路线 B 渐进演进边界 |
| Sixel 协议 | DCS Sixel 序列 | 不适用（Kitty 主协议为 TGP） | 兼容（非首选） | 原生支持 Sixel | 支持透传 | 保持既有 Sixel 路径兼容，共享上层行号条带缓存与按键合批 |
