<a id="core-py-unit-design"></a>

# Python 实现设计

这里记录 Python 实现中需要跨文件理解的内部设计。跨 Peer 的产品行为和兼容合同在 [Hub](../_shared/20-product-tdd/)，精确字段和可执行规则由各文档所链接的代码、配置、schema 或测试维护。

| 要解决的问题 | 阅读入口 |
| --- | --- |
| 在代码里该由谁写图，如何组合事务，何时走 Peer 委派？ | [业务与事务边界](business-pipeline-and-authority.md) |
| 普通 REST、Peer inbound 与动态 Sink 分别向谁提供什么？ | [普通 REST 边界](rest-interface.md)、[MCP Sink](mcp-sink.md)、[Agent Query Sink](agent-query-sink.md) |
| 查询在哪里取候选，维护如何更新投影？ | [词法检索](lexical-retrieval.md)、[语义检索](semantic-retrieval.md)、[图导航](graph-navigation-retrieval.md) |
| 整理行为如何改变信息库，又怎样提供给 Agent 使用？ | [整理](organization.md) |
| Python 分发如何复用其他 Peer 已经写入的资料？ | [Capture](capture-extension.md)、[本地文件](local-files-extension.md)、[B 站收藏](bilibili-extension.md) |
| Python 分发如何采集或提供外部协议，哪些效果能一起提交？ | [CalDAV / CardDAV](caldav-extension.md)、[Mail](mail-extension.md)、[Memos](memos-extension.md)、[RSS](rss-extension.md)、[Twitter](twitter-extension.md) |
| 安全边界在哪一层落实？ | [Python App 安全边界](security-model.md) |

安装或调用入口见 [Python SDK](../../inkcre_core/README.md)、[CLI](../../cli/README.md)、[扩展](../../extensions/README.md)和[部署](../40-deployment/README.md)。物理子树中的反复踩坑点以最近的 `AGENTS.md` 为准。
