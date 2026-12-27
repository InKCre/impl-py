# 多语言检索与付费边界

同一资料可以有多套向量。每个 Profile 绑定模型和维数，写入与查询须保持同一向量空间。更换权重、分词器或文档投影规则时，另建 Profile，重新建索引并验收后再切换。不同空间的分数不能直接比较。

## 运行本地模型

仅在负责推理的 Python Peer 安装可选依赖。已验证的 CPU 组合为 Python 3.12、onnxruntime 1.32.0、tokenizers 0.22.2 及项目已有的 NumPy。在受信目录放入 [multilingual-e5-small 的这一版文件](https://huggingface.co/intfloat/multilingual-e5-small/tree/614241f622f53c4eeff9890bdc4f31cfecc418b3) 中的 `tokenizer.json` 和 `onnx/model.onnx`，两者在本地同级存放。启动该 Peer 时注册一次。

```python
from pathlib import Path
from inkcre_core.business.ai.dialects.multilingual_e5 import register_multilingual_e5

register_multilingual_e5(Path("/srv/models/multilingual-e5-small"))
```

供应商方言为 `local.multilingual-e5-small.v1`，配置默认为空对象，原生模型 ID 为 `intfloat/multilingual-e5-small`，能力为 `embedding` 的 text → vector，维数为 384。模型目录由运维指定，数据库不能决定加载路径。文档用 `passage: `，查询用 `query: `。按 512 token 截断并对有效位置取均值、归一化。长资料需先考虑分段与证据覆盖。

跨语言查询若明显偏向同语种文本，可在供应商配置中提供 `han_query_baseline`。它是独立编写的通用问句数组，最多 64 句，每句最多 256 字符。不要使用历史查询或敏感内容。仅对包含基本汉字的查询减去样本均值并重新归一化，向量太短时保留原值。汉字检测不能区分中日文。应使用独立问题核对效果，校准后的分数阈值也需单独验收。未配置时使用原始模型。

## 选取资料与检索

在已绑定 Core 的受信进程内调用 `SemanticRetrievalManager.index_selected_blocks(profile_id, approved, eligible=...)`。一次只交付一批经过审核的 Block ID 与投影全文映射。回调检查最新快照的来源、可见性及存储边界。先限制候选再投影，跳过已有的有效向量。投影不符时整批拒绝。写入时锁定并复查块和 Profile 版本。调用不会清空先前的记录，范围缩小时应另建索引或清理被移除项。获准索引的资料范围与查询时对词法结果的过滤范围相互独立。

MCP 的 `query` 支持显式选择，例如 `{"query":"给网络摄像头做物体检测","features":["lexical","semantic"],"profile":42}`。替换为本库实际 ID。续查保持相同配置。Profile 只控制语义通道，词法和向量按原有规则融合，再分页。单一通道故障时查看 `errors`，以区分缺失与没有命中。

## 受管调用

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
