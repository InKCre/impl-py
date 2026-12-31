# InKCre · Python SDK, MCP server and CLI

[InKCre](https://github.com/InKCre) is a self-hosted personal knowledge base for people, apps and AI agents.
Collect email, RSS feeds, notes and bookmarks. Connect what you learn across sources, keep the evidence behind a conclusion, and use it in another app or a new conversation.

[Self-host InKCre](https://inkcre.dev/self-hosted/) · [First collection](https://inkcre.dev/getting-started) · [Web app and clipper](https://github.com/InKCre/impl-ts) · [Connect an AI assistant](https://inkcre.dev/guide/sinks/chatgpt)

## Two newsletters, one source?

Two writers recommend the same study. Months later you want to cite it. Which claims came from the authors, and which came from the newsletters?

1. [Collect the linked articles](extensions/mail/docs/user/README.md#从一期刊物补采推荐原文) from an issue. You can also [set rules for selected newsletters](extensions/mail/docs/user/README.md#为选定刊物开启自动整理) to fetch or reuse originals as new issues arrive. Summaries are optional and require a configured model.
2. [Compare the originals](docs/30-unit-tdd/organization.md#单篇摘要与多来源综合). InKCre keeps the issue, the retrieved article and its summary separate. A synthesis can link back to the materials it used.
3. Give an assistant read access through the [Model Context Protocol (MCP)](docs/30-unit-tdd/mcp-sink.md). Try asking it this in a fresh chat.

> Trace this conclusion back to the original study. Show me the passage that supports it. Which reports rely on the same evidence? Flag anything you couldn't verify.

The assistant can search by keyword or meaning, follow relationships and read the saved material. Semantic search requires [an embedding configuration](docs/30-unit-tdd/multilingual-search.md). Saving new conclusions requires a separate, authorized operation.

## 你的资料还能做什么？

**整理旧邮箱，留住来信和附件。** 在装有 Mail 扩展和项目依赖的 Python 源码目录中，换成自己的文件路径，先预览一封邮件。

```sh
pdm run python -m extensions.mail.import_archive /path/to/message.eml
```

预览会列出解析结果和附件数量，不写入数据库。确认后按[邮件归档指南](extensions/mail/docs/user/README.md#导入本地邮件归档)导入 EML、MBOX 或 Maildir。以后读这批邮件，无需登录原邮箱。

**老朋友换了工作，上次谈到了哪里？** 保留新旧名片，在 [People](extensions/people/docs/global/index.md#从已确认的人物找到邮件和邀请) 里确认各个邮箱的使用时间。下次见面前，可以按同一个人查往来邮件和日历邀请。

**用邮件里的账单记账。** 把已取回的支付宝 CSV、微信 XLSX 等[账单附件交给记账扩展](extensions/accounting/README.md#账单导入与银行对账)。核对交易后生成凭证草稿，日后还可以从凭证追到账单行和原文件。

## 运行与开发

InKCre 的 Python 实现包括 [Core SDK](inkcre_core)、支持 MCP 的 [HTTP 服务](app)和 [`inkcre-cli`](cli)。你可以在自己的 Python 程序中直接使用 `inkcre_core`，也可以部署现成的服务。

这个仓库还维护共享数据库的迁移和[第一方扩展](extensions)。试用上面的例子前，请启用相应扩展并授予所需权限。

[自部署与维护](docs/40-deployment/README.md) · [CLI](cli/README.md) · [MCP 授权与排查](docs/40-deployment/mcp-sink.md) · [实现文档](docs/index.md) · [开发与测试](CONTRIBUTING.md#development-setup) · [启动与联调](docs/40-deployment/development-environment.md)
