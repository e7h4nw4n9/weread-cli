# Issue tracker：本地 Markdown

本仓库的规格书与票据以 Markdown 文件保存在 `.scratch/` 目录下。

## 目录与文件约定

- 每个特性独占一个目录：`.scratch/<feature-slug>/`
- 规格书路径：`.scratch/<feature-slug>/spec.md`
- 实施票据按一票一文件存放在 `.scratch/<feature-slug>/issues/<NN>-<slug>.md`，从 `01` 起按依赖顺序编号，不合并为单个总票据文件
- 跨票据验收复用的诊断/复现脚本统一共置于 `.scratch/<feature-slug>/`（如 `repro_*.py`），并在对应验收票据中写明相对路径，避免遗留在单次会话临时目录
- 分诊与执行状态记录在票据顶部的 `Status:` 行（角色标签见 `triage-labels.md`）
- 评论与补充记录追加在文件末尾的 `## Comments` 标题下

## 当 skill 要求“发布到 issue tracker”时

在 `.scratch/<feature-slug>/` 下创建对应文件（目录不存在则自动创建）。

## 当 skill 要求“读取相关票据”时

直接读取引用路径下的文件（用户通常会直接传入文件路径或票据编号）。

## Wayfinding 操作（供 `/wayfinder` 使用）

**地图（Map）** 为单个总览文件，每个决策票据对应一个**子文件**：

- **Map**：`.scratch/<effort>/map.md`（包含 Notes / Decisions-so-far / Fog）
- **子票据**：`.scratch/<effort>/issues/NN-<slug>.md`，从 `01` 编号；用 `Type:` 标注类型（`research`/`prototype`/`grilling`/`task`），用 `Status:` 标注状态（`claimed`/`resolved`）
- **阻塞关系**：在顶部用 `Blocked by: NN, NN` 声明；仅当所列文件全部为 `resolved` 时视为解除阻塞
- **前沿（Frontier）**：扫描 `.scratch/<effort>/issues/` 中开放、无阻塞且未认领的文件，按编号最小优先
- **认领（Claim）**：开工前将 `Status:` 改为 `claimed` 并保存
- **收口（Resolve）**：在末尾 `## Answer` 标题下写入结论，将 `Status:` 改为 `resolved`，并在 `map.md` 的 Decisions-so-far 追加一条上下文指针（摘要 + 链接）
