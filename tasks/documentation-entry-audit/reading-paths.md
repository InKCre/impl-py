# 从 11 月会话回查项目入口

以香港时间 2026-11-01 至 11-30 为窗口。先查本机历史，再按 Codex 活跃和归档项目列表补查 linked worktree、跨仓联调和个人 dogfood 会话。下列日期和聊天标识供本机回查原话；只把用户实际发出的纠正、选择和补充作为意图证据，去掉续接摘要、重复转录、注入指引和本次对话。当前结论依据 `impl-py` 默认分支 `9f75cbb` 及其锁定的 Hub `ad76242`。会话里提出的目标与该版本能做到的事情分别核实。

## 问题来自哪里

| 来自会话的提醒 | 可复查的聊天 |
| --- | --- |
| Core 是独立 SDK，App 与 Peer 是不同概念；技术上的 HTTP client 仍有其含义。独立工作从默认分支开始。Job／Peer 观测应走同一个 Core；无外部后端要能写，好用外部后端时要从同处读。 | 11-04 至 05「core-app 分离与 obsrv 改进」`01a1a596`，11-04「诊断 job 日志为空」`01a1a69a` |
| 一次真实采集和消费者读回才回答 dogfood 问题。两次提醒不要代设 Cron。已有个人自部署、日常浏览器、真机、Grafana 和 MCP 可用；先查实际选择的账户、连接及能力。个人部署保留 Eco，不因验收增加费用。 | 11-04 至 24「InKCre Dogfood」`01a1a55d`，11-20「heroku eco 80% used」`01a1f73f` |
| 浏览器登录态由能操作浏览器的参与者提供；Python 可以读取同一份收藏图。验收应覆盖既有第一方扩展与真正的用户路径。 | 11-06 至 10「Web App 与扩展联动」`01a1af49`，11-29「InKCre：测试验收与面向代理的工程体系改进」`01a22373` |
| 第一方也要走同一发现与安装入口；希望去中心化，避免要求开发者维护额外托管。扩展配置全部署共享，明确要求重新考虑逐 Peer 参与表。休眠要考虑实际费用，续租和委派不能假设永久在线。 | 11-20 至 23「heroku eco 80% used」`01a1f73f`，对照 11-04 的个人部署要求 |
| 写入 Storage 优先考虑通用协议；Web/Python 的落地可以不同步；Google Drive 建议作为扩展。真实第三方验收要用指定环境，额度用尽时暂停。 | 11-20 至 28「扩展 storage」`01a1f9b9` |
| 长期 checkout 跟踪默认分支，工作树和辅助内容需要可辨认的归属。跨仓 DX 重点是能实际连起来验收；Issue 表单和分类从项目入口应该找得到。 | 11-04 至 05「整理 InKCre 项目」`01a1a6af`，11-10「DX &#124; oss & collaboration」`01a162f0`，11-24 个人 dogfood，11-29 跨仓 DX |
| Braid 接入讨论要求一个 App 支持多个仓库。两轮 dogfood 针对不同 issue。要看运行记录和具体阻碍，调度频率、模型订阅和一次操作的许可都有当轮语境；不能把一次 smoke 当成完整 dogfood。 | 11-03 至 24 的 Braid 会话，Pi `01a1a05c` 与续接 Codex `01a1c407` 的重复话语只计一次 |

## 从原入口重走同一个问题

“原路径”基于修改前打开的文件；没有直接入口时，写出额外查找或造成误判的原话。“现路径”指本次修改后可重复打开的文档及源码。产物版本或运行态另行注明。

| 具体问题 | 原路径与问题 | 现路径及查得的答案 |
| --- | --- | --- |
| 新工作树启动后，还要再运行一个 Python 服务吗？两仓怎样连到同一份数据？ | README 的 Quickstart 连续给出 ensure 和 `pdm run dev`。必须再从部署目录打开 222 行开发手册，才看到 ensure 自带 Core 和 PostgREST；配置代际错误没有解释。 | [README → 开发环境](https://github.com/InKCre/impl-py/blob/dad4660da50e5488a462c915ba568825d970fe8b/docs/40-deployment/development-environment.md#local-startup) → [Compose](../../docker-compose.yml)。只启动一次。附着时取 owner 工作树的 instance、profile、readiness；相容合同不足以证明制品相同。本机覆盖、实测状态和只读命令在忽略的本机指引。 |
| 业务回归能直接用联调库吗？一次 Preview 成功代表验收了什么？ | CONTRIBUTING 称 `check` 为完整门槛；独立数据库用例、Memos 建库权限和跳过规则藏在开发手册后部，Preview 的阶段结果在 Heroku 长文。 | [贡献指南 → 验证改动](../../CONTRIBUTING.md#验证改动) → [实际 CI](../../.github/workflows/ci.yml)。破坏性用例只跑已迁移的独占库。Preview 核对 SHA、分支和加载版本，再做实际用户动作；就绪、发布空操作、外部服务不可用各有不同证据。 |
| 不启动 HTTP App 能否用 Python 读取 Block？谁关闭借来的 engine？ | 根 README 的末尾已有答案，SDK 目录入口和文档索引却找不到消费示例；每个仓库访客都要读实现细节。 | [README → SDK](../../inkcre_core/README.md) 有可执行示例和公开入口；SDK 不自行启动 App、worker 或扩展，调用方保留借用引擎的关闭权。 |
| 第一方 Python 扩展从哪来？哪些状态在各 Peer 间共享？ | AGENTS 把它们称作 built-in，扩展入口面向作者。要在分发长文、数据库合同与 Host 中拼出答案。11-23 的新设计与当前表结构有实质分歧。 | [扩展入口](../../extensions/README.md) → [发行与恢复](../../docs/40-deployment/first-party-extension-distribution.md) → [schema](../../inkcre_core/schemas/extension/main.py)。本版本第一／第三方均经所选 Registry；共享 identity/config/state，逐 Peer 保存精确版本、Distribution、启用意图和版本 schema。实际运行还要读 status。移除参与表是待重新设计事项；截至审查，[GitHub 来源候选 PR](https://github.com/InKCre/impl-py/pull/198) 与主线分开。 |
| 采集收藏、阅读、可写存储分别要求哪个实现？ | 根文档和扩展清单主要按目录列举，容易把浏览器采集当作 Python 的职责，也容易把储存后端的开发计划当作安装清单。 | [扩展 → B 站](../../extensions/bilibili/README.md) 说明 Web 分发负责浏览器采集，Python 解释同一份资料并支持索引。[Storage 入口](https://github.com/InKCre/impl-py/blob/dad4660da50e5488a462c915ba568825d970fe8b/extensions/README.md#storage) 区分内置目录、实例和写能力。S3、WebDAV、SFTP、IPFS、Drive 的候选提交属于开发分支（`f06ec39`、`e4155a7`，[#200](https://github.com/InKCre/impl-py/pull/200) 并入仍打开的 [#199](https://github.com/InKCre/impl-py/pull/199)）；主线的判断依据始终是[注册实现](../../inkcre_core/business/info_base/storage/__init__.py)。 |
| 一次采集通过后是否需要给用户建 Cron？休眠 Peer 能否被租约唤醒？ | 用户两次划定配置边界。以前要对照运行手册的调度周期、Neon 的连接池说明及各托管平台条款，才能区分任务持久化、续租和计算唤醒。 | [运行生命周期](https://github.com/InKCre/impl-py/blob/dad4660da50e5488a462c915ba568825d970fe8b/docs/40-deployment/runtime-orchestration.md#2-cron-and-job-are-the-one-durable-background-work-path) → [Heroku 自托管](../../docs/40-deployment/heroku-neon-self-host.md)。一次 Job、持续 Cron 分开决定；已运行尝试不自动重领，错过的 Cron 分钟不补跑。当前 Python App 运行时按正数间隔续租，过期租约不能唤醒睡眠服务。 |
| Job 日志为空，应该改哪个设置？要在网页里看 Grafana 吗？ | 正式部署、Agent Debug、可观测性三页分别说 PG、none 和共享 config。旧调试手册还把日志写入描述成逐条同步写库。 | [运维 → 基础后端和 OTLP](../../docs/40-deployment/observability.md) → [Agent 调试](https://github.com/InKCre/impl-py/blob/dad4660da50e5488a462c915ba568825d970fe8b/docs/40-deployment/agent-debug.md)。共享选择同时决定基础写入与查询；缺少记录默认 PG，非法配置或 Loki 失败不会悄悄切库。调试开关、INFO 阈值与可选 OTLP 分开。Grafana 可经查询 API 读回，接收确认不等于已存储。 |
| ChatGPT 读回一条数据必须让工作站常开吗？ | MCP 页只给独立运行的 Tunnel 客户端命令。同 dyno 方案在集成目录和自部署页，运维索引无直达入口。 | [MCP → ChatGPT 集成](../../deploy/integrations/chatgpt/README.md)。同一 Eco web dyno 能运行 Core 与 Tunnel；休眠时一起停。用目标 Sink 的 PAT，分别验证客户端、MCP initialize 和 ChatGPT 读回。 |
| 谁决定长期工作树、Issue 分类和提交范围？ | 根 AGENTS 给组织链接，CONTRIBUTING 以本仓 setup 为主；任务入口还推荐已从 CLI 退役的 `svc lookup` 和 `svc task init`。 | [CONTRIBUTING](../../CONTRIBUTING.md) 指向组织表单与分类；本机目录归本机指引及工作区约定，独立任务从默认分支起。一次 Git/账号授权和验收结果留在[任务层](../README.md)。 |

## 授权与验收的原范围

- 11-04 对本地端到端验收的限制随后被澄清仅限当时的本地执行；同日的提交、草稿 PR 以及后来明确的合并授权，均针对各自工作。11-05 的个人 CalDAV 接入与展示密码请求仅针对那次设备配置。
- 11-04 的个人采集允许创建相应 Source 并实际采一次，保留用户决定 Cron、邮箱目录与付费回填范围的权利。11-21 允许用已登录账号验 Drive；11-28 因 Heroku 额度暂缓。两条都不能推导出今天的额度、账号状态或对下一次操作的授权。
- 10 月部署／真机验收是旧文档中的来源资料，迁到[历史证据](historical-evidence.md)，与本次 11 月会话归纳分开。Braid profile、dogfood1/2 的跟进方式不构成 Python Peer 的运行要求。本机的工具、环境定位及原有常设授权均由 Git 忽略的 `AGENTS.local.md` 维护。
