在 Python 工作树用 `pdm run test:database --isolated` 可在本机或 SSH Docker 主机创建一次性 PostgreSQL，运行数据库回归并回收实例。`pdm run test:mail` 使用临时 Dovecot 验证 IMAP 采集、回填和附件读取。仍可显式提供两个连接使用自行准备的独占测试库。`pdm run test:accounting` 会在临时 Peer 上单独核对三份公开 GnuCash 样本和全年账例。

用 `pdm run -l` 查看每个命令的用途。`pdm run test:bill-scale` 独立测量 3,500 笔模拟账单。查看数据库测试帮助或收集用例无需启动 Docker。
