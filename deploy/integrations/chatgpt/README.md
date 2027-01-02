# ChatGPT 连接交付

先按[对外 MCP](../../../docs/40-deployment/mcp-sink.md)核对授权及部署范围。外部转发端只有当前 Sink 需要的网络访问。接入以实际客户端完成一次授权读取为准。

## 升级现有 Heroku 部署

该命令专用于 Heroku。发布、验收与回滚由 `heroku_release.py` 处理。
`database.py` 根据显式参数选择数据库，只有 Neon 模式识别池化端点别名、查询分支和创建恢复点。

在本机从 impl-py 工作树运行。需要 Python 3.12、PDM、能构建 `linux/amd64` 的 Docker
及 Buildx、已登录的 Heroku CLI 和 Heroku Container Registry，Neon 部署还需要支持 `neonctl api` 的 Neon CLI。现有 Heroku 应用应已配置 ChatGPT 集成。通过本机的凭据管理方式向进程提供
`MIGRATION_DATABASE_URL`（数据库属主连接）。数据库命令和属主连接均留在本机。

```bash
python3.12 -m deploy.integrations.chatgpt.upgrade 0.30.0 \
  --app <heroku-app> --neon-project <neon-project-id> --plan

python3.12 -m deploy.integrations.chatgpt.upgrade 0.30.0 \
  --app <heroku-app> --neon-project <neon-project-id>
```

对于 Aiven 等直连 PostgreSQL 部署，两条命令均将 `--neon-project <neon-project-id>`
替换为 `--postgres-target db.example.org:11274/inkcre`，填写实际主机、端口和库名。
此参数不包含凭据。属主连接和 Heroku 运行连接必须指向同一个明确指定的目标。
直连模式无需 Neon CLI，按完整主机名核对目标，也不会自动创建恢复点。若需要回退数据，请在升级前另行备份。
跨库切换后不要直接回滚到仍指向旧库的 Heroku release，否则将看不到切换后的新写入。

用实际的 stable 版本替换示例版本。计划模式也可写作 `--dry-run`，仅打印顺序。
正式运行取出镜像 OCI revision 对应的 Git 提交，使用该提交的 Docker 构建目录和冻结的
PDM 依赖。构建、推送、读取镜像清单和拉取镜像遇到瞬时网络故障时，各子步骤从首次尝试起
默认有 480 秒可启动重试。等待从 10 秒起逐次翻倍，最多 60 秒，每次等待前打印进度。
用 `--transfer-retry-seconds` 调整预算，设为 `0` 可关闭重试。已启动的尝试仍按 Docker 命令的超时限制执行。
若已用本命令或 `build.sh` 推送由同一 Python App 摘要构建的组合镜像，可用 `--skip-push`。用 `build.sh` 单独构建时，Python App 输入需写作
`ghcr.io/inkcre/impl-py@sha256:…`。命令会从 registry 读回并检查组合镜像和启动命令。

默认要求完整数据库契约通过。仅当内置目录单项失败时，显式传入
`--reconcile-builtins` 才会同步目录并重跑预检。Neon 恢复分支在同步之后创建，保留的是切换前
当时的数据。使用 `--block-minutes` 调整 00:00 和 12:00 UTC 前后各自的避让分钟数，默认
30 分钟。发布前两次核对窗口及 pending/running Job。升级期间请让此命令独占该应用的
镜像推送及发布，并避免另行启动 Job。

两次空闲检查都只反映查询当时的状态。Heroku 接受发布后，旧进程仍可能在退出前认领自动任务。
切换后核对发布受理、旧进程退出和新进程就绪的时间，检查跨越该窗口的任务。若仍显示
`running`，用 `started_at` 和 `timeout_seconds` 算出该任务的截止时间。旧进程意外退出时，
新进程会按数据库时钟将到期任务标为 `timed_out`。同类自动索引可能在此之前暂缓。
不要直接修改任务状态或重复提交。核对到期状态、后续任务的实际结果及
[按任务号查询的观测记录](../../../docs/40-deployment/observability.md#从维护任务定位失败)。
若过期后仍未回收，检查新进程的任务调度和数据库连通性。

切换前用 Heroku 的运行连接在本机执行只读登录核验，确认 `current_user` 为 Python App 运行角色。
Heroku 有待处理 release 时会等待。新的升级和回滚以仍生效的成功 release 为基准。

运行会逐步报告已完成阶段、registry、目录和 Heroku 发布状态。发布结果写至
`${XDG_STATE_HOME:-~/.local/state}/inkcre/chatgpt-upgrade/<heroku-app>.json`，目录可通过
`--state-dir` 指定。外部命令失败时，其错误输出追加到同目录仅本人可读的
`<heroku-app>.log`，可能含凭据，勿外传。同一次升级在 Heroku 已确认切换后重跑时，只重做验证，stable 后续更新
也可补验。已确认失败的 release 可重跑升级。若 Heroku
发布结果未知，先用 `heroku releases --app <heroku-app>` 和 dyno 状态核对。确认旧版本仍在线且
没有待处理发布后，再将该次状态文件移走，保留恢复分支并重跑。若新版本已切换，可对
实际版本单独运行 `python3.12 -m deploy.integrations.chatgpt.heroku verify --app <heroku-app> --release <版本号>`。
核验会等待目标 web release 上已启用的扩展以选定版本运行，再检查 Sink 和 Tunnel。
扩展未恢复且等待超时时，会列出仍待恢复的扩展及其版本。核验从同一应用读取 `JWT_SECRET`，仅用于签发短时状态查询令牌。

输出中的 Heroku 回滚命令会恢复先前 release 的镜像和配置，运行前应检查之后的配置改动。
若同步过内置目录，回退旧 Python App 前还需用旧提交核对其数据库契约。Neon 恢复分支无计算
端点且七天到期，恢复数据需另行决定，恢复点之后的写入会丢失。

升级程序最后一次检查空闲时持有与 Job 领取互斥的 PostgreSQL 事务咨询锁，直到验证结束。期间仍可排队，已支持该锁的 Peer 不会领取新任务。首次从尚未支持该锁的版本升级仍有旧 Peer 领取任务的窗口。锁随事务结束释放。
