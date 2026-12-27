# 外部 MCP 投影

外部模型工具用于找到、阅读及在已授权范围内使用信息。逐项核对能公开给工具的内容，不能把管理数据或诊断原件当成发现结果。部分读取会按相同业务授权按需生成派生内容；对外说明按实际效果表达。资料检索、实际内容访问、授权及体量限制仍由各自业务边界提供。

面向对话模型的运行时技能以真实客户端加载后可用为验收目标。针对具体咨询的其他交付流程不与 MCP 共享承诺。

`query` 用 `features` 选择 `lexical` 和 `semantic`，文本查询返回带 `score` 和 `reasons` 的 `results`，各特征错误在 `errors` 中报告。可继续查询指定 Source，并用空词法结果的覆盖信息判断索引是否齐备。只用精确 Block 条件时省略 `features`，继续按 ID 分页。

词法查询带 `source_scopes` 时，本地结果遵循 `limit`（最多 50 条），每个来源各自最多返回 `min(limit, 20)` 条。`include_info_base=false` 仅查询来源。逐个检查 `source_results` 的 `error`、`coverage` 和 `scope`，本地查询成功不代表所有来源都已覆盖。

`expand_entities` 与 `find_path` 读取图结构。`run_retrieval_program` 提供复合检索和图传导，`use-inkcre` Skill 指向工具帮助中的生成类型存根，用它编写脚本并读取命中理由。[Python 检索程序](retrieval-program.md)

## 扩展程序

扩展通过 `ExtensionBase.python_program()` 提供指南和函数声明。函数声明包含输入模型、输出类型、描述及写入标志。Core 依据当前 Peer 上运行的扩展和 Sink 授权创建绑定和帮助存根。只读工具只能调用读函数，PostgreSQL 以只读事务执行。写工具将脚本的全部调用放在一个事务中提交。宿主不识别重复提交，业务上的唯一性由扩展在各写入入口共用的规则中检查。除 `outcome_unknown` 外，返回的错误都表示没有保存。宿主函数的业务错误会终止脚本，诊断包含脚本行号。

检索与扩展程序共用 Monty 进程池和宿主调用循环。扩展程序从空会话执行，每次调用的整体时限为 15 秒。读写脚本的数据库工作在取得 Monty 执行槽位后开始。
