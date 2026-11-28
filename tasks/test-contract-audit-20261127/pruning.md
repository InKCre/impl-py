# 第三轮测试清理

从 PR 第一轮完整 CI 之后的 `e1490c2` 出发，复查六个责任区的声明、参数行、辅助代码和交付脚本。前两轮的逐文件清单和域账本记录历史判断。本轮按被删除内容实际能发现的错误重新核对，以具名的剩余证明为准。采用 [prune-tests](https://github.com/caldoai/skills/blob/main/skills/prune-tests/SKILL.md)、[Abyss 的 test-hygiene / test-adequacy](https://github.com/BeautyyuYanli/abyss/commit/425a286) 和 [OpenClaw test-audit](https://github.com/openclaw/openclaw/blob/main/.agents/skills/test-audit/SKILL.md) 的分层工作方式。未移植 OpenClaw 专用工具或数量配额。

| 责任区 | 直接删除的重复证明或支撑 | 继续承担独立契约的入口 |
| --- | --- | --- |
| 来源与附件 | 退役 Bilibili 的十万条上限全库扫描用例及只要求任意未知 v2 的检查。删 Memos 七行媒体映射矩阵、重复的评论修改和单评论删除流程、私有库内的手写清理。删 RSS 重复 Job 回放和 Mail 单独模拟相同 HTML 清理的用例。 | Bilibili 通过正式分派读取四种固定 Web v1 输入。普通词法索引由知识域验收，七种媒体的共用 resolver 映射由 RSS 实际材料化检查。Memos 保留自己独有的上传声明与文件名冲突、未知 MIME 字节、评论 HTTP、共享目标及事务并发。Mail 保留完整邮件样本与真实 IMAP 验收。 |
| CalDAV 和 Twitter | 删 Twitter DTO 自序列化、两条带替身的包装证明、单独的相同计数测试和各项重复 DB 回放。CalDAV 去掉重复的联系人原样回放和清理时额外发送的 DAV DELETE。移除 Twitter v1 resolver 仅供夹具调用的 `create_block`、`create_graph`。 | 原始归档格式和时间戳的合并以独立样本验证。真实 HTTP 验证提交、会话、媒体与响应；持久化路径保护历史 ID、并发补充和提交失败。DAV 同步、条件写、联系人备注、删除后的图和重启各自有端到端证明。Twitter 历史 v1 可按持久 ID 重新注册并读取。 |
| 知识与检索 | 退役以固定 AI 对话和预制答案证明质量的套件及大部分专用支撑。普通词法验收剪掉 RSS、Atom、媒体和结构化图的重放。删 TCP 内的重复元数据分页、额外测试 Source、多余排名请求和 live 索引的第二轮全库扫描。复用现有图命令和词法用例承接同一份 setup 中仍有价值的断言。 | 质量由真实提供方验收，普通语义测试承担索引新鲜度和向量排序，真正的 Agent 工具入口承担整理图。中文与技术标识保留生产者输入。MCP 保留真实只读 SQL 角色、TCP/HTTP 鉴权和持久游标，以及过滤先于 top-K 的正反例。 |
| SDK、运行时和迁移 | 退役手造 ASGI scope、空选择与状态替身、独立尾斜杠断言、旧 pin 的模拟转换、前轮用 fake store 生成的启停竞态套件。删除 `ExtensionHost` 的可选测试存储注入及其 63 行 `ExtensionStore` 协议。删迁移文件里重放同类通用 Cron 的用例。 | 实际 Core 中间件通过真实服务和 HTTP 请求，持久状态从 PostgreSQL 读取。Host 保留跨事务启停竞态及路由撤销、全部 wheel 先下载、跳过禁用 pin、拒绝未支持 Distribution、运行依赖版本检查。Cron 调度和手动重跑由 Job/Cron 所有者保存和读回。Memos 历史迁移只接受显式的一次性管理员入口。 |
| 交付与制品 | 去掉自查 `pg_stat_activity` 再手拼预检数据的测试和两个重复的允许场景。删除镜像的文件名库存探测、PostgREST 每次探针附带的静态命令，以及 HTTP 层逐一查询已废弃入口的检查。删除无人读取的 `wheel.sha256` 旁路文件。 | 旧库到新库的实际迁移直接调用生产 inventory，能看到真实阻断事务。原生角色、Alembic 和就绪目录守住数据库契约，PostgREST 从独立就绪端点进入一次真实行为检查。发布恢复以 manifest 内的摘要核对真实 wheel 字节。自托管还依赖暂存阶段核验来源与 SQL，保留该 gate。 |
| CLI | 从本机命令进程用例剪掉已由正确响应证明的路径回读、两次连接文件读取、并无承诺的内部请求时序，以及目录搬移已经会覆盖的路径形状断言。HTTP fixture 按方法和 URL 选择响应。 | 保留 JWT 签发、连接切换、退出码、部分成功、动态 schema 及二进制搬移等独立契约。CLI 10 项通过。 |

## 保留复核

整合 #208 时，保持上述旧替身测试的删除。原场景已由真实 PostgreSQL 和 HTTP 验证启动中撤回，新增的停用顺序由同一 Host 验收文件承担。关闭回调在独立数据库会话中看到已提交的禁用意图，真实路由和 Peer inbound 随失败撤销，新 Host 冷启动跳过禁用条目，重试完成剩余清理。另有临时数据库拒绝写入与单独广播失败的场景。

独立复核后，在现有测试输入中补回五处区别。用单独进程替换相关生产行为，五处均因目标差异失败。未恢复整套重放。

- 中文词法样本增加近主题但不含原词的 Memo。查询过宽时结果多一条。
- 官方书签回填使用合法空末页。将所有空页判失败时合法请求报错。
- Twitter v1 通过 Extension 注册再由持久 ID 分派。漏注册时得到对应的 `UnknownResolverError`。
- Mail 控制段之后仍要保留正文。仅移除链接的实现被残留的控制文字拦住。
- Registry 测试写入一个不同的真实部署缺省地址。错误地选用缺省地址时，Host 网络边界收到错误的 origin。

暂停前的定向对照也验证了 DAV 备注、Twitter 归档时间戳和媒体 wire、RSS 媒体优先级、Memos 共享目标与并发上传、图重放需新 ID、截断后图证据、诊断上限及 MCP 的两个过滤条件都能拦住对应退化。迁移夹具只收到普通 database URL 时，不再访问另外设置的迁移连接。成功的制品恢复用同一 wheel 进行等长篡改，绕过摘要校验的脚本副本被用例拦住。

## 计量和运行

按 `tests/`、`scripts/tests/`、`cli/tests/`、ChatGPT 集成测试目录内的 Python 测试与支撑文件统计。原始基点 75 文件、15,328 行、202 个测试声明。第三轮前 86 文件、16,817 行、225 个声明。第三轮后 84 文件、15,524 行、198 个声明。生产 Python 的 Host 与 Twitter 三个文件增加 3 行、删除 96 行。三个交付脚本另增 27 行、删 64 行。

整合后使用仓库默认入口在一次性本机 PostgreSQL 上验证，291 通过、6 个外部验收排除。首次保留复核改动暴露了 Twitter 对导入顺带注册和其他 resolver 的依赖，改为显式注册后，独立图套件 8 项和全仓重新通过。交付分区另跑 21 个预检、迁移和制品恢复用例，真实 PostgREST 14.15 探针 16 项通过。制品 CI 与 Preview 状态见 [PR 检查](https://github.com/InKCre/impl-py/pull/201/checks)。真实模型质量和外部账户入口仍按各自 opt-in 流程验收。上一轮 Heroku release dyno 受账户运行配额限制，详见 PR。
