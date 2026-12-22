Agent 事件通知只支持立即返回的同步回调。`Thread.subscribe` 和 `AgentExtension.on_event` 不再执行异步回调。需要异步处理时，可用 `thread.subscribe(queue.put_nowait)` 交接事件，由订阅方管理队列容量、消费任务和退出。需要影响当前轮次时，请使用对应的执行钩子。
