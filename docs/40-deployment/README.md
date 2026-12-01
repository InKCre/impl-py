# Deployment And Runtime Docs

按要处理的运行问题进入。可执行步骤以所在版本的工作流和它调用的脚本为准。

<a id="documents"></a>
## 启动、联调与排障

| 问题 | 入口 |
| --- | --- |
| 如何启动自己的工作树？Web App 怎样连到同一库？ | [开发环境、profile 与清理](development-environment.md) |
| Docker 镜像装了什么？如何直接运行 Compose？ | [容器与镜像](docker.md) |
| 为什么进程存活，Peer 还没就绪？服务休眠时 Job、Cron、租约会怎样？ | [Python 运行生命周期](runtime-orchestration.md) |
| Job 日志写到哪里？怎样接入 Grafana 或调试一次 Agent 工具调用？ | [基础记录和 OTLP](observability.md) · [Agent 调试](agent-debug.md) |
| 如何连接 MCP、检查 PAT 或从 ChatGPT 读回内容？ | [MCP Sink](mcp-sink.md) · [ChatGPT 自部署集成](../../deploy/integrations/chatgpt/README.md) |

## 自部署、发布与恢复

| 问题 | 入口 |
| --- | --- |
| 如何在自己的账号部署并验证？ | [Heroku + Neon](heroku-neon-self-host.md) · [Render + Neon](render-neon-self-host.md) |
| 如何判断 PR Preview 或正式 Heroku 部署到了哪个版本？ | [交付、探测与恢复](heroku.md) |
| 如何创建和升级库、核对角色、JWT、迁移 head 和就绪状态？ | [数据库可执行合同](database-contract.md) |
| Preview 从哪条 Neon 分支创建？怎样备份和恢复生产分支？ | [Neon 分支和恢复](neon.md) |
| Python 扩展从哪里安装？发布中断如何重试？ | [扩展发行与宿主恢复](first-party-extension-distribution.md) |

<a id="checked-in-runtime-anchors"></a>
GitHub 事件、权限、并发、环境和作业依赖定义在[工作流](../../.github/workflows/)；复现发布、探测或交付中的单一步骤时，使用该作业实际调用的[自动化入口](../../scripts/automation/)。
