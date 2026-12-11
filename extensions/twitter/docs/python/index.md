---
description: Twitter Python 分发的宿主要求、公共地址、授权配置与采集参数。
---

# Core 运行与配置

Python 分发在所选 Core 上提供 x-monkey 归档协议与自托管账户页、Bookmark Source 及 Twitter
Resolver。连接 x-monkey 不要求 Web 分发；需要 Web Setup 或阅读界面时，再选择兼容的 Module
Federation 分发。用户工作流由本扩展的 **global** 文档说明。

Python 分发要求 Python `>=3.12,<3.13` 和 Core Host SDK
`>=0.3.12 <0.4.0`。选择精确分发、启用意图和实际运行属于相应 Peer；扩展配置与账号状态由部署共享。

## 公共地址与生命周期

在执行该能力的 Core Peer 配置
`http_public_base_url`，使用浏览器或脚本实际可访问的 HTTPS 基址。Setup 由此产生
`/twitter/auth/callback` 和 `/twitter/x-monkey` 地址，x-monkey 账户页位于后者的
`/account`；所有地址保留部署路径前缀。不要使用 PostgREST 地址代替 Core 地址，也不要把预览环境地址作为其他部署的默认值。

启用 Python 分发后才会注册 Source、Resolver 和 HTTP 路由；停用撤回入口，不删除已保存的图信息。Web 独立启用不会让离线 Core 执行采集，安装状态也不等于实际运行状态。多 Peer 可以具备采集能力，但同一 Source 不应配置重复的采集计划。

## 扩展配置

下表是 `TwitterExtensionConfig`
的实际字段，通过既有扩展配置管理接口修改。OAuth 向导会同时维护相应账号状态，优先使用向导配置官方后端。

| 字段                            | 默认值     | 用途                                                            |
| ------------------------------- | ---------- | --------------------------------------------------------------- |
| `backend`                       | `official` | `official` 使用 X OAuth 用户授权；`twikit` 使用账号登录。       |
| `client_id`、`client_secret`    | 空字符串   | 官方 OAuth 应用的 Client ID/Secret，不是 API Key/Secret。       |
| `email`、`username`、`password` | 空字符串   | `twikit` 登录所需账号信息。                                     |
| `totp_secret`                   | `null`     | `twikit` 可选 TOTP 秘密。                                       |
| `api_language`                  | `en-US`    | 传给 `twikit` 客户端的请求语言。                                |
| `proxy`                         | `null`     | 传给 `twikit` 客户端的代理；当前官方 OAuth 客户端不读取此字段。 |

保存 OAuth 应用会把 `backend` 设为 `official`。如果应用变更会影响已有账号或待完成授权，setup
API 要求显式
`confirm_account_reset`；配置指纹改变会清除不再匹配的账号和授权事务。不要盲目确认重置或直接编辑持久 state 来绕过它。

官方后端把账号 token、user
ID、handle 和续期状态保存在扩展 state；账号授权属于整个扩展，不属于某个 Source。官方客户端使用当前授权刷新 X
token，供应商拒绝授权时标记需要重新连接。凭据及授权链接不应进入日志或截图。

`twikit` 在实际采集时登录，使用 `data/extensions/twitter/twikit_cookies.json`
作为运行实例的 cookie 文件。该路径需要可写并保护其中的会话数据；它不是共享 info-base 的账号状态，也不会自动在多个 Core 之间同步。OAuth 向导不能代替这套账号登录配置。改变后端或账号后应在正常生命周期中停用并重新启用，以结束旧的本地客户端。

## setup API 与认证边界

运行人员或 Agent 可通过既有 Peer HTTP 方式调用下列 Core 路由。setup API 要求 Peer JWT
Bearer；CLI 当前没有专用 OAuth 设置命令。

| 方法与路径                               | 作用                                                                    |
| ---------------------------------------- | ----------------------------------------------------------------------- |
| `GET /twitter/setup`                     | 读取 callback URL、可用 x-monkey 基址和账号连接状态。                   |
| `PUT /twitter/setup/oauth-app`           | 提交 `client_id`、`client_secret`，必要时明确 `confirm_account_reset`。 |
| `POST /twitter/setup/oauth-transactions` | 创建十分钟有效的授权事务，返回供用户打开的私有授权链接。                |
| `POST /twitter/setup/oauth-transaction`  | 以 `transaction_id` 读取该事务结果。                                    |
| `DELETE /twitter/setup/account`          | 断开扩展当前连接的 X 账号，不删除已采集信息。                           |

用户仍需在 X 页面批准正确账号，浏览器回调为
`/twitter/auth/callback`。新建授权会替代此前未完成的尝试；替换应用或账号会影响所有 Bookmark
Sources。

x-monkey 的
`/twitter/x-monkey/api/v1/session`、`/twitter/x-monkey/api/v1/archive/query`、`/twitter/x-monkey/api/v1/archive/submit`
使用协议专用 Cookie，与以上 Bearer 路由分开。首次连接从 Core 自托管的
`GET /twitter/x-monkey/account` 开始：用户在可信部署页面输入现有
`JWT_SECRET`，页面用 WebCrypto 在浏览器内签发 60 秒的普通 Peer JWT，并以同 Origin
`Authorization: Bearer` 和 JSON `{}` 请求 `POST /twitter/x-monkey/session`。该路由复用
`require_peer_jwt`，要求 Origin 精确匹配 Core 且 JWT 不带
`session_use`。Core 为相同完整 Peer 权限签发带 `session_use=twitter_archive`
的会话 JWT，Cookie 路径不构成降权。Cookie 为 Secure、HttpOnly、SameSite=None，要求正式链路使用 HTTPS；普通 Core 保护路由不读取它。

连接路由返回 `200 SessionResponse` JSON 和 Cookie。页面随后请求
`GET /twitter/x-monkey/api/v1/session`，确认 `authenticated=true` 后才显示
**Connected**、Peer 与到期时间；不能只凭 POST 成功认为浏览器已接受 Cookie。

账户页用随机 nonce 限定脚本，CSP 的 `connect-src 'self'`
只允许同源请求。它不持久化或经网络发送密钥，不加载第三方脚本，不接受任意回跳；密钥输入与签名由该部署提供的页面拥有，只应信任自己确认的 HTTPS 页面。页面被篡改时，本地签名不能保护输入。用户完成后返回脚本再次检测。可选的 Web
Setup 仅展示 `x_monkey_base_url` 和账户页普通链接，不参与签名或凭据传递。Web 分发的 Host SDK 范围为
`@inkcre/core >=0.4.0 <0.5.0`，Python Host 范围保持不变。

## x-monkey 寿命配置

`TWITTER_X_MONKEY_JWT_LIFETIME_SECONDS` 是 Core 环境配置，不是扩展 JSON 配置字段。默认 `604800`
秒，即 7 天，只接受正整数。首次连接与续签使用同一配置；有效协议请求在剩余期限不超过当前配置寿命的一半时续签。

此值是以后签发 token 的默认期限，不是 JWT 准入上限；降低它不会撤销仍有效的既有 token。它与普通 Core 签发使用的
`JWT_DEFAULT_LIFETIME_SECONDS` 分开。没有额外 PAT、refresh
token、会话表或从首次授权计算的绝对上限。断开只清理当前浏览器 Cookie，不能撤销复制的 JWT；部署更换原有 JWT_SECRET 后按既有机制失效。

## Bookmark Source 与采集参数

Source 类型为 `extensions.twitter.bookmark.Source`，Source
config 当前为空对象。普通采集通过既有 Source Job 执行，参数如下：

| 参数           | 默认值  | 实际行为                                                                                                       |
| -------------- | ------- | -------------------------------------------------------------------------------------------------------------- |
| `result_limit` | `40`    | 整数，5–100，作为本次一页请求的结果上限。                                                                      |
| `full`         | `false` | `false` 时按 `latest_tweet_id` 截断本页旧书签并更新主书签游标；`true` 时不截断，并将下一页位置记到 Job state。 |

每次 Job 只请求一页，不自动提交后续 Job；`full`
不等于完整回填。历史回填使用独立的 `source backfill` Job：

| 参数 | 默认值 | 实际行为 |
| --- | --- | --- |
| `skip` | `0` | 跳过当前书签序列前多少条，0–10000；跳过仍需要向供应商读取。 |
| `limit` | `200` | 最多保存多少条主书签，1–1000。 |
| `page_size` | `50` | 每页最多读取多少条，1–100；最后一页按剩余预算缩小。 |

例如 `inkcre-cli source backfill 3 --input-json '{"skip":200,"limit":200,"page_size":50}'`
读取当前序列第201–400条。遇到没有下一页就结束，不保证供应商一定返回足量历史。书签序列在执行中发生变化时，位置不构成固定快照；检测到重复帖子、重复游标或带游标的空页会报错停止。

回填逐页提交，Job 结束时在 state 报告 `scanned`、`saved`、`pages`、`exhausted` 与 `next_page`，这些计数只覆盖已处理成功的页面；`saved` 是本次选中并保存的主书签数，不代表新增 Block 数，也不是 API 计费凭据。该 state 不是逐页持久化的恢复检查点。失败前已提交的页面保留，显式重跑从头开始，可能再次产生 API 费用。回填不推进 Source 的 `latest_tweet_id`，也不创建 Cron。分页位置和 Source 游标是运行状态，不应当成账号配置手工重置来排查授权故障。外部请求失败与数据库写入失败不能被报告为成功采集。

Bookmark 采集与 x-monkey 提交保存原生媒体元数据。已有媒体可以随后通过下文的保存接口归档字节。
设置扩展配置的 `media_storage_id` 后，Bookmark 采集、显式回填和 x-monkey 提交会为本批可获取的 X 图片与 MP4 提交保存 Job，目标可以是可写 Storage 或池。图、采集游标与 Job 一起提交。下载和外部写入由 Job 执行，失败详情保留在 Job 状态中，已提交的元数据和成功副本可以继续读回。留空时只采集元数据。
词法索引维护独立执行，不在 submit 或 collect 中隐式完成。

持久内容由 Twitter 自有共同模型拥有，x-monkey 固定 DTO 在适配边界转换。官方 API 和 Twikit 只投影当前支持的字段，不保存全部原始响应。

## 保存已有图片或视频

向启用了 Twitter Python 分发的 Core Peer 发送 `POST /twitter/media/materialize`，用普通 Peer JWT 作为 Bearer 凭据。
JSON 传入 `media_block_id`（信息库中的 `extensions.twitter.media.v1` Block ID）和 `target_storage_id`（可写 Storage 实例或池的 ID）。
例如 `{"media_block_id":125,"target_storage_id":41}`。

成功返回 `content_block_id`、实际存放字节的 `storage_id`，以及表示首次保存或已有副本的 `status`（`created` 或 `existing`）。
原生媒体记录通过 `content` 关系连接到该图片或视频 Block。再次保存同一媒体会直接返回已有副本，即使本次指定了另一个目标。

图片使用已记录的 `pbs.twimg.com/media/` 地址。视频和 GIF 使用已记录的 `video.twimg.com` MP4，
选择符合要求的最高码率变体。Core 通过 HTTPS 获取完整文件，限时 30 秒、限量 64 MiB，并检查字节格式。
只有 HLS、源站要求登录、地址失效或超出限制时，接口返回失败，可在问题解决后重试。
