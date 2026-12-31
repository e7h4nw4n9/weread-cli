# Triage 标签映射

工程 skill 统一使用以下 5 个标准分诊角色，映射到本仓库票据中的 `Status:` 字符串：

| Skill 标准标签 | 本仓库标签 | 含义 |
| --- | --- | --- |
| `needs-triage` | `needs-triage` | 待维护者评估 |
| `needs-info` | `needs-info` | 等待补充信息 |
| `ready-for-agent` | `ready-for-agent` | 规格完备，可交由代理执行 |
| `ready-for-human` | `ready-for-human` | 需要人工处理 |
| `wontfix` | `wontfix` | 不予处理 |

当 skill 提及某一角色（例如“标记为代理可执行”）时，使用上表“本仓库标签”列对应的字符串。
