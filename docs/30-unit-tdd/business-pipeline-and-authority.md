# 业务与事务边界

[依赖检查](../../scripts/check_database_boundaries.py)约束业务和持久化之间的调用方向。由业务用例决定事务寿命。并发工作各自持有事务，外部网络和长耗时计算不占有图写入权限。

涉及不可逆外部效果时，先确定哪一步能独立提交和恢复，再按其结果协作。[委派测试](../../tests/peer/test_delegation.py)区分未发出和结果未知的请求。

决定移除解释能力时，以实际存量和兼容路径为依据。见[知识与资料归属](../_shared/20-product-tdd/knowledge-capability-contract.md)。
