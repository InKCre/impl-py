Agent 注册工具时从处理器唯一的 Pydantic 参数生成 Schema。任务之间仍各自持有独立的参数说明。新线程用同一次查询读取 Agent 定义和模型声明的上下文上限。OpenAI 兼容接口直接传送工具参数和结果中的中文，减少转义占用。自定义工具请移除 `input_model_factory` 和 `cache_by_input_model`，由当前处理器验证与所选资料相关的字段。
