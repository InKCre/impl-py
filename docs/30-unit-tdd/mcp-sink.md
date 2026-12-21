# 外部 MCP 投影

外部模型工具用于找到、阅读及在已授权范围内使用信息。逐项核对能公开给工具的内容，不能把管理数据或诊断原件当成发现结果。部分读取会按相同业务授权按需生成派生内容；对外说明按实际效果表达。资料检索、实际内容访问、授权及体量限制仍由各自业务边界提供。

面向对话模型的运行时技能以真实客户端加载后可用为验收目标。针对具体咨询的其他交付流程不与 MCP 共享承诺。

`query` 用 `features` 选择 `lexical` 和 `semantic`，文本查询返回带 `score` 和 `reasons` 的 `results`，各特征错误在 `errors` 中报告。可继续查询指定 Source，并用空词法结果的覆盖信息判断索引是否齐备。只用精确 Block 条件时省略 `features`，继续按 ID 分页。

`expand_entities` 与 `find_path` 读取图结构。`run_retrieval_program` 提供复合检索和图传导，`use-inkcre` Skill 指向工具帮助中的生成类型存根，用它编写脚本并读取命中理由。[Python 检索程序](retrieval-program.md)
