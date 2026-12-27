在 Python 工作树用 `pdm run test:database --isolated` 可在本机或 SSH Docker 主机创建一次性 PostgreSQL，运行数据库回归并回收实例。仍可显式提供两个连接使用自行准备的独占测试库。`pdm run test:accounting` 会在临时 Peer 上单独核对三份公开 GnuCash 样本和全年账例。
