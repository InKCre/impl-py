# ![InKCre · Python SDK, MCP server and CLI](.github/banner.svg)

**English** · [简体中文](README.zh-CN.md)　 [![GitHub Actions](https://github.com/InKCre/impl-py/actions/workflows/ci.yml/badge.svg)](https://github.com/InKCre/impl-py/actions/workflows/ci.yml)

**Run your own [InKCre](https://github.com/InKCre) server.** Collect email, feeds and notes in one personal knowledge base. Build with the Python SDK or give an AI assistant access to the sources through MCP.

[Self-host](https://inkcre.dev/self-hosted/) · [First collection](https://inkcre.dev/getting-started) · [Web app and clipper](https://github.com/InKCre/impl-ts) · [Connect an assistant](https://inkcre.dev/guide/sinks/chatgpt) · [Contribute](CONTRIBUTING.md)

## Two newsletters, one source?

Two writers recommend the same study. Months later you want to cite it. Which claims came from the authors, and which came from the newsletters?

1. [Collect the linked articles](extensions/mail/docs/user/README.md#从一期刊物补采推荐原文) from an issue. You can also [set rules for selected newsletters](extensions/mail/docs/user/README.md#为选定刊物开启自动整理) to fetch or reuse originals as new issues arrive. Summaries are optional and require a configured model.
2. [Compare the originals](docs/30-unit-tdd/organization.md#单篇摘要与多来源综合). InKCre keeps the issue, the retrieved article and its summary separate. A synthesis can link back to the materials it used.
3. Give an assistant read access through the [Model Context Protocol (MCP)](docs/30-unit-tdd/mcp-sink.md). Try asking it this in a fresh chat.

> Trace this conclusion back to the original study. Show me the passage that supports it. Which reports rely on the same evidence? Flag anything you couldn't verify.

The assistant can search by keyword or meaning, follow relationships and read the saved material. Semantic search requires [an embedding configuration](docs/30-unit-tdd/multilingual-search.md). Saving new conclusions requires a separate, authorized operation.

<details>
<summary>See a newsletter open in the InKCre web app</summary>

![Python Weekly in InKCre, with the issue contents on the left and a selected recommendation on the right](extensions/mail/docs/global/images/newsletter-reading-desktop.png)

</details>

## Start with data you already have

**An old mailbox.** With the Mail extension and project dependencies installed, preview an EML file from the repository root. Replace the path with your own.

```sh
pdm run python -m extensions.mail.import_archive /path/to/message.eml
```

Preview shows the parsed message and attachment count without writing to the database. [Import EML, MBOX or Maildir](extensions/mail/docs/user/README.md#导入本地邮件归档) to keep reading after the old account is gone.

**A contact who changed jobs.** Link their addresses in [People](extensions/people/docs/global/index.md#从已确认的人物找到邮件和邀请) to find correspondence and invitations across both.

**A statement in your inbox.** [Review statement rows](extensions/accounting/README.md#账单导入与银行对账) from supported Alipay CSV or WeChat XLSX attachments, then trace draft vouchers back to the original file.

## Develop in Python

The [Core SDK](inkcre_core) can be used independently. The [HTTP server](app) provides MCP access and the [CLI](cli/README.md) manages a deployment. This repository also owns database migrations and [first-party extensions](extensions). Enable the relevant extensions and grant the permissions each example needs.

Start with [Python 3.12 and PDM](CONTRIBUTING.md). Run `pdm run check` for offline checks. Use the [isolated development guide](docs/40-deployment/development-environment.md) for tests with real dependencies.

[Deployment](docs/40-deployment/README.md) · [CLI source](cli) · [MCP permissions](docs/40-deployment/mcp-sink.md) · [Implementation docs](docs/index.md)
