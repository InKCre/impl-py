# InKCre

[English](README.md) · **简体中文**

**收藏过的东西，搜一次就能找到。**

InKCre 把 RSS 文章、邮件、GitHub Stars、X 书签、Telegram 消息和笔记收进你自己部署的一个 PostgreSQL 数据库。你可以在网页上一起搜，也可以接上 Claude、ChatGPT 等支持 MCP 的 AI，让它替你去找。关键词搜索不需要 AI 模型，也不需要 API 密钥。

[用 Docker 试一试](#用-docker-试一试) · [能收哪些内容](#能收哪些内容) · [让 Claude 或 ChatGPT 来查](#让-claude-或-chatgpt-来查) · [什么时候该选别的工具](#什么时候该选别的工具)

## 记得内容，不记得标题

> 有个人受够了自己运维 Postgres，把小网站都换成了 SQLite。我是在哪儿看到的？

搜 `sqlite postgres`，第一条结果就是：

> **Some notes on starting to use Django**
>
> …After having a bad experience trying to operate Postgres and not being able to understand what was going on, I decided to run all of my small websites with SQLite instead…
>
> [jvns.ca](https://jvns.ca/blog/2026/01/27/some-notes-on-starting-to-use-django/)

标题里两个词都没有，翻收藏夹是翻不到的。InKCre 存下了全文和原文链接，所以能找到。照下面的步骤做，你会得到同样的结果。

## 用 Docker 试一试

需要 Docker、[uv](https://docs.astral.sh/uv/) 和几分钟时间，不用编译。公开镜像是 amd64 版，还没有在 Apple 芯片等 ARM 机器上测试过。

**1. 启动 InKCre**

```sh
mkdir inkcre && cd inkcre
curl -O https://raw.githubusercontent.com/InKCre/impl-py/main/docker-compose.yml
export INKCRE_CORE_IMAGE=ghcr.io/inkcre/impl-py:stable
docker compose up -d --no-build --wait core postgrest
```

硬盘较慢时，首次启动可能在数据库还没建好时就停下，并提示 `postgres-1 is unhealthy`。稍等一会儿，重新运行最后一条命令即可。

**2. 收一个博客**

```sh
uv tool install inkcre-cli
inkcre-cli connection set local --input-json '{"base_url":"http://127.0.0.1:8000","jwt_secret":"local-development-jwt-secret-at-least-32-bytes"}'
inkcre-cli extension select inkcre/rss --distribution python --version 0.3.1 --source-repository https://github.com/InKCre/impl-py
inkcre-cli extension enable inkcre/rss
inkcre-cli source create --type extensions.rss.atom.Source --input-json '{"nickname":"Julia Evans","config":{"feed_url":"https://jvns.ca/atom.xml"}}'
inkcre-cli source collect 1
```

如果订阅源是 RSS 2.0 格式，类型换成 `extensions.rss.rss.Source`。文章收进来后，过一两分钟就能搜到。

**3. 在浏览器里搜**

先告诉 InKCre 浏览器用哪个地址访问它：

```sh
docker compose exec core python scripts/configure_peer_runtime.py --peer-id 00000000-0000-4000-8000-000000000002 --http-public-base-url http://127.0.0.1:8000
```

打开 [app.inkcre.dev/settings](https://app.inkcre.dev/settings)，新增一个连接。浏览器询问是否允许访问本地网络时，选择允许。

| 字段 | 填写 |
| --- | --- |
| 连接名称 | 随便起 |
| PostgREST 地址 | `http://127.0.0.1:3000` |
| JWT 签名密钥 | `local-development-jwt-secret-at-least-32-bytes` |

保存后回到首页，搜 `sqlite postgres`。同一篇文章会出现两条结果，打开 `text <…>` 那条可以读全文。网页端暂时还不能显示订阅条目本身和原文链接，通过 MCP 接入的 AI 两样都能拿到。

这里用的是开发密码，端口也只对本机开放。如果打算长期保存资料，或者要从别的设备访问，请在第一次启动前换掉 `POSTGRES_PASSWORD`、`CORE_DATABASE_PASSWORD`、`POSTGREST_DATABASE_PASSWORD` 和 `JWT_SECRET`。

## 让 Claude 或 ChatGPT 来查

InKCre 自带 MCP 服务器。接上之后，AI 可以搜索你的资料、阅读找到的内容，再顺着关联往下查，你不用每次手动翻笔记、复制粘贴。用下面的命令把 Claude Code 接到刚才的环境：

```sh
TOKEN=$(openssl rand -hex 32)
inkcre-cli sink create --type core.mcp.v1 --input-json "{\"nickname\":\"mcp\",\"config\":{\"pat\":\"$TOKEN\"}}"
inkcre-cli sink enable 1
claude mcp add --transport http inkcre http://127.0.0.1:8000/sinks/1/mcp --header "Authorization: Bearer $TOKEN"
```

这个令牌能访问全部资料，请像密码一样保管。ChatGPT 需要公网 HTTPS 地址，见 [ChatGPT 接入指南](https://inkcre.dev/guide/sinks/chatgpt)。

## 能收哪些内容

| 来源 | 以后能搜到什么 | 需要准备 |
| --- | --- | --- |
| [RSS 和 Atom](https://inkcre.dev/guide/sources/rss) | 条目，以及网站允许抓取时的全文 | 订阅地址 |
| [邮件](https://inkcre.dev/guide/sources/mail) | 邮件、订阅刊物、联系人和附件名，可连 IMAP，也可导入旧的 mbox、Maildir 和 EML 文件 | IMAP 账号或导出的文件 |
| [GitHub](https://inkcre.dev/guide/sources/github) | 你的 Stars 和 Star 列表 | GitHub 令牌 |
| [X（推特）](https://inkcre.dev/guide/sources/twitter) | 你的书签，以及你回复那条推文写下的备注 | X 开发者应用 |
| [Telegram](https://inkcre.dev/guide/sources/telegram) | 你发送或转发给自己机器人的消息 | 机器人令牌 |
| [笔记](https://inkcre.dev/guide/sources/memos) | 用兼容 Memos 的应用写下的内容 | 兼容 Memos 的应用 |
| 日历和通讯录 | CalDAV、CardDAV 应用里的日程、任务和联系人 | 支持 DAV 同步的应用 |
| B 站 | 你自己收藏夹里的视频资料 | 已登录的浏览器 |

[浏览器扩展](https://github.com/InKCre/impl-ts)可以剪藏网页和选中的文字。每个来源都是独立的[扩展](extensions/)，用到哪个装哪个，也可以自己写。

## 什么时候该选别的工具

- **想要好用的书签或稍后读应用，还要有手机版。** 看看 [Karakeep](https://github.com/karakeep-app/karakeep)、[Linkwarden](https://github.com/linkwarden/linkwarden) 或 [wallabag](https://github.com/wallabag/wallabag)。InKCre 解决的是内容散在好几个平台、没法一起搜的问题。
- **想找个地方写笔记、整理笔记。** 用 Obsidian 或 [Memos](https://github.com/usememos/memos)。InKCre 可以接收兼容 Memos 的应用写下的笔记。
- **想让编程助手记住项目规则。** 写进 `AGENTS.md` 或 `CLAUDE.md` 就好。
- **需要备份。** InKCre 不保证完整复制任何账号的数据，原来的导出文件请留好。

## 使用前要知道

- InKCre 还在积极开发，安装时需要会用命令行。
- 按意思搜索（不必记得原词）需要你另外配置嵌入模型，可以用本地模型，也可以用云服务。
- 一套部署适合一个人，或互相信任的一小群人。它不会把不同用户的资料隔开。

## 部署与开发

[部署和维护](docs/index.md) · [命令行](cli/README.md) · [扩展](extensions/README.md) · [参与贡献](CONTRIBUTING.md) · [讨论区](https://github.com/orgs/InKCre/discussions)

本仓库包含 InKCre 的服务端、命令行工具和 Python 扩展，代码采用 [GPL-3.0](LICENSE) 许可证，部分扩展有自己的许可证。
