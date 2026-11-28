# Tasks

按任务在 `tasks/<task>/packet.md` 记录目标、范围、当前结论、未决事项和下一步。新任务可以直接建这一个文件。交付、协作或恢复确实需要独立查阅时，再拆出设计、计划或验收记录。SVC 方法见本机已安装的 `svc-task-packet` 技能。

**查决定和证据时看任务发生的时间与对象。** 指定账号、PR、环境或一次操作的授权只在原范围内使用。记录验证过的提交、环境、实际操作与可观察结果，并区分通过、跳过、受阻、已合并、实际部署和成功的空操作。凭据原值不进入记录。

情况有变时先更新拥有事实的文件，再改 packet 的当前结论，保留能解释决定的历史证据。可复用的产品合同、实现边界与部署步骤分别归入[项目文档](../docs/index.md)。查今天的行为先从那些入口和当前实现开始；通常的源码或文档搜索排除 `tasks/`。

已交付的[异步事务迁移](https://github.com/InKCre/impl-py/tree/edd96e6ef2bc37828860df21af8943e68d38b0c2/tasks/async-database-boundaries)、[开发关闭流程](https://github.com/InKCre/impl-py/tree/edd96e6ef2bc37828860df21af8943e68d38b0c2/tasks/development-lifecycle-experience)、[初期 Heroku 自托管](https://github.com/InKCre/impl-py/tree/edd96e6ef2bc37828860df21af8943e68d38b0c2/tasks/heroku-self-hosting)与[可观测性基础](https://github.com/InKCre/impl-py/tree/edd96e6ef2bc37828860df21af8943e68d38b0c2/tasks/observability-foundation)可在固定提交中查看。
