内置 Agent 按任务保存会话。Python 的 `Thread` 不再支持订阅、插话、排队追问、主动分叉、摘要配置或写入自定义记录，移除 `AgentExtension` 的调用拦截和共享的 `ThreadPersistenceBackend`。使用这些接口的脚本须先迁移。对工具的访问限制要落实在绑定或工具本身。读取旧快照、等待下一轮以及处理已完成批次的用法见 `docs/30-unit-tdd/business-pipeline-and-authority.md` 中的「Agent 的任务与历史」。扩展热加载不受影响。

问答、整理和媒体解读不再自动调用模型生成摘要。`max_model_calls_per_turn` 限制线程直接发起的对话调用，不涵盖工具内部调用、供应商重试和总费用。小窗口模型可能拒绝长任务，可缩小输入、分批执行或换用更大窗口。Python 脚本请移除 `compaction` 和 `max_lines` 参数，改用 `max_chars` 控制首屏，按 `next_offset` 拼接工具输出。新快照从 `messages` 读历史，旧快照仍可恢复原分支与已保存的摘要。
