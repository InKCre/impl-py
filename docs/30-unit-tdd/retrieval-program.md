# Python 检索程序

共享[检索程序合同](../_shared/contracts/retrieval-program.md)定义参数、排序、证据和传播顺序。[本地场景测试](../../tests/retrieval_program/test_contract_cases.py)使用仓库内的测试夹具，覆盖 PostgreSQL 上的执行结果与读取前的程序校验。

## 执行与状态

Core 在读取前验证完整程序，拒绝未知字段、显式空值、非法引用和超出合同上限的输入。`feature.filters` 中的 `resolver` 与 `storage` 各用 `{"eq": 值}` 指定条件，`filter` 步骤直接接收非空 Resolver 字符串与正整数 Storage ID。特征和 Source 使用去掉首尾空白的查询文本。特征检索复用词法和语义投影，按名次融合。词法按读取目标排名并保留命中表示件的证据。每个条目保留全部种子与特征理由，图理由合计至多 8 条，先按贡献排序的传导理由，再按生成顺序的结构理由。特征未配置、Profile 不存在或索引不可用时返回 `unavailable`，其他执行错误返回 `failed`。错误明细使用通用说明。

图检索提供邻域、路径、结构扩展和传导。传导按层读取图，在内存累加分数与路径证据，可使用语义策略调整每条边的因子。`max_expansions` 统计已处理节点，包含无可用边的节点。传导和结构扩展都用 `max_edges` 限制读取，数据库对符合条件的边按关系 ID 排序，每个节点最多返回剩余预算加一条。探测到超额时保留已算出的结果，在当前节点之前停止并返回 `limit_reached`。相似度复用语义管理器的 Relation 投影有效性判断，包含端点版本。每次检查到缺失或过期的相似度时使用中性因子并计数。检索程序只读业务数据和索引，可以记录观测事件。

部署配置键为 `retrieval`，Schema 为 `core.retrieval.v1`，字段 `decision_model` 为本部署 AI 模型 ID 的十进制字符串。请求模型时，未配置、配置读取失败或任一节点退回规则都会返回 `rules_fallback`。已配置但无需调用时返回 `model`。Core 在有可用边时将前 16 条候选交给 AI 执行层，其余边仍计入分母。模型决策受传导的扩展预算与请求时限约束。只有程序结果和传导步骤包含 `deterministic`，采纳过模型判断时取 `false`。

## API 与工具

已授权的 Peer 可以调用 `POST /retrieval/programs`，请求体是 `{"program": {...}}`。成功执行返回程序状态、最终条目及所有步骤的摘要。配置了对外 HTTP 基址的 Peer 在能力快照中公告 `core.retrieval_program.v1` 及对应地址。程序参数错误返回 HTTP 422，验证明细的 `type` 为 `invalid_arguments`。字段和示例所需的结构见 [OpenAPI](../../contracts/http/openapi.json)。

MCP 与 Agent 都公开只读工具 `run_retrieval_program`。MCP `query` 校验原始工具参数，拒绝旧 `modes`，Source 搜索按请求顺序返回各来源的结果或错误。Agent 定义可在 `tools` 中选择程序工具，Agent Query 用程序里的理由和路径核对最终提交的实体引用。Agent `retrieve` 返回带原因的特征结果。原有邻域和路径工具仍用于结构型图检索。
