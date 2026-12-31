# 多语言检索与付费边界

同一资料可以有多套向量。每个 Profile 绑定模型和维数，写入与查询须保持同一向量空间。更换权重、分词器或文档投影规则时，另建 Profile，重新建索引并验收后再切换。不同空间的分数不能直接比较。

图片、视频和声音的独立索引见[媒体检索](media-retrieval.md)。

## 启用自动分段索引

先完成数据库迁移和运行角色授权。已有 Profile 的 `segmented` 默认为 false，升级不会启动计费。启用时，Core 用已有 Resolver 的词法投影建立索引，按块和有向关系维护。用户选择云端模型后，现有和新增来源、手工资料、邮件、笔记、日历、任务及已提取的文字都可能发送给该模型。沿用解释器的 `vector_index` 声明，任一端禁用向量时关系也跳过。无来源标记的资料正常参加。索引器不另行触发正文采集、OCR、转录、摘要或媒体原件上传。

Heroku 的正式适配器是 `core.heroku-inference.v2`，在 Core 的运行环境提供 `INFERENCE_KEY` 或 `EMBEDDING_KEY`。在对应提供商的配置中设置 `monthly_budget_usd`，金额以美元计，零表示暂停。可另用 `HEROKU_INFERENCE_MONTHLY_USD` 限制同一库所有 Heroku 配置共用的账户总额。两项至少设置一项，均不影响其他厂商。目前调用美国区的 `cohere-embed-multilingual`，1024 维。回执的模型名只接受该别名或对应的 Bedrock 标识 `cohere.embed-multilingual-v3`。密钥只从部署环境读取。按[价目表](https://elements.heroku.com/addons/heroku-inference)、[嵌入接口](https://devcenter.heroku.com/articles/heroku-inference-api-v1-embeddings)和 [Embed v3](https://docs.aws.amazon.com/bedrock/latest/userguide/model-parameters-embed-v3.html) 的输入上限，每次物理请求最多 96 条，每条按 512 token、每百万输入 token 0.10 美元预占。切分按段落和句末优先，用 480 个 UTF-8 字节作为单条保守上界。长查询分别匹配各段，要求单个向量的脚本临时投影使用分段均值归一化。

每条提供商记录按 ID 统计文档、查询、手动作业和检索程序的合计用量。同一账户下可分别设置预算，同时配置账户上限时需两者均有余额。每次发送前在短事务内锁定账户并预占，提交后才联网。按发送时的模型单价和可信回执的输入 token 数结算。明确拒绝（如 401、429）释放预占，超时、5xx 和异常回执保留预占并跨 UTC 月继续占用。超出预占的回执阻止后续调用。预算控制限于经过本库 AIManager 的调用，其他库、密钥的外部使用以及平台资源另计。更换价目时更新适配器，在新价格生效前核验计量单位。账本不保存输入或向量。

下例为新建一个空间的完整 SQL，示例提供商每月限 5 美元。执行一次即可，已有模型可直接引用。首次启用分段或变更该空间的模型和维度时，初始化事务会等待进行中的块和关系写入，并在登记完存量目标前暂缓新写入。请单独提交该事务，向量计算在提交后异步进行。创建分段 Profile 后，具备执行能力的 Core 即可后台索引。可以先用显式 Profile 验收，再切默认。

```sql
WITH provider AS (
  INSERT INTO inkcre.ai_providers (name, dialect, config)
  VALUES ('Managed embeddings', 'core.heroku-inference.v2', '{"monthly_budget_usd":"5"}') RETURNING id
), model AS (
  INSERT INTO inkcre.ai_models (provider, native_model_id, capabilities)
  SELECT id, 'cohere-embed-multilingual',
    '[{"type":"embedding","input_modalities":["text"],"output_modalities":["vector"]}]'::jsonb
  FROM provider RETURNING id
)
INSERT INTO inkcre.embedding_profiles (name, ai_model, dimensions, segmented)
SELECT 'Multilingual passages', id, 1024, true FROM model RETURNING id;
```

用实际返回的 ID 替换示例中的 42。切换前记录旧配置。更换供应商时新建独立的模型和 Profile，待覆盖满足要求再切换。

```sql
INSERT INTO inkcre.configs (key, schema, value)
VALUES ('semantic_retrieval', 'core.semantic_retrieval.config.v1', '{"default_profile":42}')
ON CONFLICT (key) DO UPDATE SET schema = excluded.schema, value = excluded.value;
```

### 日常维护与检索

- Core 和 PostgREST 写入均在同一事务内撤销旧版本的可见性。数据库只记录待办。删除块和关系会级联删除派生片段。索引只消费版本相符的词法记录，请保持自动词法维护可用。资料的可读文字发生变化时，使用同一目标、同一 Profile 已有的相同片段，缺失部分分批补齐。完成前整份资料的该代片段都不会参与排序。
- 既有 Core Job 执行器同时处理回填和更新。常规调度与按需模式共用作业。按需模式在启动、唤醒、本进程提交和恢复检查时发现工作。外部静默写入最晚由已有的 20 分钟恢复检查发现，休眠期间积压。默认每 60 秒检查，每轮最多 100 个输入、每批 20 个，单轮上限不限制总量。将 `SEMANTIC_RETRIEVAL_MAINTENANCE_INTERVAL_SECONDS` 设为 0 可关闭自动调度。未结任务的认领在 5 分钟后失效。
- 使用 MCP 的 `features` 选择词法、语义或混合。纯词法不调用模型。分段索引尚无可查片段时，语义查询会提示不可用，不发送查询文本。混合查询遇到语义不可用时保留词法和错误说明。语义命中先在同一资料内取最佳片段，再参与全局排名与分页。来源归属实时按 Resolver 声明计算，显式块过滤保留原件。HTTP 的 `passage` 给出原块或关系 ID 和可读投影内从零计数的字符区间，包含起点、排除终点。相似度是近邻证据，判断事实时仍需核对原件。
- 暂停外发可禁用对应 AI Provider 或模型。仅切换查询默认值不会停止此前 Profile 的后台维护。撤销分段索引时将该 Profile 的 `segmented` 设为 false，会删除其派生片段和进度。原资料、其他空间及费用账本保留。旧版 Peer 只实现单向量表，请把分段空间的读写交给支持该格式的 Core。

### 排队后撤销或暂停

分段和媒体索引共用一个自动维护名额。每批从上一个受理的 Profile 之后按编号轮转，跳过未到期、预算暂停及本机无法执行的空间。历史回填和持续更新都能轮到。总批量和并发规则不变，原先排在后面的模型可能更早开始使用自己的预算。人工排队的任务如果因模型停用而无法执行，会保留待领状态，其他已启用空间可以继续。

自动任务持久化 `automatic: true`，只消费仍启用的到期目标。领到时已不再需要的任务结束并记 `skipped: no_longer_due`，不会转去做旧版整块索引。撤销无法收回已经发出的模型请求。显式调用、用户设置的 Cron 和重建属于独立命令，需要一并暂停时请停用相应模型或服务。

升级时[校准内置任务目录](../40-deployment/database-contract.md#多台-peer-共享同一个目录)，并同步更新执行端。旧版的 `core.semantic_retrieval.maintain.v1` 指定了 Profile 却未保存 `automatic` 的任务可能来自自动调度。执行器仅处理仍到期的自动目标。升级后请核对跳过的任务，确需维护旧版整块空间时通过 JobManager 重提。新提交的手动请求会保存 `automatic: false`，直接写数据库的调用方应明确传入此值。

维护默认空间可显式调用 `SemanticRetrievalManager.maintain(options=...)`。旧的定时器辅助方法 `maintain_default` 已移除。若默认空间未配置，显式调用会报告配置错误。

## 核对覆盖和费用

在拥有内部表读取权限的连接执行以下只读查询。按主语的直接管理来源归类，来源为空包括手工资料和只有间接归属的正文。多来源保存为一组，数量相加不会重复计算。待补全、重试和明确跳过均保留独立原因。

```sql
WITH managed AS (
  SELECT r.to_ AS block, array_agg(DISTINCT s.id ORDER BY s.id) AS sources
  FROM inkcre.relations r JOIN inkcre.sources s ON s.block = r.from_
  WHERE r.content = 'manages' GROUP BY r.to_
)
SELECT t.profile, m.sources, b.resolver, t.relation IS NOT NULL AS is_relation,
       coalesce(t.reason, CASE WHEN t.due_at IS NULL THEN 'ready' ELSE 'pending' END) AS state,
       count(*) AS targets, min(t.changed_at) FILTER (WHERE t.due_at IS NOT NULL) AS oldest,
       max(t.indexed_at) AS last_success
FROM inkcre_internal.semantic_index_targets t
LEFT JOIN inkcre.relations r ON t.relation = r.id
JOIN inkcre.blocks b ON b.id = coalesce(t.block, r.from_)
LEFT JOIN managed m ON m.block = b.id
GROUP BY 1, 2, 3, 4, 5 ORDER BY 1, 2, 3, 4, 5;

SELECT account, provider, purpose, count(*) AS requests, sum(input_tokens) AS tokens,
       count(*) FILTER (WHERE released_at IS NOT NULL) AS rejected,
       coalesce(sum(settled_nano), 0) / 1000000000.0 AS settled_usd,
       coalesce(sum(reserved_nano) FILTER (
         WHERE settled_nano IS NULL AND released_at IS NULL
       ), 0) / 1000000000.0 AS held_usd
FROM inkcre_internal.ai_cost_reservations
WHERE currency = 'USD' AND (period = date_trunc('month', now() AT TIME ZONE 'UTC')::date
   OR (released_at IS NULL AND settled_nano IS NULL))
GROUP BY account, provider, purpose;
```

## 可选的本地模型

仅在负责推理的 Python Peer 安装可选依赖。已验证的 CPU 组合为 Python 3.12、onnxruntime 1.32.0、tokenizers 0.22.2 及项目已有的 NumPy。在受信目录放入 [multilingual-e5-small 的这一版文件](https://huggingface.co/intfloat/multilingual-e5-small/tree/614241f622f53c4eeff9890bdc4f31cfecc418b3) 中的 `tokenizer.json` 和 `onnx/model.onnx`，两者在本地同级存放。启动该 Peer 时注册一次。

```python
from pathlib import Path
from inkcre_core.business.ai.dialects.multilingual_e5 import register_multilingual_e5

register_multilingual_e5(Path("/srv/models/multilingual-e5-small"))
```

供应商方言为 `local.multilingual-e5-small.v1`，配置默认为空对象，原生模型 ID 为 `intfloat/multilingual-e5-small`，能力为 `embedding` 的 text → vector，维数为 384。模型目录由运维指定，数据库不能决定加载路径。文档用 `passage: `，查询用 `query: `。按 512 token 截断并对有效位置取均值、归一化。长资料需先考虑分段与证据覆盖。

跨语言查询若明显偏向同语种文本，可在供应商配置中提供 `han_query_baseline`。它是独立编写的通用问句数组，最多 64 句，每句最多 256 字符。不要使用历史查询或敏感内容。仅对包含基本汉字的查询减去样本均值并重新归一化，向量太短时保留原值。汉字检测不能区分中日文。应使用独立问题核对效果，校准后的分数阈值也需单独验收。未配置时使用原始模型。

## 旧版单向量试验

在已绑定 Core 的受信进程内调用 `SemanticRetrievalManager.index_selected_blocks(profile_id, approved, eligible=...)`。一次只交付一批经过审核的 Block ID 与投影全文映射。回调检查最新快照的来源、可见性及存储边界。先限制候选再投影，跳过已有的有效向量。投影不符时整批拒绝。写入时锁定并复查块和 Profile 版本。调用不会清空先前的记录，范围缩小时应另建索引或清理被移除项。获准索引的资料范围与查询时对词法结果的过滤范围相互独立。

HTTP 的 `POST /retrieval/features` 和 MCP 的 `query` 都支持显式选择，例如 `{"query":"给网络摄像头做物体检测","features":["lexical","semantic"],"profile":42}`。替换为本库实际 ID。续查保持相同配置。Profile 只控制语义通道，词法和向量按原有规则融合，再分页。单一通道故障时查看 `errors`，以区分缺失与没有命中。

## 旧版手动授权

`core.heroku-inference.v1` 只支持 `cohere-embed-multilingual`，1024 维。它不能用作默认配置或全库维护，供应商配置必须为空对象。未在受信进程中显式建立 `heroku_embedding_trial` 上下文时，连指定该 Profile 的请求也不能调用模型。上下文只接受专用密钥、带时区的截止时间和分别核准的文档、问题原文。每一项按同一用途的批准次数消耗。不得从 HTTP 请求、MCP 或数据库供应商记录构造授权。不要在多个数据库中共用计费凭据。

按 [Heroku 价格](https://elements.heroku.com/addons/heroku-inference)、[请求契约](https://devcenter.heroku.com/articles/heroku-inference-api-v1-embeddings)和 [Embed v3 输入限制](https://docs.aws.amazon.com/bedrock/latest/userguide/model-parameters-embed-v3.html)定价。接通前须再次确认模型版本、价格、实际计费粒度和上限。每项预占 512 token，按每百万输入 token 0.10 美元计算。每批最多 96 项。账本以十亿分之一美元为单位，UTC 月度 5 美元和整个试验累计 0.03 美元同时生效。账本按同一部署的 Heroku 账户汇总，与用户创建的供应商别名无关。此额度只约束通过受管调用发送的请求，无法限制其他程序或独立密钥。

迁移并重新授予角色权限后，Core 在短事务中获取账户锁并写入内部表 `inkcre_internal.ai_cost_reservations`，成功提交后才调用模型。每次发送都有独立编号。回执确认后结算。结算前或用量未知时按全额占用并跨月保留，跨月结算记在较晚月份。超出预占的回执会阻断该账户后续发送。没有自动重试、清账或退款。账本不存问题和正文。恢复数据库前先停用授权，避免旧快照覆盖实际消耗，重新核账后才能恢复付费调用。

## 低内存只查节点

对只承担查询的服务，设置 `LOCAL_E5_QUERY_DIRECTORY` 并额外提供 onnxruntime 1.32.0 和 sentencepiece 0.2.3。未设置路径时不注册本地模型。首次请求才在工作线程上加载。该节点可用作语义查询默认节点，拒绝文档向量、全库维护和重建。另一个安装同一版模型的节点负责按批准范围建索引。注意检索程序的临时文档投影也需要能处理文档的节点。

从上述同一版模型取 `sentencepiece.bpe.model` 和原始 `onnx/model.onnx`。在构建环境中将大张量原样移到相邻文件，保持相对路径，避免重复执行时追加已有文件。下面示例使用 onnx 1.24.0，目标目录必须是新目录。

```python
from pathlib import Path
from shutil import copyfile
import onnx

output = Path("query-e5")
output.mkdir()
copyfile("sentencepiece.bpe.model", output / "sentencepiece.bpe.model")
onnx.save_model(
    onnx.load("onnx/model.onnx"), output / "model.onnx",
    save_as_external_data=True, all_tensors_to_one_file=True,
    location="weights", size_threshold=16384,
)
onnx.checker.check_model(str(output / "model.onnx"))
```

模型、权重、分词器和 Python 依赖需要随**每次**镜像更新交付。路径由服务端决定。不要让应用从请求传入的路径读取模型。切换前对照代表性中英文查询、精确名称及排序，观察首次加载和连续请求的内存。该路径使用 XLM-R 的特殊标记编号。常规文本以外，包含字面特殊标记的输入可能和完整分词器存在差异。
