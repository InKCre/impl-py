# Runtime Orchestration

<a id="why-this-doc-exists"></a>
<a id="runtime-truths"></a>
<a id="1-application-bootstrap-has-an-explicit-order"></a>
<a id="7-health-probes-have-separate-semantics"></a>
## 进程已启动，为什么 Peer 还不能工作？

`/livez`（兼容路径 `/heartbeat`）在等待数据库时即可回答。`/readyz` 同时要求数据库的角色、权限、目录、迁移合同通过，并且 App 完成启动。响应中的 `runtime.step` 标识当前操作，启动失败时保留失败步骤。探测只读，无需 JWT；不会安装扩展或返回底层连接错误。数据库检查在线程内使用独立同步连接，与 CLI 共用判断规则。取消等待不会中断已开始的检查。见[健康探测](../../app/health.py)和[生命周期入口](../../run.py)。

数据库未就绪时会重试。通过检查后，App 先注册 Peer 与内置行为，再恢复该 Peer 启用的扩展，发布 Source、Sink、Job、AI 能力，最后发布完整公告与租约。扩展启动才能提供其 Source schema；数据库初始化不替停用的扩展注册类型。`SKIP_EXTENSION_START=1` 可跳过进程内扩展启动。冷启动会尝试所有已启用项，聚合失败并保留已成功实例以供关闭；部分初始化失败时保持未就绪，避免隐式重做已经产生的副作用。完整次序见 [bootstrap_runtime](../../run.py)。

<a id="2-cron-and-job-are-the-one-durable-background-work-path"></a>
<a id="3-pending-work-is-drained-by-periodic-checks"></a>
<a id="9-each-peer-may-own-a-scheduler"></a>
## 休眠、掉线或取消后，谁继续执行？

Job 和 Cron 存在共享数据库中。每个运行的 Python App 有自己的调度器。Cron 使用数据库时间，只处理当前分钟的匹配项；数据库串行化同一触发，休眠后不会补齐错过的分钟。已提交的 pending Job 在启动时和之后的周期检查中可被发现。只有注册了对应 Handler、通过 `can_handle` 且成功原子领取的 Peer 才执行；已领取的尝试在 Peer 消失后不会自动重领或重试。来源可以保存自己的采集进度。[Cron](../../inkcre_core/business/cron.py) · [Job](../../inkcre_core/business/job.py)

取消请求是持久意图。pending Job 可立即结束；运行中的 Job 要等处理任务退出并释放资源才进入终态。检索维护也走显式的 Job/Cron，写入 Block 本身不触发词法或向量维护。一次采集可以独立提交；是否长期设定 Cron，由部署使用者决定。

Python App 启动时发布公告和初始路由租约。将 `PEER_LEASE_RENEW_INTERVAL_SECONDS` 设为 `0` 可关闭自动续租。初始租约到期后，其他 Peer 无法再选择该 App 执行委派，运行中的 App 仍可接受直接 HTTP 请求并处理 Job 和 Cron。正数指定定期刷新公告和租约的秒数，App 默认 30 秒，本地 Compose 默认 1 秒。

休眠的计算实例无法执行调度或续租，过期租约也无法唤醒它。评估归零部署时，把定时采集、续租和另一 Peer 发起的请求算入可能的唤醒来源，先唤醒所需服务并读回就绪与实际能力。调度和间隔见 [App 启动代码](../../run.py)及[设置](../../app/settings.py)。本地与交付各自验证的能力见[跨仓联调](development-environment.md#shared-runtime-boundary-diagnostics)。

<a id="4-shutdown-must-close-long-lived-runtime-resources"></a>
<a id="5-applying-a-python-extension-changes-the-whole-peer-environment"></a>
## 停止服务或安装扩展时怎样收束工作？

App 暂停新工作，取消并等待活动 Job 及跟踪的回调完成，先关闭 Sink，再关闭 Extension、调度器和基础资源。曾经就绪的进程主动清除租约，崩溃则靠到期。Agent Turn 属于发起者的异步任务；进程内 Thread 无法跨重启恢复，已完成的外部操作也不会随取消回滚。[关闭入口](../../run.py) · [调度资源](../../app/scheduler.py)

Python 扩展共享解释器。缺少所选 wheel 时，先下载验证，再暂停、排空、应用依赖并在新进程恢复。安装失败保留暂停状态，需要修复环境。容器预启动与进程内冷恢复的区别、已安装或 yanked 版本的复用条件见[扩展发行与恢复](first-party-extension-distribution.md)。Heroku 各 dyno 的可写环境彼此独立。容器启动先绑定监听端口，再通过 `run.py` 提供健康响应。数据库合同通过后，独立进程准备准确的 Python 环境，然后 Web 进程通过 `exec` 在同一监听端口启动新解释器。环境准备失败时，运行状态报告失败、业务保持未就绪，修复依赖后可重启。运行中的环境更新仍先排空再重启。本地 `pdm run dev` 使用同一个 runner，取 App 默认设置并支持 `--host`/`--port` 覆盖。见[容器入口](../../scripts/container.py)与[进程入口](../../run.py)。

<a id="6-openapi-generation-is-import-only"></a>
## 只生成 HTTP 合同

在已有开发依赖的 checkout 运行 `pdm run python scripts/generate-openapi.py` 更新 [OpenAPI](../openapi.json)。导入构建路由与进程内注册表，生成过程中不进入应用 lifespan。见[生成脚本](../../scripts/generate-openapi.py)。

<a id="8-core-owns-a-bounded-observability-lifecycle"></a>
## 可观测性

Core 持有每个实例的写入队列和所选后端；App 装配私密配置，生命周期关闭时先排空观测写入，关闭 OTLP 导出器，再释放自建数据库连接。HTTP DEBUG 访问记录省略 query string，格式见[访问日志配置](../../app/access_log.py)。借用的连接仍由调用方关闭。查询后端与额外 OTLP 出口见[运维指引](observability.md)。

<a id="0-prepared-core-versions-select-normal-production"></a>
<a id="authoritative-code-anchors"></a>
<a id="what-does-not-belong-here"></a>
生产如何选择已准备的 Core 版本、识别无部署的成功运行与恢复交付，见[正式生产](heroku.md#canonical-production)。
