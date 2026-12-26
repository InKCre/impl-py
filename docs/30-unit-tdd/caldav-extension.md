# CalDAV 日历、任务与回写

原生账户、集合与对象身份决定同步与权限。共享保存的日程和任务可独立查看；客户端账号与外部服务器不因此取得部署权限。同一信息在日历读取和任务工具里的展现应保持原义。

## 导入本地日历、任务和联系人

启用并配置 CalDAV 扩展后，可从本机将已有的 UTF-8 iCalendar (`.ics`)、vCard (`.vcf`) 或 vdir 目录导入指定 DAV 集合。在本机 Core 源码 checkout 中准备 Python 环境（`bash scripts/automation/repository_check.sh prepare core`），核对目标集合的 DAV 地址、原有 `inkcre` DAV 账号和密码。建议先从无敏感内容的测试资料开始。

默认执行在线预览，只向所选集合发送 PROPFIND 和 GET，比较原生 UID 与已存在的正文。预览和实际导入分别运行，首次 DAV 登录时服务端可能初始化默认集合。一次命令指定一个集合。例如将事件、任务、联系人分别导入 `calendar`、`tasks`、`contacts`：

```bash
pdm run python scripts/import_dav.py --collection https://peer.example/caldav/inkcre/calendar/ /private/export/events
pdm run python scripts/import_dav.py --collection https://peer.example/caldav/inkcre/tasks/ /private/export/tasks.ics
pdm run python scripts/import_dav.py --collection https://peer.example/caldav/inkcre/contacts/ /private/export/contacts.vcf
```

在确认预览和目的地后，给相应命令加 `--apply` 才会创建新资源。密码通过交互终端隐藏输入，自动化可由调用进程设置 `INKCRE_DAV_PASSWORD`。使用 HTTPS，或本机回环 HTTP。工具不接受 URL 内的凭据，不跟随重定向，也不使用环境代理。

文件可以包含多张 vCard、多个 VCALENDAR 或同一 VCALENDAR 中多个 UID。目录中的 `.ics`、`.vcf` 文件会递归读取，其他 vdir 元数据文件会跳过。不同 UID 拆成独立 DAV 对象，同 UID 的重复事件主条目和例外，以及其时区定义保存在同一个对象中。多个输入中有相同 UID 时，只合并相同日历元数据下无冲突的组件。每条资源都需要非空原生 UID。缺失 UID、相同 UID 的不同正文、无效格式或无法确认无损解析（例如部分 vCard 4.0 URI 写法）都会报告错误，不自动补齐或重写资料。源文件校验失败时，整批不提交。

输出按 UID 显示 `create`（预览计划创建）、`skip`（目标已有相同 UID 和内容）、`conflict`（已有不同内容、集合类型不支持或目标地址冲突）、`created`（创建并核对回读）和 `failed`（请求或回读未确认成功）。比较保留组件边界和原生属性值，允许折行及不同属性之间的顺序变化。差异无法确认等价时报告冲突，保留源文件和目标原文。日志含原生 UID，请将其作为私有资料保管。

实际写入使用由 UID 派生的稳定文件名和 `If-None-Match: *`，现有地址和 UID 都由 DAV 服务端检查，导入工具不会覆盖、删除或新建集合。其他无冲突对象仍可创建。网络中断、冲突或失败时命令返回非零退出码，已确认创建的对象会保留。重新预览和运行可以跳过已存在的相同对象。若创建后的回读内容存在差异，需核对原文件和 DAV 对象，再决定如何人工处理。

## Nextcloud 异步回写

本地受理与远端成功可分别失败。异步回写以原账号及条件校验远端对象，无法确认时核对最新版本，不将冲突静默覆盖。等待回写和远端拒绝要保留原资料与可恢复的本地输入。

遇到短暂网络故障或 HTTP 500、502、503、504，当前作业等待 1 秒，最多再尝试一轮，仍受 60 秒作业时限约束。PUT 结果不明时先读回原地址。若远端已是目标正文且返回强 ETag，直接确认成功。若远端仍是已确认的版本，则用读回的强 ETag 重试。初次创建未送达时仍用 `If-None-Match: *`。412 或远端独立修改、删除会停止写入。

已失败的作业不会自动重新入队。后续编辑或手动重试遇到结果未知的历史写入时，若远端正文精确命中该次写入，也可以用读回的强 ETag 继续写。已知冲突只有在双方正文完全一致时才能恢复。无法核验时需要对账。

在绑定目标 Core 的运维进程中调用 `await extensions.caldav.writeback.retry_writeback(job_id)`。传入当前失败的回写 Job ID。返回新 ID 后查新 Job 的 `state.result`，只有 `applied` 表示确认成功。返回 `None` 表示没有排入新任务，应先确认原任务是否仍为该资源当前的失败记录。

## 多端同步

服务端负责条件写入、持久化及增量下发。验收时核对 GET 的正文和强 ETag，并从旧令牌发起 REPORT 检查变更。客户端决定何时拉取、如何处理冲突和何时更新本地视图。某个 Apple 进程读到资源不代表提醒事项已应用。客户端同步成功也不能证明本地修改已上传。

- 对已存在的单个资源执行 PUT 时，若既没有 If-Match 也没有 If-None-Match，返回 428。客户端应先 GET 并核对远端改动，再用当前强 ETag 提交仍需保留的编辑。使用旧版本或以 If-None-Match: * 重建已有资源，仍返回 412。两种拒绝都不会覆盖已有数据。
- 单资源 PUT 成功且服务端保存的字节与请求正文一致时返回 ETag。正文经过规范化或沿用既有正文时，客户端可用 GET 取回保存后的正文与 ETag。观测事件仍记录保存后的版本，可用 `put.etag_returned` 核对当次 PUT 响应是否已提供 ETag。[RFC 4791 §5.3.4](https://www.rfc-editor.org/rfc/rfc4791#section-5.3.4)
- 新建或修改单个 VTODO 时，若无拆分存储的属性，且 UTF-8 请求与校验后正文仅有内容行顺序或折行差异，保留提交的 CRLF 正文。PUT 直接返回强 ETag，便于客户端在回读前再次编辑。无需迁移已有任务。需要修正正文、分离属性或沿用旧版本时，仍以实际保存的字节决定能否返回验证器。
- [DAVx⁵ 4.5.22-ose](https://github.com/bitfireAT/davx5-ose/blob/v4.5.22-ose/core/src/main/kotlin/at/bitfire/davdroid/sync/SyncManager.kt#L322-L462) 先上传本地修改。已有文件名却缺少 ETag 时，它可能无条件更新，遇到 428 就中断该列表。排查时关联同一资源上次成功 PUT 的 `put.etag_returned`、之后的回读和 `conflict.condition=missing`。已缺版本又有本机编辑时，先保留本机差异再核对远端。改回 412 会让此版本客户端放弃本机编辑。
- 查看 `caldav.exchange` 中 PUT 的 `conflict.condition`，区分缺少条件（missing）、仅限新建（create）、指定版本（version）、通配符（wildcard）及其他形式（other）。对可解析的小型单任务，用 `if_match`、`conflict.request_version` 和 `conflict.current_version` 分别核对客户端基准、请求正文摘要和拒绝时的服务端版本。相同请求可据此关联重试。旧日志缺少 `if_match` 不能单独证明请求未带条件。
- `conflict.differing_fields` 是双方差异，不一定是手机用户刚做的编辑。`schedule_fields` 区分 due、dtstart 和 vtimezone，`description_change` 标记请求相对服务端新增、移除或改写备注属性。双方完成时间只在可解析为 UTC 时记录。普通事件不含具体标题、备注、原始时间表或自定义属性名。
- 小型单任务的变化类别单独标记创建时间（`creation-time`）、日历制式（`calendar-scale`）和修订序号（`sequence`）。其余未分类属性统一记为 `other`。这些类别均不附带属性的值。
- 已通过条件检查的 VTODO 若只改变修订时间、生成软件标识或显式声明默认公历，保留已有正文和资源 ETag，不产生 Nextcloud 回写。排序、提醒、日期和未知字段均可能承载用户意图，仍会保存。过期写入和重复创建仍返回 412。
- 重复 PUT 的请求字节与保存结果相同时，响应直接返回 ETag，集合令牌不变。若字节不同，服务端不给出 PUT 验证器，改为推进集合令牌。持旧令牌的客户端可以在下一次 `sync-collection` 中重新取得该任务的地址和当前 ETag。使用新令牌再次同步时，未修改的任务不再列出。这给客户端提供了重新取回版本的机会，无法恢复已在本机被覆盖且从未上传的编辑。
- 服务端在 PostgreSQL 内按集合保留最近 16 个已下发版本的成员指纹。连接同一数据库的实例在重启或切换后仍可按令牌报告新增、变更和删除。当前 v2 令牌仍可用，无法核验的旧令牌返回 `403 valid-sync-token`，客户端应重新获取清单。升级前只存于内存的旧历史仍可能触发一次重读。
- 在 `caldav.exchange` 中看 `inkcre.caldav.sync`。空令牌成功记为 `initial`，携带令牌成功记为 `incremental`。仅当 403 明确包含 `valid-sync-token` 时记为 `invalid-token`。其下的 `rejection_reason` 区分前缀不识别、格式错误、版本被拒和未分类。版本被拒本身无法证明快照已淘汰。
- 对格式合法的令牌，用 `inkcre.caldav.path_key` 和 `inkcre.caldav.sync.request_token_key` 在此前 PROPFIND 或 REPORT 的 `inkcre.caldav.sync.returned_tokens` 中查找同一对摘要。每次最多保留 32 对，超过时标记 `returned_tokens_limited`。事件不记录令牌原文。摘要命中说明该版本曾在该集合下发，无法区分同类客户端的不同设备。
- `calendar-query` 按资源和依赖的版本复用正文。无关联属性的规范日历可直接使用已序列化的内容。简单组件过滤只需识别组件行，时间范围等复杂条件保留完整解析。对照同一集合 REPORT 的 `inkcre.caldav.cache_hits` 和 `inkcre.caldav.cache_misses`，按过滤前扫描的资源数计，未命中包括不能缓存的外部附件。比较耗时时同时核对成员、ETag 和过滤结果。

### 只读复盘被拒的任务

部署开关 `OBSRV__CALDAV_CONFLICT_PRIVACY` 默认开启。开启时只允许加密快照，未配公钥就只记录脱敏差异。需要复盘时，先确认当前观测后端的访问权限和保留期。在诊断机的私有目录生成独立 P-256 密钥，仅将 PEM 公钥配置为 CalDAV 的 `conflict_public_key`。私钥不得发送到服务端。保护开启时移除公钥可停止后续快照采集，旧记录仍按后端保留期过期。降级到不接受此配置项的版本前先移除它。

```sh
umask 077
openssl genpkey -algorithm EC -pkeyopt ec_paramgen_curve:P-256 -out private.pem
openssl pkey -in private.pem -pubout -out public.pem
```

若明确允许观测后端保存双方原文，在目标 Peer 设置 `OBSRV__CALDAV_CONFLICT_PRIVACY=false` 并重启。此时忽略公钥，只有独立的 `caldav.conflict` 事件可通过 `inkcre.caldav.conflict.plaintext` 记录两份正文。所选后端为 Loki 时，有权读取对应日志的人可以看到任务标题、备注及其他日历内容。普通日志保持原策略，无需开启全局外部内容。恢复默认值仅影响后续记录。

只处理现有单条 VTODO 的 412、428。双方都必须通过单任务解析。请求上限 32 KiB，服务端正文上限 32 Ki 字符。两份正文序列化为 UTF-8 JSON 后合计不超过 23 KiB 时，按上述设置使用 JWE（ECDH-ES、A256GCM）或明文，独立写入所选观测后端的 `caldav.conflict` 事件，不转发给 OTLP。普通事件的 `conflict.snapshot` 可为 encrypted、plaintext、too-large 或 failed。前两个值表示快照已生成，日志队列或后端故障仍可能丢失事件。未启用或未进入单任务解析时没有快照标记。采集失败不改变拒绝状态。

按 `path_key` 和两份版本摘要从同一次请求查出 `caldav.conflict`，将单个事件的 JSON 或一行 Loki 内容保存为 event.json。在仓库根目录使用诊断机上的密钥解密到一个新目录。对明文事件省略第一个参数 `/private/path/private.pem`。工具会核对两份摘要，不访问网络，也不会提交写入。

```sh
pdm run python scripts/read_caldav_conflict.py /private/path/private.pem /private/path/event.json /private/path/comparison
```

对照 `current.ics`（当时的服务端）与 `request.ics`（被拒的提交）。结果可能包含私密内容，请勿直接导入或粘贴到公开日志。没有客户端基准正文时无法确定所有差异由哪端引入。旧事件不能补录。

## 任务重复保存与版本回退

同步序号 `resync` 保存在日历资源块的 JSON 中，仅参与集合发布指纹。旧数据缺省为零，零值不写入。无需修改数据库表或预先重写资源。排查时可对照 `caldav.exchange` 的 PUT 记录，重点看 `if_match` 与 `version` 相等且 `put.etag_returned` 为假的任务，核对之后的增量读取、重新取回的版本和下一次写入条件。

0.6.4 及更早版本的严格读取器不接受新增字段。升级时先停用共享该库的旧版读写实例。若需降级，暂停写入，在绑定目标库的新版 Core 运维进程执行 `await extensions.caldav.graph.remove_resync_markers()`，再次执行确认返回 0，再切换插件版本。该操作在 DAV 写锁内移除同步序号，可能触发一次增量重读，保留任务正文、资源 ETag 和 Nextcloud 绑定。

## 单次修正任务完成时间

用原 DAV 账号 GET 目标任务，核对 UID、内容、是否曾重新打开和实际完成时间。要补回一次勾选或纠正重做操作留下的时间，向**原资源地址**发 PATCH。每次只处理一条，使用刚核对过的强 ETag。完成时间由调用者提供。可参考冲突日志中的请求时间，但日志不能替用户决定最新意图。

```http
PATCH /caldav/inkcre/tasks/example.ics HTTP/1.1
Authorization: Basic <原 DAV 凭据>
If-Match: "<GET 返回的强 ETag 值>"
Content-Type: application/json

{"completed_at":"2026-12-14T15:32:11+08:00"}
```

只接受带时区、精确到秒的时间。服务在同一个写事务中检查版本，把 VTODO 的 STATUS 设为 COMPLETED、PERCENT-COMPLETE 设为 100、COMPLETED 设为指定的 UTC 时间。其余内容沿用当前资源。204 返回保存后的 ETag，读回核对即可。已有 Nextcloud 绑定按原规则异步回写，204 只确认本地结果。

缺少 If-Match 返回 428，通配符、弱标签或多个版本返回 400，版本变化返回 412。重新 GET 并核对后再决定是否修正。已删除的资源不会重建。已取消、重复、多人调度、非任务或包含多个主体的资源不适用，返回 409。
