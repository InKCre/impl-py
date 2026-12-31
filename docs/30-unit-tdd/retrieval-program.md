# Python 检索程序

`POST /retrieval/programs` 与 MCP、Agent 的 `run_retrieval_program` 接收
`{script, session?}`。脚本在 Monty 中使用预加载的 `retrieval` API。以
[生成的类型存根](../../inkcre_core/business/retrieval_program/retrieval.pyi) 为准，
HTTP 的 `GET /retrieval/programs/help` 和工具帮助提供同一份文本。Peer 能力公告为
`core.retrieval_program.v4`。HTTP 请求和响应见 [OpenAPI](../../contracts/http/openapi.json)。

Monty 在任何脚本表达式求值前用存根完成类型检查。诊断中的行号和列号从 1 开始。
预检返回多条错误时，`line` 和 `column` 指向第一处，其余位置在 `message` 中。
运行时出错时，位置指向本轮脚本中的调用或表达式。
Query 是不可变的检索描述。每次调用 `fetch(query)` 都重新执行并返回当时的 Hit 列表。
列表可作为会话变量保存；需要新结果时再次调用 `fetch`。Hit 的 `text()` 和
`edges()` 每次读取当前数据。
脚本末表达式是 Query 时自动执行一次，是 Hit 列表（包括空列表）时返回 `items`，
其余 JSON 值返回 `value`。末行写 `1, 2` 或 `(1, 2)` 都会得到数组 `[1, 2]`。
Graph 和 Feature 的独立 API 延续
`found`、`not_found`、`limit_reached` 和 `failed` 四种状态。脚本将耗尽的
执行预算呈现为 `kind=limit`，按 `top(n)` 选前 n 条属于正常排序。

按[检索架构](../_shared/20-product-tdd/retrieval-architecture.md)，混合检索由脚本组合特征检索和图检索。词法、向量、媒体相似度都属于特征。`features(...)` 与 HTTP 的 `POST /retrieval/features`、MCP 的 `query` 共用特征检索。脚本可直接引用库内块，按时间和选区定位，按 Resolver 和 Storage 筛选。见[媒体特征和跨模态示例](media-retrieval.md)。本次预加载模块的版本变更，旧快照会返回 `session_expired`，重新执行脚本即可建立新会话。

## 候选与特征融合

`features(...)` 每页默认 20 项，支持 1–100 项。条件扫描
`scan` 每页默认 100 项，投影检索 `Index.search` 每页默认 20 项，两者支持 1–500 项。
使用从零开始的 `offset` 逐页读取，返回条数不足一页时结束。每页按当前数据重新计算。
一轮最多输出 100 项，更长的候选列表可在脚本内处理或保存后分批输出。
`top(n)` 按分数截取已有结果的前 n 项，底层仍按查询指定的候选数量执行。

`features(["lexical", "semantic"], query="部署", limit=20, offset=20)` 在完整词法和语义排名上融合，再读第 21–40 名。
某一路不可用时沿用可用排名，并在 `diagnostics[].feature_error` 中给出失败特征和原因。
使用二元 `|` 可组合两个自选的候选集，组合后保留所有不同的实体。

词法先把匹配表示件归到读取目标，再按目标的最佳证据排序。每个目标默认预览
8 条证据，`matches_limit` 可设为 1–100。需要读完单个目标时，用
`features(["lexical"], query="部署", evidence_for=123, offset=0)` 逐页读取该目标的匹配 Block。SQL 统计全部匹配，并在 LATERAL 子查询内依证据等级、
词项分数和 Block ID 取前若干条，再读取正文和标题。词法理由给出 `matches_total`、`matches_shown` 和
「共 N 条，显示 M 条」。要逐块查找，指定 `target="block"`。查询向量时可用 `entity_types` 限定实体类型，并用 `min_score` 在特征融合前筛选余弦分数。

RRF 默认 `k=60`，每一路第 i 名贡献 `1/(60+i)`。脚本的二元 `|`
分别对左右两路排名。融合把相同实体合并，并去掉完全相同的理由。
种子、特征和脚本理由全部保留。图理由先按贡献降序、路径长度
升序、关系 ID 序列排序传导理由，再接结构扩展理由。条目按分数降序、实体类型
及数字 ID 排序。

## 图传导与结构导航

基础图 API 提供结构扩展、邻域、路径和传导。脚本的 `expand` 和
`propagate` 按排名接受 `limit`（1–100）和 `offset`，默认返回前 100 项。`expand` 扩展一跳，方向与 `Hit.edges`
相同，可选 `"out"`（默认）、`"in"` 或 `"both"`。`propagate` 沿出边执行，
默认深度 1、衰减系数 0.8。

例如，从一组笔记找到它们引用的资料，再查找替代这些资料的候选条目。

```python
sources = notes.expand(Relation.content == "cites")
sources.expand(Relation.content == "supersedes", direction="in")
```

每次扩展使用全部输入种子并去重。多跳查询中间步骤也应按需指定分页，或使用
`paths` 在图中匹配完整路径。若单个 Block 邻域超过本轮预算，用
`page = hit.edge_page(limit=100)` 并在后续轮次传回 `cursor=page.next_cursor`。
保留方向和关系条件，空页也要检查游标。以页为末表达式时 `value` 包含
`edges` 和 `next_cursor`。长文本可用 `hit.text(offset=0, length=8192)` 按字符
分段读取，返回少于请求长度时结束。单次读取仍受 32 KiB 的 UTF-8 体积约束。

### 从一个 Block 查找完整路径

新建会话可按 1 到 8 步的方向和关系内容精确匹配。例如从备忘录逆向查找派生来源，
再沿任一方向查找引用关系。

```python
memo = fetch(scan(Block.resolver == "memos"))[0]
saved = memo.paths([("in", "derived_from"), ("both", "cites")])
saved
```

每次调用读取一个新快照，排除自环，允许重复经过节点和关系。按关系 ID 序列的
字典序为每个终点保留第一条路径，再按该顺序分页。默认取 3 个终点，可指定
`limit`（1 到 100）和 `offset`（0 到 2,000）。每页重算，跨页时图可能变化。
每步对相同节点只展开一次，每条匹配的邻接记录消耗一份本轮共享的 2,000 条边预算。
即使只要一个终点，超预算也返回 `graph_edges` 错误。起点已删除时返回运行错误。
较长的关系内容仍可能触发脚本内存或输出限制，可减小每页的终点数。

在脚本内用 `saved.paths[0].steps()` 按需取出第一条路径的步骤，无需重查。
以 `saved` 或 `saved.paths[0]` 结束脚本，结果写入 `value`。页包含
`total_endpoints`、`offset`、`has_more` 和 `paths`。每条路径从 `start` 出发，
`steps` 逐步给出关系引用、实际方向、关系内容和下一个 Block 引用。
`walk_count` 是到该终点的匹配关系序列数，用十进制字符串表示。平行边分别计数，
多条路线可能共用同一个来源。会话中保存的路径记录查询当时的结果，图更新后
不会自动刷新。脚本能构造任意 JSON，引用前需另行核实。

### 图传导规则

1. 按命中顺序取种子，Relation 依次展开为起点和终点。去重后的第 i 个种子
   初始激活为 `1/i`。
2. 选择方向与关系条件匹配的边，排除自环和规则权重小于等于零的边。
   平行边单独计数，`n_u` 是节点 u 的可用边数。
3. 按层同步推进。每层按 Block ID 升序处理上一层增量大于 `min_activation`
   的节点，每个节点的边按关系 ID 升序参与累加。每边传递
   `delta(u) * decay * w * f / n_u`，`w` 是关系规则权重，缺省为 1。
   总激活为各层增量之和。
4. 默认最多处理 200 个节点、读取 2,000 条边、推进 3 层。
   可在 `propagate` 设置 `max_expansions`（1–1,000）。仅有工作尚未完成才报告超限。
   无可用边的已处理节点也计扩展次数。数据库按剩余边预算读取并多取一条探测
   超额。遇到无法完整展开的节点，在该节点之前停止，保留已经完成的结果。
   脚本的显式边读取、扩展和传导共用一轮的边读取预算。相等和 `in_` 条件
   进入 SQL，其余关系条件在预算内读取后筛选，分母使用筛选后的边数。
5. 结果只保留高于激活阈值的节点。基础 API 可选择带回种子，脚本默认排除。
   每个有传导贡献的节点取单路径贡献最大的解释。路径贡献相差至多
   `1e-15` 时先选较短路径，再按关系 ID 序列比较。
6. 自定义 `conduct(edge)` 在 Monty 中对当前层的边计算 0–1 因子，宿主将
   因子交给同一个按层传导实现。因子为 0 的边仍计入分母。

### 语义传导和显式判断

Python 使用 `propagate(options, seeds, strategy=SemanticPropagation(query, profile=profile))`，按关系与查询的语义相似度调整强度。需要比较关系时才嵌入查询。使用指定或默认 Profile 读取当前关系投影，因子为 `(1 + cos(query, relation embedding)) / 2`。投影缺失、过期（包括端点更新）或不可用时使用因子 1，每次经过这种边会累加 `similarity_missing`。纯结构传导省略 `strategy`。

判断模型在部署配置 `retrieval` 的 `decision_model` 指定，值为模型 ID 的十进制字符串，配置类型 `core.retrieval.v1`。两种入口共用逐项选择。模型须按输入顺序为每项返回一个允许的选项。

- 基础图检索不依赖脚本。`await SemanticPropagation.create(query, similarity=True, profile=None, use_model=True)` 会对每个有可用边的扩展节点，提交查询、该节点和邻居的 ID 与标签，以及关系、方向和内容。模型按边选择 `skip`、`weak`、`follow`，传导因子分别为 0、0.5、1。全部跳过会停止该节点，部分跳过不改变分母。启用相似度时两种因子相乘。没有模型或判断失败时按规则继续，`decision` 为 `rules_fallback`。没有启用判断时为 `rules`，启用且未降级时为 `model`。采纳过模型回答的查询会将 `deterministic` 置为 false。
- 脚本的 `judge` 对明确给出的一组候选调用一次，按自定义选项提问。每项从 `offset`（默认 0）起读至多 4,000 个字符，文字会发送给配置的模型。缺少模型、调用失败或输出无效会使本轮报错。模型调用受脚本总时限约束。

例如，先找迁移记录，再让模型判断第一条记录的引用是否值得追读。没有候选时不会发起模型调用。

```python
origin = fetch(features(["lexical"], query="迁移").top(1))
targets = [e.target for item in origin for e in item.edges(via=Relation.content == "cites")]
verdicts = judge("这份材料是否记录了最终采用的升级方式？", targets, ["是", "否"])
keep = [t.entity for t, v in zip(targets, verdicts) if v == "是"]

def allow(edge):
    return 0.5 if edge.target.entity in keep else 0.0

hits(origin).propagate(depth=1, decay=0.5, via=Relation.content == "cites", conduct=allow)
```

## 执行生命周期

每个 Web 进程首次接到脚本时创建 Monty 池，默认最多 2 个 worker，由
`INKCRE_RETRIEVAL_MAX_PROCESSES` 配置。进程关停时关闭池。容器用虚拟环境内
的绝对路径定位 Monty。执行限额包括 8 MiB VM 堆、2 秒 feed、0.5 秒 turn、
4 秒 worker 请求及 15 秒整体请求。整体时限覆盖等候 worker、查询、模型
和持久化。每轮最大 100 个输出条目、256 KiB JSON 和 2 MiB 快照。超限错误
包含 `limit` 字段标记触发的预算。

程序宿主读取资料、关系与现有索引。每条只读语句按需从连接池借出 AUTOCOMMIT
连接，执行完立即归还，不在整个脚本期间占用连接，等待模型时也不持有连接。
融合独立的词法和语义查询时，两条分支并行读取，随后按表达式顺序融合。语义查询一次读取 Profile、模型和提供者，
另用一次查询合并两类向量排名。

词法和语义投影在脚本中以短句柄表示，生命周期跟随引用它的 Index。宿主保存词法文档、float32 语义向量与
实体引用。每个会话最多保存 12 MiB 原始语义向量和 2 MiB 词法文档文本。投影与快照保存在
`inkcre_internal.retrieval_program_sessions` 的同一行。每轮结束时只保留快照中仍可达的句柄对应的投影，
其余释放；只有仍保留的投影集合发生变化的轮次才更新投影字段，快照压缩后每轮写入，2 MiB 限额按压缩前大小计算。
可达性判断不经过 Monty 公共 API：pydantic-monty 没有枚举存活对象或宿主资源句柄的接口，宿主在垃圾回收后的
快照里扫描句柄字节，依赖的是所锁定版本（`==1.7.0`）的具体快照格式。
`tests/retrieval_program/test_monty_snapshot_contract.py` 固定这项假设，升级 Monty 前须重新核对。

本次预加载 API 的参数结构已更新，旧快照会返回 `session_expired`，需开启新会话。
第一轮成功时生成会话 UUID，随后每轮继续同一 UUID 的最新快照。成功提交按读到的
轮次号原子更新快照和一小时 TTL，失败轮次保留上一轮。两个请求读到同一轮次时，
一个请求提交成功，另一个得到 `session_conflict`（HTTP 409），可用同一个 ID
重试。更新只在执行完成时短暂锁行。会话不存在、已过期或快照格式／Monty 版本
不兼容时返回 `session_expired`（HTTP 410）。每次成功写入时清理一批过期会话。
