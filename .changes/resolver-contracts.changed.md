解析器继承同一读取方法时共享参数校验模型。MCP 和 HTTP 仍按具体解析器展示方法，Agent 可用 `resolver` 的 `describe` 按需查看参数。扩展可通过 `Resolver.local_methods` 保留仅在本地使用的方法，补全参数类型时也维持原有的调用范围。
