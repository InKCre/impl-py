运行中的 Sink 只保留实例 ID 和当前配置，更新后不再持有包含旧凭据的启动记录。自定义 Sink 子类请用 `self.id` 读取实例 ID，用 `self.config` 读取当前配置。
