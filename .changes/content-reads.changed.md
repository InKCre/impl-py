普通读取和资源回读不再自动补取来源内容或提取文字。需要补取时，明确调用 `invoke_resolver_methods` 并设置 `materialize_missing=true`，可能写入数据或产生模型费用。读取保存的原件仍可能访问远端存储。已配置的采集、索引提取与整理任务继续运行。
