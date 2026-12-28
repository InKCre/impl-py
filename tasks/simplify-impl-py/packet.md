# 简化 Python 实现

[草稿 PR #314](https://github.com/InKCre/impl-py/pull/314) 在 `feat/simplify-impl-py-2` 继续。2026-12-28 核对至 `544bbb2f`。相对主线 `a97a8fad`，整仓 Python **净减 6,939 行（5.20%）和 447 个分支（5.38%）**。整体减半的目标尚未达到。合入主线需要单独授权。

## 先看什么

保留产品能力、存量数据、扩展热启停和独立分发。按[业务操作与事务边界](../../docs/30-unit-tdd/business-pipeline-and-authority.md)查谁拥有输入、写入、取消和最终结果。历史取舍见[接手时](https://github.com/InKCre/impl-py/blob/9d67e35191c9e747adff6d71d4e2d59a4acfc0a1/tasks/simplify-impl-py/packet.md)和[上一版草稿](https://github.com/InKCre/impl-py/blob/801e8b1fb62f6c0f6b569966412f5cc1c20e63f7/tasks/simplify-impl-py/packet.md)。#306 的收益不计入本次变化。

| 入口 | 审查重点 |
| --- | --- |
| [宿主与扩展](../../docs/40-deployment/first-party-extension-distribution.md) | 配置模型只声明一次。PATCH 在锁内合并，手动改凭据保留已有账号。停用后仍能按已审查的版本读旧资料。冷启动隔离不同发行来源的失败。 |
| [Agent](../../inkcre_core/business/agent/thread.py) 与 [任务](../../tests/test_job_contracts.py) | 业务回调只接收已提交的步骤。无监听、事件构造失败、模型吞掉取消时都能停止。用模拟模型压缩长会话，在首段取消后，27 次请求降至 1 次。 |
| [图与检索](../../inkcre_core/persistence/info_base/repository.py) | 读取关联证据时共用快照，批量 ID 使用有界的参数数量。保留检索分页、重复边、历史缺端点和跨 Peer 兼容。 |
| [邮件](../../docs/30-unit-tdd/mail-extension.md) | 只在来源拥有的邮箱范围使用 EMAILID。进度与增量一起提交。收信和修改阅读方式按 List-ID 协调。切换 1,000 封合成邮件的阅读方式时，SQL 执行从 106 次降到 9 次，正文和归档顺序相同。 |
| [账单](../../extensions/accounting/bills.py) | 预览和生成复用凭证归属判断。12,000 组合成样本和 28 组实库快照对照金额、凭证和证据。空账簿复核 7,200 行时，Python 峰值分配约从 33 MiB 降到 10 MiB。 |
| [开发环境](../../docs/40-deployment/development-environment.md) | 回归使用一次性数据库，联调保留数据。修改已有环境前核对 Docker 主机和实例。迁移、授权、内置目录与样本在同一事务中初始化。 |

## 规模与基线

| Python 范围 | 主线 `a97a8fad` | 草稿 `544bbb2f` | 净变化 |
| --- | ---: | ---: | ---: |
| 运行代码 | 70,379 / 5,886 | 67,012 / 5,577 | −3,367 / −309 |
| 测试 | 46,004 / 1,262 | 43,121 / 1,133 | −2,883 / −129 |
| 其他 | 17,032 / 1,163 | 16,343 / 1,154 | −689 / −9 |
| **合计** | **133,415 / 8,311** | **126,476 / 7,864** | **−6,939 / −447** |

每格为物理行 / 分支。对 `git archive <rev> -- '*.py'` 中所有 Python 文件计数，含空行、注释和迁移。路径含 `tests` 目录的归测试，其余 `app`、`inkcre_core`、`extensions`、`run.py` 归运行代码。按 AST 计 `If`、`IfExp`、`For`、`AsyncFor`、`While`、`ExceptHandler` 和 `match_case`。整仓推导式循环减 96、布尔表达式增 25，运行代码分别减 42、39。

接手时 `9d67e351` 相对当时主线 `c9aa0a8d` 净增 3,345 行和 66 个分支。按各自主线的净差计算，接手以来减少 10,284 行和 513 个分支。[会话树](../../inkcre_core/business/agent/session.py)整个文件从 250 行、52 个分支降到 197 行、26 个分支。整仓显式 `Any` 从 406 降至 247，`cast` 调用从 234 降至 87。对运行代码另开 Ruff `--ignore-noqa --select ANN401,PLR0912`，提示分别从 39、38 处降至 19、28 处。

## 测试为何留下

`tests/` 和 `cli/tests/` 中的 `test_*` 函数与方法按路径和名称配对。原先净增的 90 个由 138 个新增名称、48 个消失名称构成。逐项复核后，当前主线 778 个、草稿 829 个，137 个新增、86 个消失，净增 **51** 个。移动和改名也会影响两侧数字。

| 常规收集项 | 主线 | 草稿 | 变化 |
| --- | ---: | ---: | ---: |
| 离线 | 942 | 915 | −27 |
| 数据库 | 319 | 423 | +104 |
| 显式验收 | 16 | 13 | −3 |
| 独立 CLI | 28 | 29 | +1 |
| **合计** | **1,305** | **1,380** | **+75** |

按 `pytest --collect-only` 展开参数，包含部署目录的 4 项，CLI 用 unittest 收集。单独指定文件才运行的[全年账务验收](../../tests/extensions/accounting/annual.py)另计。23 个同名离线项和 4 个邮件验收项转入数据库组。额外的 IMAP 验收核对重建邮箱后旧 UID 不能补取内容或改标记。

- 合并重复的准备与断言，移除来源对象身份和已退出的异步监听器合同。临时注入错误，核对取消后多调用模型、歧义 UID 被误删、委托遗漏字段等后果能否被单独发现。
- 保留并发、回滚、重试和真实图写入。乱序检查发现无关记录可耗尽词法索引额度。使用[独占库夹具](../../docs/40-deployment/development-environment.md#编写数据库测试)隔离跨事务用例，不依赖上一次运行的清理结果。

## 升级与回退

1. 先升级到提供 Python Host SDK **0.3.23** 的 Core，再安装依赖新接口的扩展。12 个新包中只有 Google Drive 仍声明支持主线的 0.3.22。回退时先恢复兼容的扩展包。扩展 Runtime 仍为 0.2.0。
2. 94 个 Core HTTP 路由和方法组合保留。普通关系响应、Python SDK 和 Agent 图工具统一使用 `from_block_id`、`to_block_id`。关系和图写入仍接受旧名，Peer 语义检索 v1 保留旧响应。已有客户端需核对[字段变化](../../.changes/relation-fields.changed.md)。
3. 自定义扩展应核对[配置更新](../../.changes/extension-config.changed.md)、[来源状态](../../.changes/source-instance.fixed.md)和[同步事件通知](../../.changes/agent-async-listeners.removed.md)。未验收仓外私有扩展。
4. 相对当前主线没有改动已接纳的迁移或表结构。25 个历史主线终点的升级通过。三个合并前的内部修订单独升级会失败，主线可复现。准备相关样本前先读[早期分支复现步骤](../../migrations/README.md#复现早期分支升级)。

## 验证

本机 `pdm run check`、`check:cli`、`check:extension-wheels`、宿主兼容、发布意图和迁移历史检查通过。提供本地测试服务后，离线 914 项、独占 PostgreSQL 17 开启账单测量 422 项通过，各跳过一项 Linux TCP_INFO。邮件含本机 Dovecot 共 124 项通过。模型使用合成样本，未操作生产、真实个人账号或付费模型。最新远端结果见 [PR 检查](https://github.com/InKCre/impl-py/pull/314/checks)。
