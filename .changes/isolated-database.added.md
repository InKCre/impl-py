在 Python 工作树用 `pdm run test:database --isolated` 可在本机或 SSH Docker 主机创建一次性 PostgreSQL，运行数据库回归并回收实例。`pdm run test:mail` 使用临时 Dovecot 验证 IMAP 采集、回填和附件读取。仍可显式提供两个连接使用自行准备的独占测试库。`pdm run test:accounting` 会在临时 Peer 上离线核对全年账例、年结和报表导出。

用 `pdm run -l` 查看每个命令的用途。`pdm run test:bill-scale` 独立测量 3,500 笔模拟账单。查看数据库测试帮助或收集用例无需启动 Docker。追加 `-m` 只筛选当前套件。需要在数据库回归中混跑离线用例时，使用 `pdm run test:database --isolated --with-offline`。

真实模型验收可加 `--isolated`。运行前会列出缺少的凭据，或在测试库已有资料或任务时停止。命令和环境变量见 `docs/40-deployment/development-environment.md` 的“真实服务验收”。

开发数据库更新中断后可用 `pdm run dev:database ensure` 保留原卷重试。同一工作树的同一实例会拒绝重叠的启动、停止和重置操作，状态命令仍能使用。

SSH 开发库与隔离回归均使用本机 Docker CLI、Compose 插件和 OpenSSH。远端仅需能从 PATH 执行 `docker` 并访问原引擎。自定义过 `INKCRE_DATABASE_SSH_DOCKER_BIN` 的实例请先用旧版管理，迁移步骤见开发环境文档。修改 Core 源码后，依赖层命中缓存时可离线打包 Python wheel。
