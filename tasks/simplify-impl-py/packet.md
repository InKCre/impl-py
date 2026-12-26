# 简化 Python 实现

[草稿 PR #314](https://github.com/InKCre/impl-py/pull/314) 在 `feat/simplify-impl-py-2` 继续。2026-12-26 核对至 `25fecd65`。本轮只改 impl-py，未合入主线，未发布或操作生产。合入需要单独授权。

## 目标与边界

保留产品功能、存量数据、扩展热启停和独立分发。先问[谁依赖这项行为，删掉后什么错误会漏过](../../docs/30-unit-tdd/business-pipeline-and-authority.md#从现象追到业务操作)。同一事实由一处声明，输入在接收处校验，写入和并发控制留在拥有数据的一层。局部争取缩至原来的 1/2 到 1/4，同时报告整仓变化。迁移或产品语义变更先单独说明。

[接手前的取舍](https://github.com/InKCre/impl-py/blob/9d67e35191c9e747adff6d71d4e2d59a4acfc0a1/tasks/simplify-impl-py/packet.md)和[上一轮的对照实验](https://github.com/InKCre/impl-py/blob/1a0f187381ac03a8a0286f22d3f46f718921cb4c/tasks/simplify-impl-py/packet.md)分别记录了配置回调、数据访问、类型、任务、Agent、账单、扩展兼容与检索验收的依据。已合入 #306 的收益没有重复计入 #314。

## 规模与基线

| Python 范围 | 当前主线 `a25a11b3` | 草稿 `25fecd65` | 相对主线 | 本轮净变化 | 接手后净变化 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 运行代码 | 68,216 / 5,694 | 67,228 / 5,604 | −988 / −90 | −135 / −17 | −673 / −79 |
| 测试 | 43,645 / 1,194 | 42,759 / 1,089 | −886 / −105 | −656 / −20 | −4,524 / −181 |
| 其他 | 16,982 / 1,161 | 17,006 / 1,162 | +24 / +1 | 0 / 0 | +2 / 0 |
| **合计** | **128,843 / 8,049** | **126,993 / 7,855** | **−1,850 / −194** | **−791 / −37** | **−5,195 / −260** |

每格为物理行 / 分支。后两列按 PR 相对各自主线的净差计算，剔除同步带来的变化。`1a0f1873` 复核前、`9d67e351` 接手时均以 `c9aa0a8d` 为基准，整仓净差分别为 −1,059 / −157、+3,345 / +66。

对 `git archive <rev> -- '*.py'` 中的全部 Python 文件计数，含空行、注释和迁移。路径中含 `tests` 目录的文件归测试，其余 `app`、`inkcre_core`、`extensions`、`run.py` 归运行代码。按 AST 计 `If`、`IfExp`、`For`、`AsyncFor`、`While`、`ExceptHandler` 和 `match_case`。另计推导式循环和布尔表达式，整仓分别增 21、54，运行代码分别减 15、9。

整仓行数减少 1.44%，分支减少 2.41%。显式 `Any` 引用从 410 降到 340，`cast` 调用从 236 降到 127。运行代码另开 Ruff `ANN401`、`PLR0912`，提示分别从 39、35 处降至 26、29 处。仓库默认规则未变。[会话树](../../inkcre_core/business/agent/session.py)整个文件 250 → 206 行，52 → 26 个分支。[工具输出](../../inkcre_core/business/agent/truncation.py)中存储模型字段之后、`truncate_tool_result` 之前的序列化与分页逻辑，含辅助函数，126 → 60 行，18 → 10 个分支。

## 测试为何留下

按 `tests/` 和 `cli/tests/` 下的 `test_*` 函数和方法统计，复核前净增 90 个，按路径和名称拆开是 138 个新增、48 个消失。逐项追查两侧的业务责任后，当前为 116 个新增、52 个消失，净增 **64** 个。主线同期新增 4 个，已经同步保留。实际主线 716 个、草稿 780 个。部署目录另有 4 个未变。

展开参数化并计入部署与独立 CLI，复核前净增 122 项，当前净增 75 项。草稿 1,279 项，主线 1,204 项。离线少 23 项，数据库多 97 项，显式验收不变，CLI 多 1 项。数据库组中 294 项沿用同名入口，30 项由离线转为检查真实视频图，另有 74 项以新名称出现、7 项旧名称消失。改名和移动也会影响分组。

- 删除没有消费者的来源实例缓存及其对象身份断言。异步观察者已经退出合同，两类旧调用只作一次性回放。合并同一次工具分页、反馈和中断的重复准备。字幕格式由解析器测试覆盖，外链优先级随实际入库和更新一起验证。
- 覆盖重合时，临时引入具体错误再看谁能发现。丢失委托请求中的“未指定仓库”、把 UID 当文本匹配、取消后再次调用模型、把 PATCH 缺省标记当作用户输入，均有独立的失败用例。大批量查询另用 7 万多个 ID 复现参数超限。没有把一次性的对照程序加入常驻测试。
- 保留跨事务写入、并发、撤销与恢复的集成测试。只在[可独占丢弃的数据库](../../docs/40-deployment/development-environment.md)运行，`empty_graph` 会清空图、任务和关联数据。

## 业务结果

| 入口 | 观察与证据 |
| --- | --- |
| [任务](../../tests/test_job_contracts.py)与[Agent](../../tests/test_agent_query.py) | 直调和调度共用一次执行。调用者取消不会把已完成的任务留在运行中。只从持久化完成的工具批次提取业务结果，调试观察者无需再接收一份工具输入。 |
| [来源](../../.changes/source-instance.fixed.md)与[邮件](../../tests/extensions/mail/test_mail_headers.py) | 每次按当前注册类创建来源，跨任务进度写入来源状态。普通用户链接不能让其他账号的 EMAILID 命中。按[身份规则](../knowledge-lifecycle-capabilities/decisions/D261-D270.md)核对唯一性后再复用。精确 UID 冲突保留原记录和该邮箱进度，其他邮箱继续，上游纠正后可重试。没有改写历史邮件。 |
| [图查询](../../inkcre_core/persistence/info_base/repository.py)与 [Memos](../../extensions/memos/family/graph.py) | 小集合保留 IN 和有序加锁，大集合用一个数组参数。1,202 条评论和 1,202 个附件的删除计划与顺序相同，SELECT 从 18 次降到 11 次。 |
| [整理](../../inkcre_core/business/organization/supersession.py)与[媒体](../../tests/organization/integration/test_media_outcomes.py) | 一次拓扑分析处理版本和环。四节点图共 131,072 组对照一致。批次统计从逐项诊断生成，600 批结果和 1,812 条暂缓记录一致。摘要在原件和关联正文变化时都阻止过期发布。 |
| [RSS](../../extensions/rss/enrichment.py) | 保留全文缺口预查。100 篇文章有 10 篇待补时，删掉预查虽少一次 SELECT，正文读取会从 100 增至 199 行。重试继续保留已成功的文章。 |
| [MCP](../../app/business/sink/pagination.py)与[协议](../../tests/test_http_contract.py) | 解码游标时确定整数或字符串，2,042 项对照一致，含两份 Schema、输出、错误与游标。主线与草稿均有相同的 93 个 HTTP 操作。普通关系使用 `from_block_id`、`to_block_id`，旧写入名仍可用，Peer 语义检索 v1 保留原响应名。 |

## 交付界限

相对 `a25a11b3` 没有数据库结构或迁移变化。先升级 Python Host SDK 至 0.3.22，再安装依赖它的扩展，回退时先恢复配套旧包。12 个新包中只有 Google Drive 仍支持 0.3.21。扩展 Runtime 仍锁定 0.2.0。升级前核对[配置写入和热恢复](../../docs/40-deployment/first-party-extension-distribution.md)、[Agent 同步事件](../../.changes/agent-async-listeners.removed.md)、[Sink 身份](../../.changes/sink-runtime-identity.changed.md)和[Resolver 能力](../../.changes/resolver-placeholders.removed.md)。

本机独占 PostgreSQL 17 从空库初始化并启用账单批量测量，397 项通过，另有一项仅支持 Linux TCP_INFO。邮件套件含 Dovecot 2.4.5 共 100 项通过。模型输出用合成样例验收。未验证仓外自定义插件、真实个人账号或付费模型。当前候选的仓库检查、打包和 PR 预览结果见 [#314 的验证记录](https://github.com/InKCre/impl-py/pull/314)。
