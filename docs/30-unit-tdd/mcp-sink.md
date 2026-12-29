# 外部 MCP 投影

外部模型工具用于找到、阅读及在已授权范围内使用信息。逐项核对能公开给工具的内容，不能把管理数据或诊断原件当成发现结果。部分读取会按相同业务授权按需生成派生内容；对外说明按实际效果表达。资料检索、实际内容访问、授权及体量限制仍由各自业务边界提供。

面向对话模型的运行时技能以真实客户端加载后可用为验收目标。针对具体咨询的其他交付流程不与 MCP 共享承诺。

`query` 用 `features` 选择 `lexical` 和 `semantic`，本地语义检索可用 `profile` 指定[向量配置](multilingual-search.md)，续页时保持相同选择。文本查询返回带 `score` 和 `reasons` 的 `results`，各特征错误在 `errors` 中报告。可继续查询指定 Source，并用空词法结果的覆盖信息判断索引是否齐备。只用精确 Block 条件时省略 `features`，继续按 ID 分页。

`limit` 是每页期望的结果数，范围为 `1..100`。本地文本结果按 64 KiB 的预览体积分批，至少保留首条完整命中，是否读完以游标为准。保持文本、特征和条件，将本地 `next_cursor` 传给 `cursor`。混合检索在两路完整排名上计算倒数排名融合（RRF）后分页，分数和名次跨页连续。数据或可用索引变化时排名可能变动，需要一致比较时从头重查。首屏默认展示每个词法目标的 8 条匹配，`matches_limit` 可调整预览数。要枚举某个目标的全部证据，用同样的词、仅 `lexical`、无筛选、`evidence_for` 设为目标 Block ID 发起新查询。每个命中 Block 单列，沿自己的游标继续。

词法查询可带 `source_scopes`。各来源单独按条数和字节预算分页。仅续查本地时省略来源。仅续查来源时传 `include_info_base=false`，保持原词、来源 Block 和选项，将每个 `source_results` 条目的 `next_cursor` 放入相应的 `source_scopes[].cursor`。检查每项的 `error`、`coverage` 和 `scope`，空页有游标时继续，读完也保留服务商可能漏检的 `partial` 声明。

`expand_entities` 按每个 Block 返回 `next_cursor`，续查时保持方向和关系内容条件，传入以实体引用为键的 `cursors`。`find_path` 可指定 `contents` 和 `max_explored_blocks`，命中探索预算时明确返回 `limit_reached`。`run_retrieval_program` 提供复合检索和图传导，`use-inkcre` Skill 指向工具帮助中的生成类型存根，用它编写脚本并读取命中理由。[Python 检索程序](retrieval-program.md)

## 扩展程序

扩展通过 `ExtensionBase.python_program()` 提供指南和函数声明。函数声明包含输入模型、输出类型、描述及写入标志。Core 依据当前 Peer 上运行的扩展和 Sink 授权创建绑定和帮助存根。只读工具只能调用读函数，PostgreSQL 以只读事务执行。写工具将脚本的全部调用放在一个事务中提交。宿主不识别重复提交，业务上的唯一性由扩展在各写入入口共用的规则中检查。除 `outcome_unknown` 外，返回的错误都表示没有保存。宿主函数的业务错误会终止脚本，诊断包含脚本行号。

`core.mcp-extension.v1` 只注册扩展脚本工具。它给一个指定的扩展传入授权块 ID 集合，扩展通过 `ExtensionBase.python_program_for_blocks(blocks)` 显式提供受限程序并检查业务对象归属。未实现此方法的扩展没有可调用的函数。该入口不会调用普通的 `python_program()`，也不绑定内置 Core 文件工具。管理方应只启用可信且实现了所需边界的扩展。配置热更新发生在 HTTP 认证后、脚本取得执行槽位前时，旧请求不会得到新配置的权限。

检索与扩展程序共用 Monty 进程池和宿主调用循环。扩展程序从空会话执行，每次调用的整体时限为 15 秒。读写脚本的数据库工作在取得 Monty 执行槽位后开始。
