# Python 检索程序

共享[检索程序合同](../_shared/contracts/retrieval-program.md)定义参数、排序、证据和传播顺序。[语料测试](../../tests/retrieval_program/test_corpus.py)按共享语料的顺序在 PostgreSQL 建图，覆盖合法和非法程序。

## 执行与状态

Core 在读取前验证完整程序。`feature.filters` 中的 `resolver` 与 `storage` 各用 `{"eq": 值}` 指定条件，`filter` 步骤直接接收 Resolver 字符串与 Storage 整数。词法和语义沿用各自的检索管理器和已有投影，并按名次融合。词法理由保留命中 Block、命中类别和片段，语义理由保留余弦分数和 Profile。步骤保留单路失败，全部所选特征失败时标记该步为 `failed`。

传导按层读取图，在内存累加分数与路径证据。请求预算按已处理节点计数，有出边和无出边的节点都计入。相似度复用语义管理器的 Relation 投影有效性判断，包含端点版本。缺失、过期或暂时无法计算的相似度按中性因子处理，并记录次数。执行程序不维护索引，不写入派生权重。

部署配置键为 `retrieval`，Schema 为 `core.retrieval.v1`，字段 `decision_model` 为本部署 AI 模型 ID 的十进制字符串。空字符串表示未配置。Core 通过 AI 执行层请求具名的结构化工具输出，校验权重、候选成员资格和停止标记。只有在处理有可用边的节点时才调用模型或记录回退。任一节点使用回退规则时步骤记为 `rules_fallback`。只要至少一个模型判断有效，步骤与程序即记为非确定性。模型调用次数只统计实际发起的调用。

## API 与工具

已授权的 Peer 可以调用 `POST /retrieval/programs`，请求体是 `{"program": {...}}`。成功执行返回程序状态、最终条目及所有步骤的摘要。配置了对外 HTTP 基址的 Peer 在能力快照中公告 `core.retrieval_program.v1` 及对应地址。程序参数错误返回 HTTP 422，验证明细的 `type` 为 `invalid_arguments`。字段和示例所需的结构见 [OpenAPI](../../contracts/http/openapi.json)。

MCP 与 Agent 都公开只读工具 `run_retrieval_program`。Agent 定义可在 `tools` 中选择该工具，Agent Query 用程序里的理由和路径核对最终提交的实体引用。Agent `retrieve` 返回带原因的特征结果。原有邻域和路径工具仍用于结构型图检索。
