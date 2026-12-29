# 维护 Render 与 Neon 上的现有实例

本仓库已停止代建和更新 Render 服务。已有服务、数据库和应用凭据保持原状。原 `Deploy self-hosted InKCre` 工作流和 `scripts/deploy_render_neon.py` 不再提供。依赖它的 fork 和外部脚本需要另行安排升级。

1. 在 Render 记录 Core 和 PostgREST 的服务地址、正在使用的提交和镜像、Peer ID 与配置来源。确认两边指向同一 Neon 数据库，保留原有登录角色、密钥和恢复材料。只在所属环境核对凭据。
2. 由部署者准备[同一版本的服务制品](docker.md)。先在独占测试库验证应用和数据库契约。升级需要迁移时，在停写、备份和确认可恢复后，按[数据库维护说明](database-contract.md)单独处理数据库。
3. 更新服务后检查 Core 的 `/readyz`、PostgREST 对未授权请求的拒绝，以及已授权客户端能否通过原地址读取已知资料。再确认原 Peer 身份、扩展和采集任务。休眠中的实例应分别核对唤醒、任务受理和运行结果。

若要改用[Heroku 工作流](heroku-neon-self-host.md)，先计划入口切换、Peer 身份与数据库恢复。该工作流不会接管 Render，也不会停止现有写入者。
