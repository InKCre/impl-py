用中文沟通。保留他人改动，遵守本机 AGENTS.local.md 的授权和数据保护要求。未经授权不操作生产或发布。

GPT 在设计、实现和评审功能时遵循 [InKCre 的设计原则](AGENTS.gpt.md)。

审计简化候选时，先追问删掉这项行为后谁会在哪一步失去什么。参见[从现象追到业务操作](docs/30-unit-tdd/business-pipeline-and-authority.md#从现象追到业务操作)。

<!-- svc:begin -->
## SVC

Use `svc --help` or `svc <command> --help`.

- `svc status`: inspect project state
- `svc dev`: manage declared development targets

If `AGENTS.local.md` exists, read it after this file. It is ignored local guidance; shared rules belong here.
<!-- svc:end -->
