# InKCre Python

非平凡维护从 SVC 工作流开始。运行前读取适用的本机指引并选择当前工作树的运行环境。保留现有工作和已发布的兼容路径。

- 共享数据库的变更走[迁移纪律](migrations/README.md)。开发和发版按[贡献指南](CONTRIBUTING.md)。
- [文档索引](docs/index.md)指向知识权威。在子树改动前读就近规则。共享改动由[共享文档工作流](.agents/skills/edit-svc-shared-docs/SKILL.md)交付。
- 日志、输出、提交和证据只保留当前目的所需的脱敏信息。疑似安全问题走[私下报告](SECURITY.md)。

<!-- svc:begin -->
## SVC

Use `svc --help` or `svc <command> --help`.

- `svc status`: inspect project state
- `svc dev`: manage declared development targets

If `AGENTS.local.md` exists, read it after this file. It is ignored local guidance; shared rules belong here.
<!-- svc:end -->
