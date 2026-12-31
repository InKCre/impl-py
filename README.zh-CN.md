# ![InKCre · Python SDK, MCP server and CLI](.github/banner.svg)

[English](README.md) · **简体中文**　 [![GitHub Actions](https://github.com/InKCre/impl-py/actions/workflows/ci.yml/badge.svg)](https://github.com/InKCre/impl-py/actions/workflows/ci.yml)

用 **Python 服务**自部署 [InKCre](https://github.com/InKCre)，把邮件、订阅和笔记收进同一个个人知识库。你的应用可以直接使用 Core SDK，AI 助手可以通过 MCP 核对原文。

[自行部署](https://inkcre.dev/self-hosted/) · [首次采集](https://inkcre.dev/getting-started) · [Web 应用与剪藏](https://github.com/InKCre/impl-ts) · [连接 AI 助手](https://inkcre.dev/guide/sinks/chatgpt) · [参与开发](CONTRIBUTING.md)

## 两封邮件都提到同一项研究，算几份证据？

1. 从一期订阅邮件[补采推荐原文](extensions/mail/docs/user/README.md#从一期刊物补采推荐原文)。也可以只给选中的刊物[设置自动整理规则](extensions/mail/docs/user/README.md#为选定刊物开启自动整理)。生成摘要需要配置模型。
2. [对照原件和综合结论](docs/30-unit-tdd/organization.md#单篇摘要与多来源综合)。推荐语、原文和摘要各自保留，你可以看清两位作者的不同解读。
3. 通过 [MCP](docs/30-unit-tdd/mcp-sink.md) 授予助手读取权限，另开一次对话，试试这样问。

> 这条结论出自哪项研究？请引用原文，指出哪些报道引用了同一个来源，标出还无法核实的地方。

助手可以按关键词或语义检索、沿关系查找并阅读资料。语义检索需要[配置嵌入模型](docs/30-unit-tdd/multilingual-search.md)。写回结论要单独授权。

<details>
<summary>查看 Web 应用里的订阅邮件阅读界面</summary>

![左边是 Python Weekly 本期目录，右边显示选中的推荐内容](extensions/mail/docs/global/images/newsletter-reading-desktop.png)

</details>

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

按[贡献指南](CONTRIBUTING.md)准备 Python 3.12 与 PDM，运行 `pdm run check` 做离线检查。需要真实依赖时，使用[隔离开发环境](docs/40-deployment/development-environment.md)。

[自部署与维护](docs/40-deployment/README.md) · [CLI](cli/README.md) · [MCP 授权与排查](docs/40-deployment/mcp-sink.md) · [实现文档](docs/index.md) · [参与贡献](CONTRIBUTING.md)
