# CalDAV / CardDAV 扩展

`inkcre/caldav` 提供共享部署内的日历、任务和联系人读写。Radicale 3.8.3 拥有 DAV
发现、XML、过滤、重复规则和原生内容校验；扩展拥有配置认证、图映射、事务、
Resolver 和 Host 生命周期。协议层不使用 Radicale 文件存储，不另外建立 DAV 数据库。

## 信息权威与复用

字段与独立内容的取舍遵循[共享图设计原则](https://github.com/InKCre/docs/blob/main/20-product-tdd/knowledge-capability-contract.md#block-and-relation-boundaries)。

| Resolver | Block 内容 | 关联 |
| --- | --- | --- |
| `extensions.caldav.collection.v2` | `path`、DAV `props`、`published` | 出向 `member` Relation 发布资源 |
| `extensions.caldav.calendar.v2` | `href`、含正文和提醒文案的 `remainder` | 指向附件和相关对象 |
| `extensions.caldav.contact.v2` | `href`、`remainder` | 指向独立电话、邮箱、备注、URL 和媒体 |

`remainder` 是剔除图拥有属性后的原生内容。名称、日期、状态、重复规则、时区和未知扩展属性
仍属于对应对象；完整 iCalendar/vCard 由剩余字段与当前 Relation 目标组合生成，不另存可写全文。
事件系列与单次例外保留在同一资源，组件以类型、UID 和完整 RECURRENCE-ID 属性定位，包含值类型
与 TZID；提醒中的独立内容另以 VALARM 顺序定位。

VEVENT、VTODO、VJOURNAL 的正文及 VALARM 的提醒文案默认由资源拥有。独立复用的 DESCRIPTION
可以由关系目标拥有，Resolver 在读取时用目标值补全对应组件。DAV 编辑其他字段时沿用原关系，改写
该正文或文案时改为资源自己的值。词法检索通过资源的 Resolver 读取完整正文。
TEL、EMAIL、URL、NOTE 以及 vCard 的 DESCRIPTION 使用普通 `core.text.v1`
Block。PHOTO、LOGO、SOUND、ATTACH 的内嵌字节使用配置的可写存储目标，默认使用 PostgreSQL。
内容 Block 保存实际成员 ID 和指针，沿用 `core.image/audio/video/pdf/file.v1` 等语义 resolver。
按声明 MIME、字节签名、通用 file 的顺序分类。URI 形式的媒体使用文本 Block 保存原地址，
不自动联网下载。其他能力可以直接读取、处理、引用这些内容，不需要先解释整张名片或日程。

出向 Relation 内容使用 `caldav:property:` 加 JSON，其字段为 `component`、`alarm`、`name`、
`params`、`group`、`position`、`representation`、`media_type`。它独占属性所属组件、协议参数、
标签、顺序和编码方式，目标 Block 独占值。组件内的 position 按属性名分别从零计数；允许删除后
存在空位，但不允许重复位置。存在同名 native 属性与图属性时明确拒绝，不能选一个掩盖冲突。

RELATED-TO 优先指向同集合中 UID 唯一匹配的资源 Block；目标尚不存在或有歧义时指向保存原 UID 的
文本 Block，不猜测实体。后续 DAV 写入和启动迁移会重新解析同集合引用，因此先创建子任务也能在
父任务出现后形成真实 Relation。目标退出集合后，已有引用仍指向该信息对象。

手机更新在当前资源内按组件、属性名、表示方式和值匹配原有目标；只改标签或顺序不重建内容。
不同值创建新的内容并更换 Relation，避免改写其他对象已经引用的旧事实；不按号码或内容在全库
隐式合并对象。共享内容的图修改与 PostgreSQL blob 的原地修改会影响全部引用者。
外部对象以不可变版本发布，更新时写入新字节地址并更新图指针。集合摘要通过图指针识别
外部媒体变更。新增或直接修改图的 Peer 必须遵守上述语法及资源路径、UID 的领域约束。

DAV DELETE 只撤销 `member` 发布；删除集合将其 `published` 设为 false，并撤销成员发布。
资源、内容及其他图的引用继续存在，可以在信息库中阅读和复用。此版本不自动回收未被引用的旧值，
也不把撤下同步等同于彻底删除个人信息；需要彻底删除时应由信息库删除命令明确选择对象。

已有的 v2 日历 DESCRIPTION 关系通过一次维护操作迁移。暂停旧版 DAV 写入者后，从带新版代码的
源码 checkout 运行 `pdm run python -m scripts.migrate_caldav_descriptions` 预览计数，再加
`--apply` 执行。一次事务把独占属性和值移回对应组件并移除旧关系。只有独占一个属性且无其他
图关系或 Source 引用的文本 Block 才会退役。已共享的目标保留原关系，后续通过原目标补全正文。
已失去属性关系的历史文本缺少归属依据，继续留在信息库。迁移保留根 Block ID、其余关系和
Nextcloud 回写元数据。受影响集合的同步令牌会更新。

迁移更新了资源版本。词法检索会跳过对应的过期投影，直到[词法维护](lexical-retrieval.md)
刷新。部署时安排一次 `core.feature_retrieval.lexical.maintain_automatic.v1` 维护，使用现有内容
刷新索引，并用正文片段检索确认命中原日历资源。按维护报告中的 `next_after_block` 继续到本轮结束。

v1 解码器保留。扩展启动时在写事务内按 resolver 检查是否存在 v1 集合或资源。只有发现 v1 才装载全图，
并在同一事务将旧记录提升到 v2，保留根 Block ID、外部关系、路径、凭据与发布状态。失败时整体回滚。
随后新出现的 v1 资源在 DAV 写入加载并改变其集合成员时提升。升级后导出格式可能规范化、
ETag 可能改变，客户端重新扫描；不承诺原始输入字节不变。降级到只理解 v1 的旧分发不受支持。

路径相对于 `/caldav/`，principal 固定为 `inkcre`。集合的 sync-token、ctag 与 ETag 共用带版本的依赖摘要。PostgreSQL 在同一读快照内批量计算成员、资源以及属性关系和实际图依赖的摘要，Core 结合集合身份和属性生成协议值。Nextcloud 回写记录中的远端 ETag 与 Job 元数据不影响摘要。改变资源 ETag 所依赖的正文序列化规则时，应更新集合摘要版本，避免客户端沿用旧令牌。

相同 token 返回空变化，未识别的 token 返回 `403 DAV:valid-sync-token`。首轮空 token REPORT 枚举成员并返回资源各自的 ETag；仅读取集合令牌的 PROPFIND 不枚举成员。升级期间客户端可能需按现有流程重新枚举一次。单条资源 ETag 仍由合成后的协议内容计算。

## 事务与并发

FastAPI 在认证和有界读取请求后，使用 AnyIO 工作线程调用 WSGI。Storage 的
`acquire_lock` 经 `anyio.from_thread.run` 进入同一事件循环上的 graph UoW。
外部媒体在事务中按已持久化指针读取，写入新对象后再保存属性引用。
响应在事务提交后返回。取消会等待仍运行的线程，异常通过 UoW 回滚数据库事务。

命名空间 `extensions.caldav.v1` 的 PostgreSQL 事务 advisory lock 在不同 Python
Peer 之间串行化 DAV 写入，并保护还没有行可锁的新集合／资源身份。写事务依次锁定
受影响的集合根、成员关系及资源根、属性关系、语义 Block 和实际 PostgreSQL blob，并在锁定后读取值。
根与语义 Block 的 FOR UPDATE 阻止并发外键引用插入。Relation 和 blob 行锁覆盖普通 Peer
直接修改关系与字节的路径。ETag 由本次合成的完整协议内容计算，不以根时间戳代表媒体新鲜度。新增集合以及路径／UID 唯一性的
写入仍须遵守该扩展契约和命名空间锁，不能靠任意原始图写入绕过业务校验。

读事务采用 REPEATABLE READ，通过同一个已提交快照分次读取 Block 和 Relation，无需获取命名空间锁。
PROPFIND 使用同一快照发现资源并渲染属性。事务内的图快照只负责协议执行，退出写事务时提交差量，不是第二份持久权威。
本地 ETag 检查和最终写入在同一个锁范围内。

Radicale 的 PUT 校验当前 ETag；扩展另外在 MOVE 的写锁内校验源 ETag，过期或缺失时返回
412。首次并发发现可能重复请求默认集合创建，Storage 拒绝替换已存在集合，防止覆盖数据。
集合整体覆盖 PUT 被关闭；普通集合属性修改和单资源替换仍受支持。

集合发现按路径读取发布元数据。单资源读取和 REPORT multiget 按成员关系及 href 查询资源，
然后读取这些资源引用的属性。集合 ETag 和同步 token 从 PostgreSQL 读取固定长度摘要。集合查询和首次同步仍遍历成员。
全属性 PROPFIND 的导出长度与 GET、HEAD 共用当前 ETag 对应的导出。首次读取或摘要变化时重新生成，其余读取复用进程内缓存。缓存最多保留 128 项，键和导出文本合计 8 MiB，超出单项上限的导出直接返回。
普通集合 Last-Modified 在数据库聚合成员根的更新时间。

写请求在条件判断前锁定对应的集合、对象和语义依赖。更新已使用 v2 的资源时，如果提交内容可复用原有引用，
且数据库确认集合中没有待提升成员或指向集合外的引用，只需保存目标资源及其属性。子任务完成或撤销完成时保留已解析的父引用。
需要校验 UID 冲突或重新解析 RELATED-TO 时，以成员根和相关属性关系完成核对。
写入目标资源及需要重绑的引用时保留其他成员的属性和附件，集合中仍存在的 v1 成员按旧格式读取并提升。
资源 DELETE 会遍历受影响的集合，MOVE 会遍历来源和目标集合，集合 DELETE 锁定并撤下所选集合及其子集合。
扩展启动仍会扫描全部 DAV 根，以提升旧版本记录。

## 路由与配置

`Extension.api_dependencies()` 选择协议自有认证。DAV 请求使用 HTTP Basic，
用户名固定为 `inkcre`；每次读取共享 `password` 配置，空值拒绝访问。只有认证后的
principal 通过 WSGI `REMOTE_USER` 传入，客户端不能提供此身份或覆盖 SCRIPT_NAME。
请求体最多 16 MiB，单资源最多 8 MiB；载荷和认证信息不进入协议调试日志。

`caldav.connection.v1` 使用 Peer JWT，只返回公共基址组成的服务地址和用户名。
普通 DAV 凭据不能读取该管理接口。所有路由通过 Extension Host 发布与撤销；
停用不删除图，重新启用不重建已有集合。

Radicale 要求返回 `Last-Modified`，当前使用 DAV 根记录的时间；普通 Peer 编辑关联文本、关系或 blob 不一定改变该时间。它不是完整组合内容的准确修改时间。同步与条件写入必须使用从完整内容计算的 ETag；只依赖日期的客户端未验收，可能漏判共享内容变化。若后续需要支持此类客户端，应先为所有共享依赖建立可可靠聚合的修改时间，不能以读取时刻代替。

## Nextcloud 异步回写

CalDAV 默认只读写 InKCre。写入迁移元数据前，先升级使用同一信息库的全部 CalDAV Peer，包括只读 Peer。旧扩展会拒绝包含该元数据的图。升级到支持图事务入队的 Core 后，按集合显式配置 `nextcloud_writeback.collections`。键是本地集合路径（例如 `inkcre/example`），值是以 `/` 结尾的原始 Nextcloud HTTPS 集合 URL。指定的执行 Peer 需通过 `INKCRE_NEXTCLOUD_CALDAV_USERNAME`、`INKCRE_NEXTCLOUD_CALDAV_PASSWORD` 提供源账号和应用密码。凭据只用于该绑定的 URL，客户端关闭重定向。

迁移时保留成功导入对象的本地 `href` 与内容 UID，在 `GraphContent.nextcloud` 记录 `collection_path`、`collection_url`、原始 `href` 和带引号的源强 `etag`。批量导入和 v1 图规范化只写入信息库。新建于已启用集合的 DAV 项目无需预先有源 ETag。已有本地资源需要显式迁移基线才能参与。绑定按来源固定。同一集合内更名后，后续内容编辑仍写入原 URI。重配 URL 不会改写旧资源的回写目标。

对已绑定日历或任务的 DAV PUT，CalDAV 在写入图的同一事务提交 `inkcre.caldav.nextcloud-writeback.v1` Job。执行器等提交后读取当前资源，核对提交时的内容摘要，再在事务外发出 PUT。连续本地编辑可合并原先尚未发出的版本，后续 PUT 使用前一个已完成任务确立的远端强 ETag。新建使用 `If-None-Match: *`，已存在项使用 `If-Match`。对相同内容的重复 DAV PUT 没有新任务。DAV MOVE、DELETE、CardDAV、直接图编辑和正常导入都不会触发回写。源拉取或删除同步不属于该功能。

Job 的 `state.result` 记录 `applied`、`conflict`、`transport_error` 等结果。在远端确认 PUT 成功却没返回强 ETag 时，执行器仅在同一个 URI 读到完全相同的字节且响应带强 ETag 时接纳新基线。412、无法核验结果或 HTTP 失败保留本地编辑，并阻断该资源后续任务。恢复需要先停用受影响绑定、确认在途任务已结束，从源核对内容、原 URI 和当前强 ETag，再按已确认的内容重新建立该资源的基线。新建需要确认原路径空缺。下一次实际 DAV 内容改动才产生新任务。只需停止回写时，保留可读取该元数据的新扩展并撤销集合绑定。若需降级到旧扩展，先停止回写并清除图中的回写元数据。

## 验证依据

`tests/extensions/caldav/` 的离线 codec 用例验证固定格式。发布路由、图适配、条件写入、事务回滚和并发由独占 PostgreSQL 用例验证，可运行 `pdm run test:database tests/extensions/caldav`。macOS／iOS 原生客户端互操作仍按真机验收执行。

这些脚本可辅助检查字段往返、Resolver 读取、ETag 冲突、提交回滚、MOVE、成员并发、凭据撤销，以及共享内容、迁移和引用保留。

需要核验 Android 字段映射、离线同步或端侧拒绝上传时，走[手机用户指南](../../extensions/caldav/docs/global/android.md)。脚本通过不能覆盖设备的日历／联系人实现，也不能证明大型集合的行为。复查当时已验证的设备、PR 和版本时看[验收记录](../../tasks/documentation-entry-audit/historical-evidence.md#caldav-真机与共享图验收)。
