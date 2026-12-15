# 业务与事务边界

[依赖检查](../../scripts/check_database_boundaries.py)约束业务和持久化之间的调用方向。由业务用例决定事务寿命。并发工作各自持有事务，外部网络和长耗时计算不占有图写入权限。

涉及不可逆外部效果时，先确定哪一步能独立提交和恢复，再按其结果协作。[委派测试](../../tests/peer/test_delegation.py)区分未发出和结果未知的请求。

决定移除解释能力时，以实际存量和兼容路径为依据。见[知识与资料归属](../_shared/20-product-tdd/knowledge-capability-contract.md)。

## Job 合同和执行资格

[内置 Job 定义](../../inkcre_core/database_contract/jobs.py)拥有类型 ID、描述、参数模型和默认超时。[数据库目录](../../inkcre_core/database_contract/profile.py)从参数模型生成 JSON Schema，初始化和就绪检查不加载业务执行器。增加内置 Job 时将定义列入 `BUILTINS`，再在拥有执行能力的模块绑定对应 Handler。第三方扩展继续使用原有的具名注册参数。

只有共享目录的 Peer 也能依据已发布的 Schema 提交任务。存在本地执行器时，提交阶段还可以核对来源、Sink 等业务条件。领取前由执行器判断本机是否有能力，并遵守扩展的启停状态。已领取的任务只恢复持久化参数，不重复提交时的外部检查。
