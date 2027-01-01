# 业务与事务边界

[依赖检查](../../scripts/check_database_boundaries.py)约束业务和持久化之间的调用方向。由业务用例决定事务寿命。并发工作各自持有事务，外部网络和长耗时计算不占有图写入权限。

涉及不可逆外部效果时，先确定哪一步能独立提交和恢复，再按其结果协作。[委派测试](../../tests/peer/test_delegation.py)区分未发出和结果未知的请求。

决定移除解释能力时，以实际存量和兼容路径为依据。见[知识与资料归属](../_shared/20-product-tdd/knowledge-capability-contract.md)。

## Job 合同和执行资格

[内置 Job 定义](../../inkcre_core/database_contract/jobs.py)拥有类型 ID、描述、参数模型和默认超时。[数据库目录](../../inkcre_core/database_contract/profile.py)从参数模型生成 JSON Schema，初始化和就绪检查不加载业务执行器。增加内置 Job 时将定义列入 `BUILTINS`，再在拥有执行能力的模块绑定对应 Handler。第三方扩展继续使用原有的具名注册参数。

只有共享目录的 Peer 也能依据已发布的 Schema 提交任务。存在本地执行器时，提交阶段还可以核对来源、Sink 等业务条件。领取前由执行器判断本机是否有能力，并遵守扩展的启停状态。已领取的任务只恢复持久化参数，不重复提交时的外部检查。

## 文件与来源

以信息库为参照，Source 将外部资料写入图，Sink 读取图并向外部消费者提供访问。远端文件操作由客户端显式发起。将来通过 WebDAV 协议对外提供信息库时，协议服务属于 Sink。

目录用 `core.files.folder.v1` 保存名称、相对路径和可选出处，用出向 `contains` 关系表达成员。Storage 负责定位和读取原件。以 [WebDAV](../../extensions/webdav/docs/python/index.md) 为例，Source 和 Storage 复用部署连接，采集只同步引用，删除引用不会删除服务器原件。

有文件名、媒体类型、大小、时间或文件来源的原件块，在 `content` 中以 JSON 对象保存 `pointer` 和 `file_metadata`。`pointer` 是由存储协议解释的原样字符串，已保存的裸指针仍可读取。原件用图片、音频、视频、PDF 等对应的解析器，索引可以同时命中文件名和正文。

附件角色及顺序由上游材料和原件之间的关系表达。仅能由来源解释的行为留在来源一端。例如 Telegram 消息保留远端取回标识，说明文字通过 `caption` 关系关联。尚未下载时，消息暂存文件描述。取回后在同一事务里建立 `content` 关系并移除临时描述。旧附件仍可读和补取。

## 关系聚合与向量索引

扩展在自己的图事务中调用 `uow.relations.aggregate(query)`，也可以调用 `RelationService.aggregate(query)` 单独执行一次查询。`RelationAggregateQuery` 从 `root` 出发，按声明顺序沿指定方向和关系内容绑定资料块别名。每条路径匹配组合计为一行。过滤和分组可引用任一已绑定块的 ID 或内联 JSON 顶层标量。JSON 标量按文本比较，缺失、非标量和外置内容在分组中取空值。

查询在 PostgreSQL 内计数和求和，每组返回一条结果。求和接受整数、十进制和正分母的分数，字段缺失或格式错误时整条查询报错。数据库先按分母汇总，再用最小公分母合并各小计。SDK 将精确的分子和分母转换为 `Fraction`。PostgreSQL `numeric` 的容量上限仍然适用。没有匹配行时返回空结果，结果顺序由调用方决定。

解释器可声明 `vector_index = False`。该类型的块和任一端属于该类型的关系会被跳过，既有的向量记录也会从语义匹配中过滤。检索程序的语义投影应用相同的筛选，全文索引和显式解释器读取沿用各自的合同。
