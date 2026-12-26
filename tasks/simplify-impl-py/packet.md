# 简化 Python 实现

[草稿 PR #314](https://github.com/InKCre/impl-py/pull/314) 在 `feat/simplify-impl-py-2` 继续。2026-12-26 核对至 `bd14a3f5`。本轮只改 impl-py，未合入主线，未发布或操作生产。合入需要单独授权。

## 目标与边界

保留产品功能、存量数据、扩展热启停和独立分发。先问[谁依赖这项行为、删掉后什么错误会漏过](../../docs/30-unit-tdd/business-pipeline-and-authority.md#从现象追到业务操作)。让声明、校验与写入各有明确的归属，删除失去最后一个消费者的回调和补偿逻辑。局部争取缩至原来的 1/2 到 1/4，同时报告整仓变化。迁移或产品语义变更先单独说明。

[前期记录](https://github.com/InKCre/impl-py/blob/9d67e35191c9e747adff6d71d4e2d59a4acfc0a1/tasks/simplify-impl-py/packet.md)保留首轮 #306、配置回调、数据访问、Agent、Memos、检索、类型与静态检查的取舍和实验依据。已合入 #306 的收益没有重复计入 #314。

## 同一基线下的规模

| Python 范围 | 主线 `c9aa0a8d` | 接手时 `9d67e351` | `bd14a3f5` | 相对主线 | 接手后 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 运行代码 | 68,018 / 5,671 | 67,703 / 5,660 | 67,165 / 5,598 | −853 / −73 | −538 / −62 |
| 测试 | 43,442 / 1,185 | 47,080 / 1,261 | 43,212 / 1,100 | −230 / −85 | −3,868 / −161 |
| 其他 | 16,979 / 1,161 | 17,001 / 1,162 | 17,003 / 1,162 | +24 / +1 | +2 / 0 |
| 合计 | 128,439 / 8,017 | 131,784 / 8,083 | 127,380 / 7,860 | **−1,059 / −157** | **−4,404 / −223** |

每格为物理行 / 分支。对每个提交的 `git archive <rev> -- '*.py'` 统计全部文件，计入空行、注释和迁移。路径含 `tests` 目录的文件归测试，其余 `app`、`inkcre_core`、`extensions`、`run.py` 归运行代码。按 Python AST 计 `If`、`IfExp`、`For`、`AsyncFor`、`While`、`ExceptHandler` 和 `match_case`。另计推导式循环和布尔表达式，整仓分别增 26、55，运行代码分别减 9、11。

- 整仓行数减少 0.82%，分支减少 1.96%。显式 `Any` 引用从 410 降到 341，`cast` 调用从 236 降到 133。按名称统计，不等同于类型覆盖率。
- [会话树与历史](../../inkcre_core/business/agent/session.py)整个文件 250 → 206 行，52 → 26 个分支。[工具输出](../../inkcre_core/business/agent/truncation.py)整个文件 288 → 201 行，22 → 15 个分支。其中从存储模型字段之后到 `truncate_tool_result` 之前的序列化与分页逻辑，含辅助函数，126 → 60 行，18 → 10 个分支。
- 按上次 PR 的 `tests` 和 `cli/tests` 口径，不展开参数化，测试函数和方法 712 → 812 → 802（相对主线多 90 个）。额外的部署集成测试 4 个未变。删除了手动驱动协程、模拟图仓库、手工清表和重复失败组合。保留能发现并发、权限、恢复、协议与数据丢失问题的用例。

## 验证了哪些结果

| 入口 | 观察与证据 |
| --- | --- |
| [Job](../../tests/test_job_contracts.py) | 直调和调度共用一次执行。分别在资格检查、认领、处理、写终态时取消等待者，调用方均收到取消，在途归零，持久状态依次为待处理、已中止、已中止、已完成。旧实现能把完成的任务留在运行中。 |
| [整理](../../tests/organization/integration/test_media_interpretation.py) | 4 个来源并发提出 12 次候选，旧实现出现 4 个描述块、8 条边和 2 次失败，新实现只有 1 个描述块、4 条边，无失败。10 种行为的标签与候选合同相同。未改写历史数据。 |
| [摘要](../../tests/organization/test_material_summary.py)与[媒体](../../tests/organization/integration/test_media_outcomes.py) | 在独占 PostgreSQL 核对并发摘要的唯一引用、版本复用、媒体变化后过期结果失效和事务回滚。外部模型响应由本地样例提供。 |
| [Agent](../../tests/agent/test_runtime_pi.py) | 12,555 组会话树加持久化 Schema 对照一致。134,006 次序列化、首屏和续读对照一致，包含多字节内容、转义符和单字符窗口。 |
| [扩展](../../tests/test_extension_participation_lifecycle_races.py) | 旧选择冷启动沿用已核验的精确版本。停用期间不再接纳新工作，已开始的工作可结束。新宿主分别加载主线和新构建的 12 个 wheel，两组配置与状态 Schema 相同。 |
| [账单](../../tests/extensions/accounting/test_bills.py)与[邮件](../../tests/extensions/mail/acceptance/test_mail_vertical.py) | 284 次预览和 70 次生成对照一致。邮件回放 18 次，192 个块、255 条边一致。另用本机 Dovecot 2.4.5 验证 IMAP 采集、重复提交、附件、历史回填和排除项快照。临时进程配置把 `default_vsz_limit` 的 `unlimited` 换成 macOS 的 `RLIM_INFINITY`，没有改业务代码或断言。 |
| [公开合同](../../tests/test_http_contract.py) | 主线和分支均有 93 个 HTTP 操作。来源与存储模型省略配置时，旧版写入触发 JSON 序列化错误，新版能写入并读回空对象。就这一修复，四份模型 Schema、建表语句与公开接口均无差异。 |
| [输入模型](../../inkcre_core/schemas/ai/capability.py) | Agent 的工具选择交给字段本身解析。AI 能力按判别字段解析后再检查唯一性与排序。Peer 的请求和响应共享映射声明。对照 2,066 组结果和 8 份 Schema，包含错误详情、数据库读写转换与多段响应。 |
| [检索验收](../../tests/semantic_retrieval/acceptance/test_vertical_quality.py) | 旧版会误删同名页面和相邻块，留下两个来源块和两个任务。改为在独占库按新增 ID 清理，正常完成、采集后失败、向量写入后失败都保留了原数据。该文件 950 → 734 行，47 → 22 个分支。服务验收入口在非空图上提前停止，空库连接本机模拟接口跑通 4 次对话、7 次向量请求。 |

在 `bd14a3f5` 上，独占 PostgreSQL 17 从空库初始化后，打开账单批量测量，407 项数据库测试通过。邮件套件含真实 IMAP 共 99 项通过。独立 CLI 27 项通过，构建源码包和 wheel。发布意图、迁移历史和本轮变更的 Python 后端审计通过。离线检查结果见 PR 的当前验证记录。macOS 无法运行两项 Linux TCP_INFO 测试。

额外对运行代码单独开启 Ruff `ANN401` 和 `PLR0912`，主线分别有 39 和 35 处，接手时 38 和 32 处，本轮剩 26 和 30 处。仓库默认规则未变。

一次性对照用于审计，不把每次测量固化为永久测试。跨事务用例只在[可独占丢弃的数据库](../../docs/40-deployment/development-environment.md)运行，`empty_graph` 会清空图、任务和关联数据。

## 交付界限

相对 `c9aa0a8d` 没有迁移或数据库结构变化。普通关系统一使用 `from_block_id`、`to_block_id`，旧写入名仍可用，Peer 语义检索 v1 保留原字段。先升级 Python Host SDK 至 0.3.22，再安装依赖它的扩展，回退时先恢复配套旧包。12 个新包中只有 Google Drive 仍支持 0.3.21。

升级前核对[配置写入和热恢复](../../docs/40-deployment/first-party-extension-distribution.md)、[Agent 同步事件](../../.changes/agent-async-listeners.removed.md)、[Sink 身份](../../.changes/sink-runtime-identity.changed.md)、[Resolver 能力](../../.changes/resolver-placeholders.removed.md)和[任务取消](../../.changes/job-drain.fixed.md)。当前扩展 Runtime 仍锁定 0.2.0。未验证仓外自定义插件和真实外部账号。
