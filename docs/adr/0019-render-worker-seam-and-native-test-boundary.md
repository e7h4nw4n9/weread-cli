# 以 RenderWorker 接缝隔离原生排版并分层跨平台测试边界

## 背景

项目在图形阅读链路中通过受控长驻子进程调用 WeasyPrint、Pango 与 PDFium 执行分页与栅格化（详见 `0003-renderer-adapters.md`）。早期测试规范要求所有界面测试与**会话渲染缓存**测试均启动真实排版子进程，导致以下问题：

1. 全量单元测试在本地耗时约 5 分钟、在 GitHub Actions `macos-15` 上耗时 8–9.5 分钟，且超过七成界面测试重复承担原生子进程冷启动与 PDF 栅格化开销。
2. 界面状态机、键位交互、续读同步与**会话渲染缓存**策略本身不依赖 macOS 字体或 Pango 像素度量，却被迫锁死 macOS 运行环境，无法在通用 Linux CI 上快速给出静态检查与单测反馈。
3. 原生排版契约测试按用例逐个冷启动子进程，并包含过密参数网格与重复用例，放大了无增量价值的进程开销。

## 决策

1. **单一渲染接缝落于 `RenderWorker` 协议**：
   - 在原生排版执行器边界定义 `RenderWorker` 协议，收口 `pid`、`warm_up`、`request`、`cancel_directory`、`close` 五个公开成员与默认构造入口 `create_render_worker()`；
   - `RenderWorkerProcess` 作为唯一生产适配器保持线上零行为变化；`SessionRenderWorkspace`、`RenderSession`、`WereadApp`、`LibraryScreen`、`ReaderScreen` 与 `GraphicsScreen` 均通过可选注入参数支持显式传入 `RenderWorker` 或其工厂，不跳过缓存工作区与分页会话。
2. **确定性内存分页适配器承接默认界面与缓存策略测试**：
   - 测试层提供 `FakeRenderWorker`，严格通过与生产共享的结果校验契约，支持 `paginate`、`export_pdf`、`rasterize` 三动作、强制分页与按视口/字号/行距/**阅读字间距倍率**确定性计算 `PageSpan`、`cells`、**脚注标记**、章内与跨章**可交互注释**、缺图占位及精确像素尺寸 PNG 与占位 PDF；
   - `tests/ui/conftest.py` 全局自动夹具对未标记 `macos_native` 的界面用例默认启用内存适配器；**会话渲染缓存**策略测试（LRU 驱逐、指纹区分、章节失效、前台抢占、缺 PDF 恢复）同步切换至内存适配器，继续完整执行真实的缓存、锚点与离书销毁逻辑。
3. **保留精简原生排版契约与 3 条界面端到端冒烟**：
   - 项目注册单一 `macos_native` pytest 标记，用于标识真正依赖 macOS 原生字体、Pango/WeasyPrint/PDFium 排版子进程或 macOS 安装脚本的用例；
   - 界面测试保留 3 条标记为 `macos_native` 的真排版端到端冒烟（图文混排真实红像素与顺序、真实窗口缩放 PNG 尺寸同步、真实排版**可交互注释**角标坐标与弹窗），**会话渲染缓存**保留 1 条 `macos_native` 真实子进程集成冒烟；
   - 原生排版契约测试通过模块级共享长驻 `RenderWorkerProcess` 夹具复用单一原生子进程（仅自定义字体配置与进程取消/崩溃测试独立起进程），收敛重复参数网格并移除重复的**脚注标记**排版用例。
4. **为跨平台持续集成划分奠定标记边界**：
   - 后续持续集成基于单一 `macos_native` 标记拆分为 `ubuntu-latest` 快速跨平台门禁（静态检查、严格类型检查与 `pytest -m "not macos_native"`）与 `macos-15` 精简原生门禁（`pytest -m macos_native`），同时在发布工作流保留目标机全量兜底。

## 权衡与边界

- **捕获风险分工**：内存适配器负责毫秒级、跨平台捕获界面状态机、重排与**阅读锚点**恢复、**会话渲染缓存**策略、并发抢占与异常回滚缺陷；真实 Pango 字体度量、**原书排版样式规范化**与 PDFium 像素栅格化由原生排版契约测试与 3 条界面端到端冒烟持续守住。
- **线上零变更约束**：本决策不改动任何线上默认排版参数、字号/字距规则、**原始阅读缓存**或**会话渲染缓存**的磁盘生命周期硬边界；任何未显式注入的调用路径均继续使用 `RenderWorkerProcess`。
