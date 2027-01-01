# Changelog

Core release notes start from the current `0.1.1` baseline. Earlier repository history remains available in Git.

<!-- towncrier release notes start -->

## 0.42.3 - 2027-01-01

### Fixed

- 修复大批文件正文读取失败后短时间内重复下载的问题。按文件版本延后重试，慢批次保存进度，支持按存储暂停自动词法和增量媒体索引。 (#retry-files)


## 0.42.2 - 2027-01-01

### Fixed

- 修复维护任务的早期跳过样本遮蔽后续失败、MCP 遗漏语义与媒体任务报告，以及关闭 OTLP 时操作丢失错误信息的问题。按阶段和原因汇总全部诊断，按任务关联上游调用，区分任务完成与部分失败。运维可查受限格式的上游请求号，MCP 仅返回脱敏摘要。 (#diagnostics)


## 0.42.1 - 2027-01-01

### Changed

- 支持为自动词法、语义及媒体索引配置数据库容量阈值。Jupyter 和 draw.io 文件优先索引可读文字，避免对嵌入图片和绘图编码进行分段。 (#index-capacity)

### Fixed

- 词法和媒体索引在每批处理内复用远端读取连接，已知超出整件读取上限的 WebDAV 引用会在请求前报告超限。多个语义索引配置有积压时轮流处理，避免媒体导入长期阻塞文本检索更新。
  修复一份原件包含空字符时同批词法索引全部回滚的问题，保留原件和检索词边界。 (#index-remote-reads)


## 0.42.0 - 2027-01-01

### Added

- 可用 core.files 配置上传文件、导入文件和 ZIP 解出文件的默认写入存储，支持外部写入池和重复上传复用。文本分段可在单独部署中选择 halfvec 存储，检索时仍按单精度计算距离。 (#compact-files)


## 0.41.0 - 2027-01-01

### Added

- WebDAV Storage 支持使用部署连接按版本读取远端原件，保留自管 UUID 对象读写。新增 core.files.folder.v1 解释目录成员。 (#webdav-references)


## 0.40.7 - 2027-01-01

### Fixed

- Python App 对请求校验失败记录路由模板、首个已声明字段路径、错误类别与错误数，排除输入、未知键和校验消息。 (#http-validation)


## 0.40.6 - 2026-12-31

### Fixed

- 交互检索和后台索引的原件读取失败通过 source.read_failed 事件进入观测后端，默认日志设置下也能关联操作、对象和原因。 (#source-read-events)


## 0.40.5 - 2026-12-31

### Fixed

- 原件读取失败保留 HTTP 状态以及网络、大小、格式等诊断。媒体索引状态支持按原因分页定位 Block 和重试时间，查询无需重读原件或调用模型。 (#source-diagnostics)


## 0.40.4 - 2026-12-31

### Fixed

- 修正 MP4 动图被识别为音频的问题，媒体索引对重复的 HTTP 403、404 和 410 延长重试间隔并保留既有样本。 (#media-source-recovery)


## 0.40.3 - 2026-12-31

### Fixed

- 分段语义索引写回时跳过并发更新中的目标，避免与词法补检、块和关系更新相互等待，保留同批其余结果。 (#semantic-target-locks)


## 0.40.2 - 2026-12-31

### Fixed

- 中文多词检索可以跨标题和正文匹配。通用文件补入可解码的文本，原件读取失败时保留文件名检索并自动重试。结果页、关系和图检索复用已有文件名和同版索引标题，减少对原件的重复读取。
  超出 PostgreSQL 全文向量容量的长文仍可按完整正文查找，不再阻塞同批资料。 (#retrieval-content)


## 0.40.1 - 2026-12-31

### Fixed

- 修复 Heroku Managed Inference 返回 Cohere 多语言模型的 Bedrock 标识时，文本向量索引和查询因回执校验失败而不可用的问题。 (#heroku-embedding-receipt)


## 0.40.0 - 2026-12-31

### Added

- MCP 扩展帮助支持按函数查看参数和返回类型。类型较多时默认先列出全部可用函数，可按需展开完整定义。 (#extension-help)
- 文件支持按页读取 Unicode 文本、查看编码和行数。识别 ZIP 时会核对目录，避免将普通压缩包认作 Office 文档。 (#file-text)


## 0.39.2 - 2026-12-30

### Fixed

- 合并 MCP 文本索引状态查询，避免单次请求同时借用大量数据库连接。可用 DATABASE_POOL_LIMIT 为每个 Core 进程限制池内连接数。 (#lexical-connections)


## 0.39.1 - 2026-12-29

### Fixed

- 修复 PostgreSQL 18 在升级已有关系及写入普通关系名时可能提前执行 JSON 转换的问题。已安装 0.39.0 的实例也需要运行本次迁移。 (#pg18-bindings)


## 0.39.0 - 2026-12-29

### Added

- 词法、向量和媒体特征统一由 `POST /retrieval/features`、MCP `query` 和检索程序 `features(...)` 查询。图检索沿关系追溯出处，混合检索由程序组合两者。移除旧词法和语义端点及其 Peer 能力，检索程序仅公告 v4。升级时需执行数据库迁移、同步更新客户端与脚本、重新开始会话。启用媒体索引后由 Core 自动维护，百炼调用按提供商的人民币预算计费。 (#media-retrieval)


## 0.38.0 - 2026-12-29

### Added

- 新增单扩展、按块范围授权的 MCP 入口 `core.mcp-extension.v1`。扩展必须明确支持受限程序，专用入口不提供全库检索或通用块读取。原有 MCP 入口权限不变。Core SDK 0.3.24 同时支持按关系筛选、分页读取和只取指定 JSON 字段。 (#scoped-extension-mcp)


## 0.37.0 - 2026-12-29

### Added

- 扩展宿主的 Block 仓储新增按入边目标集合和来源 Resolver 读取的去重分页能力，按来源块 ID 倒序翻页。Core SDK 升级至 0.3.23。 (#incoming-block-page)
- 支持按月计费的 Heroku 多语言向量模型和自动维护的分段索引。启用后，既有资料、新增资料和有向关系随库内变更更新，语义和混合检索可定位命中片段。现有单向量配置继续沿用原来的维护方式。 (#managed-semantic-search)


## 0.36.0 - 2026-12-27

### Added

- 支持指定向量配置进行多语言检索，按批准的资料分批建索引。可选本地 E5 模型，受管计费试验在发出请求前预占预算。 (#multilingual-search)


## 0.35.2 - 2026-12-27

### Fixed

- Python SDK 通过 model_copy 更新检索游标或页长时，使用新请求指定的位置和条数。资源、图邻域与日志列表统一从本页最后一条记录继续读取，保留时间戳相同的记录。 (#retrieval-page-copy)


## 0.35.1 - 2026-12-27

### Fixed

- 跨 Peer 的词法和语义检索会把游标交回执行查询的 Peer 校验，解决 Python 转发到 Rust 后第二页被误拒的问题。无效游标仍返回 422，不会被当作空页。词法、语义和混合检索共用分页逻辑，原有游标可继续使用。 (#retrieval-peer-cursor)


## 0.35.0 - 2026-12-27

### Added

- 观测查询可以沿游标续读 PostgreSQL 和 Loki 的后续记录，保留同一时间点的多条记录。Loki 的常规查询响应过大时会自动减小页长。 (#observation-pages)
- 词法、语义、融合检索和 MCP 图邻域均可翻页。支持逐个来源续查、读取分组目标的全部命中证据以及调整路径探索范围。外部检索按结果体积自动分页，翻页不改变来源声明的检索范围。

  检索脚本新增全局融合、条件扫描和图结果分页、长文本分段读取与关系续查。图扩展使用全部输入种子，融合保留全部命中和图证据。客户端可通过检索程序 v3 能力识别新接口。升级后旧快照需要新建检索会话。 (#retrieval-pages)

### Fixed

- 同一资料关联多个整理任务时，先发起、后结束的媒体解释任务不会再因只检查最近五条候选关系而把新的重试请求误标为暂缓。 (#media-retry)


## 0.34.1 - 2026-12-27

### Fixed

- MCP 词法查询可同时请求最多 50 条本地结果和每个外部来源最多 20 条结果，较大的本地上限不再导致来源参数校验失败。 (#mcp-source-limit)


## 0.34.0 - 2026-12-27

### Added

- 新增可选按需调度，空闲时停止固定查库，按事务提交、定时规则和作业超时唤醒。外部写入方可用已认证的 Peer 接口提示核对。 (#on-demand)


## 0.33.1 - 2026-12-26

### Changed

- 启用数据库流量指标后，MCP 诊断可按请求、工具和已注册扩展函数查看 PostgreSQL 接收字节数与重复调用次数。 (#mcp-traffic)


## 0.33.0 - 2026-12-26

### Added

- 检索程序的 `Query.expand()` 现可逐跳选择出边、入边或双向，默认仍沿出边查找。请在新建会话中使用 `direction` 参数。 (#graph-expansion)
- 新建检索会话可用 `Hit.paths()` 从单个 Block 精确匹配指定的关系序列，每个终点返回一条完整路径和匹配路线总数。超出本轮边预算时返回错误。 (#graph-paths)

### Changed

- 图扩展、传导和逐点读边复用参数化查询，减少批量读取邻居时构造 SQL 的开销。保留每个节点的访问顺序和原有的边预算。 (#graph-frontier)

### Fixed

- 修复大量平行关系遮住较早路径造成的漏报。连通分组和替代历史按层批量读取关系，在刚好读完预算内的全部关系时也能正确报告完整结果。 (#graph-navigation)
- MCP 连接异常现在按调用来源、传输和协议错误分类，可区分隧道探测与工具调用，并关联邮件搜索的阶段耗时。 (#mcp-transport)


## 0.32.1 - 2026-12-25

### Fixed

- Peer 启动时并行准备已启用扩展的 wheel，并在独立进程中批量安装。激活前并行校验选定分发，共用一次 Registry 配置读取，复用已保存的相同配置契约。恢复期间扩展状态查询仍返回未就绪，并在数据库就绪后附带选定版本和运行状态。ChatGPT 发布核验等待已启用扩展以选定版本运行，超时会列出仍待恢复的扩展。

  启动安装先校验 pip 计划，拒绝替换既有 Core 依赖。批量解析失败时隔离出错的扩展，在状态中报告脱敏原因，其余扩展继续恢复。配置契约按 JSON 类型比较。ChatGPT 发布核验在 Core 启动进入失败阶段时立即退出，并列出已报告失败的扩展。

  Preview 与 ChatGPT 自部署核验按启动阶段和已处理扩展数续等。连续无进展时退出，运行时失败立即报告。

  发布核验增加可配置的总等待上限。启动安装只接受带 SHA-256 的 wheel 并强制校验，写入失败后逐扩展恢复。多 wheel 解析失败次数受批次预算限制。
- 跨区域部署的 `/readyz` 复用专用连接，通过一轮数据库往返完整检查契约漂移。
  数据库探测默认最多等待 5 秒，可用 `READYZ_TIMEOUT_SECONDS` 调整。超时返回 HTTP 503 及 `probe_timeout` 原因。
  超时或关停时会中断仍在等待网络响应的探测连接，下一次探测可以重新连接。


## 0.32.0 - 2026-12-25

### Added

- 新增 `GET /extensions/{namespace}/{name}/status`，可经接入 Core 读取目标 Peer 上单个扩展的选择与运行状态。

### Fixed

- Peer 运行时未就绪或暂停执行时返回的 503 现在带 `Retry-After`，客户端可据此稍后重试。


## 0.31.2 - 2026-12-25

### Changed

- CalDAV 冲突快照默认受保护，允许部署单独放开原文对照，普通日志仍按原策略处理。


## 0.31.1 - 2026-12-25

### Fixed

- MCP 请求可逐次关联 HTTP、工具与资源读取。记录脱敏的失败阶段、错误码和批量部分失败，区分无命中与来源不可用。 (#mcp-diagnostics)


## 0.31.0 - 2026-12-25

### Added

- 新增经过 Peer JWT 鉴权的 `POST /files`，将最多 16 MiB 的请求体保存为 Core 文件块，并复用同名、同媒体类型、同内容的上传记录。

### Fixed

- MCP 读取文件和附件时返回元数据与可显式读取的资源 URI。解压支持通过 `content` 关系引用附件，扩展函数可省略无必填字段的参数，解压密码错误附带重试指引。


## 0.30.0 - 2026-12-24

### Added

- MCP Sink 可按扩展授权只读或写入。扩展程序通过两个工具按需提供类型存根，写脚本整段提交或全部不生效。
  脚本可以生成 15 分钟内有效的免登录下载链接，文件由 Peer 的 `/downloads` 提供。
- MCP Sink 可授权 Core ZIP 解压。支持 ZipCrypto 和 WinZip AES，输出可追溯到原 ZIP 的文件块。密码只通过动作专用参数传入。
- 个人账单默认按状态、待处理原因和对方汇总，提供按需明细和日期或凭证 ID 批量记账。
- 会计扩展新增中国个人账簿模板，以及微信、支付宝、美团和建设银行账单的校验导入、跨来源对账、分类预览与草稿凭证生成。

### Changed

- 新导入的 GnuCash 原件存为 Core 文件块，可从凭证经通用工具打开。旧导入回执仍可读取原件。

### Fixed

- Core ZIP 解压结果标明完整性。解压文件缺失时，可重新提交密码补齐。
- 个人账单对账保留已有凭证的归属，待处理行可指定对应流水、独立入账或忽略。自有账户互转、基金赎回到账和后补合并扣款可核对并补原始资料。重叠账单预览显示可确认的最新导出状态。
  美团月付消费与同日同额的银行还款分别入账，补导银行流水时也无需确认两者的关系。


## 0.29.0 - 2026-12-24

### Added

- InfoBase SDK 支持沿有向关系过滤、分组和精确聚合。解释器可关闭块及关联关系的向量索引，同时保留全文检索。 (#info-base-aggregation)
- 新增只读检索程序及相应 HTTP、MCP 和 Agent 入口，支持从特征命中取种子、沿关系结构扩展或传导、融合和过滤。调用方可限制扩展读边数，每个结果保留至多 8 条理由。部署可为传导选择决策模型，配置不可用时按规则传导。 (#retrieval-program)
- InfoBase 图仓储支持在一次查询中读取指定资料、按关系选中的成员和它们的出边。
- InfoBase 图仓储支持按指定目标、关系内容和源解释器读取入边对应的块。
- 关系精确聚合支持多组过滤条件，入边查询支持按内联 JSON 文本范围选择资料。

### Changed

- MCP `query` 和 Agent `retrieve` 改用 `features` 选择词法与语义特征，返回融合分数及命中理由。MCP 继续提供 Source 结果与词法索引覆盖信息。 (#retrieval-program)
- 批量写入资料块与关系时直接返回按输入顺序排列的已持久化行，减少大型导入的 ORM 对象构造和写入开销。

### Fixed

- MCP 词法检索空结果显示当前范围内的索引覆盖数量，按条件浏览可直接分页取标签。新增工具耗时和批量统计。自动维护仅剩未改动的 HTTP 403、404 或 410 失败块时降低重试频率。 (#mcp-retrieval)
- 检索程序在模型候选准备失败时按规则继续，仅统计已发出的模型调用。词法和语义检索统一报告缺失索引表或列，图遍历按前沿批量读取关系和相似度。 (#retrieval-program-fallback)


## 0.28.0 - 2026-12-21

### Added

- - Agent 运行时支持转向和追问、会话分支、上下文压缩以及可分页读取的持久化工具输出。
- 视频媒体解释在 `focal_block.facts` 中显式提供抽样关键帧总数 `sampled_keyframe_count` 与 `ocr_status`（`extracted`、`partial`、`no_visible_text`、`unconfigured`、`failed`、`reused`），并在提示词中区分 OCR 抽样完成度与逐帧全片覆盖。

### Fixed

- 支持 `core.openai-responses.v1` 方言执行音频转写（`transcription`），并将 `ImageResolver` / `AudioResolver` 对齐至规范 `AIManager.ocr()` 与 `AIManager.transcribe()` 能力且支持 `refresh` 与 OCR 空文本哨兵过滤。
- 自动媒体解读对明确弃权及永久远端/解码错误记录版本绑定暂缓标记（带并发删除/编辑保护），避免定时批次无限空转并支持 `retry_deferred` 重扫；同时为 `inkcre-cli` 增加 `organization interpret [--recompute]` 命令。


## 0.27.1 - 2026-12-21

### Fixed

- Extension 管理请求在目标 Peer 无法执行时返回 503，响应无法确认时返回 502。请求到达目标 Peer 后，保留扩展管理返回的业务错误状态和说明。
- 匿名读取公开引用时，支持提取主区内渲染的 Markdown 正文，例如公开拉取请求的开篇说明。
- 视频关键帧按区域比较画面变化，能保留屏幕录制中的局部变化。近似重复画面仍会被抑制，OCR 与媒体解读沿用各自的帧数上限。


## 0.27.0 - 2026-12-21

### Added

- Organization 可按归档集合的规则选择直达引用、补采原件，并为已取得的所选原件排队摘要。Python Host SDK 0.3.19 增加新归档块的整理任务入口。

### Fixed

- 媒体解读 Job 支持通过 `after_block` 和 `next_after_block` 逐批处理积压，即使前一批全部失败也能继续。远端 HTTP 失败诊断会区分 403 和 404，失败原因只记录状态码。


## 0.26.0 - 2026-12-20

### Added

- Core 支持通过指定 AI 模型转写音频与识别图像文字，并支持草拟 Markdown。统一的媒体解读覆盖图片、音频与视频，提供自动 Job、显式 Job 和 Peer HTTP 入口。视频 Agent 通过通用 Resolver 分页读取字幕、转写与画面文字，通过图工具写入解读及修订关系。忠实文本和解读均可独立检索。OpenAI Responses 可用现有视觉模型进行文字识别。


## 0.25.0 - 2026-12-20

### Added

- Python Host SDK 0.3.18 支持 Resolver 读出引用和 Source 补采指定原件。Organization 可以独立展开引用，或按正文版本生成单篇摘要。 (#344)

### Removed

- 移除数据库中的 AI 协议目录及其 Python ORM 模型。保留 Provider 协议标识、配置和模型关系，由各 Peer 的本地适配器校验配置。数据库升级后，回退旧 Core 需要恢复迁移前备份。 (#346)

### Fixed

- 官方 Demo 在数据库迁移版本相同且仅内置目录有差异时，会自动同步目录并复检，避免新增内置项阻塞后续发布。 (#345)


## 0.24.0 - 2026-12-20

### Added

- Core Host 0.3.17 支持仅读取没有关联属性的集合成员指定字段，减少列表查询传输的图数据。

### Fixed

- 默认观测记录保留 CalDAV 正文缓存计数、同步令牌摘要和拒绝分类，便于对照慢查询与客户端重新获取清单的原因。


## 0.23.0 - 2026-12-20

### Added

- 新增 OpenAI Responses 接入，支持配置推理强度、文本与图片输入，以及无服务端存储的多轮工具调用。


## 0.22.0 - 2026-12-20

### Removed

- 移除块与 HTTP 接口顶层的 file_metadata 字段。Core Host 0.3.16 将原件的存储指针与文件属性合存于 content，读写层兼容原有指针。迁移会转存已有文件属性并移除独立列和来源索引。


## 0.21.0 - 2026-12-20

### Added

- Core Host 0.3.15 支持在原件块上保存文件名、媒体类型、大小、时间和来源，词法检索可直接命中文件名。

### Fixed

- 官方 Demo 在发布前识别单线向前迁移，按需进入停机维护，成功后给本次恢复分支设置七天有效期。


## 0.20.0 - 2026-12-19

### Added

- Core Host 0.3.14 在 PostgreSQL 内保留集合发布历史，供扩展在同一数据库的不同实例间比较成员变更。

### Fixed

- Core 定时刷新 Peer 时读取当前配置和能力声明的指纹，并在同一事务中同步变化与续租，减少常驻数据库流量。
- 在元数据日志中保留 CalDAV 写入响应是否带有 ETag，便于区分客户端已获得版本与仍需取回版本的情况。


## 0.19.1 - 2026-12-18

### Fixed

- 在元数据日志中保留 CalDAV 拒绝写入时的条件类别，便于区分缺少版本、版本不匹配和其他写入条件。


## 0.19.0 - 2026-12-15

### Added

- 向 CalDAV 扩展提供按资源投影的图谱指纹，支持同步差量读取。 (#caldav-member-digests)
- Core Host 0.3.13 支持按入边来源分页，以及按内嵌资料的时间和 ID 选取候选页。扩展仍负责解释业务字段与历史格式。 (#graph-pagination)

### Changed

- Agent 按当前可用能力复用工具参数模型。同批 Resolver 调用合并读取 Block，逐项隔离内容缓存。已打开线程保留原有工具说明，执行时仍检查当前权限。 (#agent-binding)
- 在元数据日志模式保留 CalDAV 任务的变化类别、冲突版本和完成时间，用于对照客户端提交与服务端版本。 (#caldav-task-observation)
- 统一 SDK 的事务管理、游标分页、行锁和目录写入，保留图服务的调用签名与 HTTP 接口。 (#data-access)
- 统一数据库角色授权与就绪检查中的权限规则，合并 Job 和检索的重复查询构造，保留原有事务与排序行为。 (#database-queries)
- 内置 Job 的参数模型、描述和默认超时由 SDK 统一提供，数据库初始化与在线服务共用同一份定义。保留原有任务类型、参数格式及第三方扩展的注册方式。 (#job-contracts)
- MCP 批量调用 Resolver 和跨来源检索时合并 Block 查询，保留逐项结果、错误隔离和资源链接的实时回读。 (#mcp-reads)
- 增加 Memos v1 分页索引。迁移按现有笔记内容构建索引，期间对 blocks 的写入会等待。不会改写原文，其他格式仍由扩展解码。 (#memo-key-index)
- 允许查询无指定出边的内容块时显式传入 `limit=None`。Memos 借此在数据库排除评论，保留按笔记时间分页的语义。 (#memos-queries)
- HTTP、MCP 和 Agent 按已加载的 Resolver 类复用本地读取方法的参数模型和说明。外部读取仍按具体来源和当前启用状态发现。 (#resolver-contracts)
- 精简图路径搜索、自动整理、检索和 AI 消息转换，共用 SDK 实现并保留旧导入路径。 (#simplify-runtime)

### Fixed

- 停用扩展后，本机停止接收该扩展的新采集、回填和来源搜索，已接纳的工作可以收尾。保留已验证的第一方历史资料读取路径。修复重复选择丢失配置 Schema 和多个 Peer 并发修改配置时的覆盖问题。启动准备未改写环境时省去一次重启。 (#extension-host)
- 词法维护先提交已有材料的索引，再补齐媒体文字。自动扫描不会调用模型，也不会让后续显式或计划维护遗漏待处理的媒体。 (#lexical-media-progress)


## 0.18.1 - 2026-12-14

### Changed

- 按阅读目标检索支持只返回命中块的 ID、解析器与命中信息，保留完整阅读目标。MCP 查询也减少数据库回传的正文和索引字段。 (#compact-recall)


## 0.18.0 - 2026-12-14

### Added

- 按阅读目标检索并保留命中出处。MCP 的普通词法查询和支持该能力的 Web 按不同目标计数，指定格式或存储时仍逐块匹配。 (#lexical-targets)

### Changed

- 更新随源码生成的 HTTP 合同快照，并收敛核心维护入口。 (#orthogonal-knowledge)
- 精简 MCP 提供的 use-inkcre 技能，让发现信息和读取到的资源使用同一份名称和描述。 (#skill-resource)


## 0.17.2 - 2026-12-11

### Changed

- Source 写入可在同一事务登记处理已收入内容的后续 Job。 (#source-followup-jobs)


## 0.17.1 - 2026-12-10

### Changed

- Loki 的元数据记录保留 CalDAV 的资源路径摘要和版本标记，可查询写入与下发历史。


## 0.17.0 - 2026-12-07

### Added

- Source 的新内容使用配置的可写存储池，并保存选定成员的 ID 与内容指针。 (#source-writable-storage-pool)


## 0.16.0 - 2026-12-07

### Added

- 新增可写存储池。新对象随机分配到一个实际存储，图中保留实际存储 ID 与原始指针。 (#writable-storage-pool)

### Changed

- 官方 Demo 与最近一次成功上线相比只有文档差异时，跳过 Heroku 自动部署。 (#demo-documentation-deploy)

### Fixed

- WebDAV 更新使用强 ETag 条件写入。对象在读取 ETag 后被其他客户端更新时，旧写入返回冲突并保留新字节。 (#webdav-strong-etag)


## 0.15.1 - 2026-12-05

### Changed

- 官方 Demo 自动部署经过验证的主线镜像。Core 正式版本由 Version PR 选择渠道，发布固定版本制品后在同一次发行中更新该渠道。 (#demo-release)

### Fixed

- 插件来源不可达时，Core 继续冷启动并恢复其余可用插件，同时保留失败插件的原安装选择和启用意图。 (#extension-cold-start)


## 0.15.0 - 2026-12-03

### Added

- Host SDK 0.3.11 支持在同一图事务内批量读取发布关系及其 PostgreSQL 内容依赖的摘要，供 CalDAV 检查集合是否变化。 (#publication-graph-digests)


## 0.14.1 - 2026-12-03

### Fixed

- 读取 PostgreSQL 流量计数时跳过已断开的驱动连接，保留连接池原有的失效和恢复行为。 (#database-traffic-disconnect)


## 0.14.0 - 2026-12-03

### Added

- Linux 上的 Python Core 可通过现有 OTLP 指标查看各类 HTTP 请求、后台 Job 和运行时任务从 PostgreSQL 收到的 TCP 字节。 (#database-traffic)


## 0.13.0 - 2026-12-03

### Added

- MCP Sink 增加系统资源只读诊断和词法索引任务状态。现有 Sink PAT 可提交分批维护或重建任务。词法任务报告返回分批续跑位置，重建续跑沿用首批的时间截点。 (#mcp-resource-and-index-maintenance)

### Fixed

- 词法索引可在 Python Peer 启动后自动分批推进。维护与重建报告续跑位置和覆盖情况，并以 Block 版本避免把并发编辑前的旧内容索引为当前文本。 (#lexical-lifecycle)


## 0.12.0 - 2026-12-02

### Added

- 图关系读取支持在 PostgreSQL 内检查成员的旧格式和指向集合外的引用。 (#dav-member-repair-probe)
- 支持从发布者的 GitHub Release 安装并恢复选定的 Python 扩展，同时保留已有 Registry 选择。 (#github-extension-distribution)

### Changed

- Source 开发指南对齐当前锚点创建时机及采集扩展按用途写入 Source 关系的合同。 (#source-anchor-guide)


## 0.11.0 - 2026-12-02

### Added

- Host SDK 0.3.9 提供按 inline JSON 字段查找 Block、按成员关系读取目标和聚合更新时间的图事务查询，支持 CalDAV 按请求读取。 (#caldav-scoped-graph)
- 新增可独立构建的 inkcre_core SDK，显式绑定数据库与 Peer 执行上下文；服务保留环境、HTTP、调度和安装装配，旧扩展导入继续兼容。 (#core-app-separation)
- Host SDK 0.3.6 支持在图写入事务中一并提交扩展 Job，供启用 Nextcloud 回写的 CalDAV 使用。 (#graph-job-admission)
- Python Peer 可以把采集内容归档到私有 IPFS 节点。扩展可以在 Peer 启用时登记可写存储。 (#ipfs-google-drive-storage)
- MCP Sink 新增四类只读 `meta_discover`（本 Peer Resolver identities、Source/Storage 类型目录和 Storage IDs）及双分支 `query`：支持文本检索前 exact resolver/storage AND 过滤，以及不依赖检索索引的有界 Block keyset 查询。统一八个工具名去掉 `inkcre_` 前缀、`recall` 改为 `query`，无旧名 alias；升级后需刷新 Client tools。新增 Storage/Block seek 索引迁移，大库需安排索引构建维护窗口。 (#mcp-discovery)
- 统一可观测性记录与查询：默认写入内置信息库，可选择 Loki 双向后端；提供精确 Peer 查询/摄取能力、Job 生命周期和操作摘要，并明确外部故障、历史范围与资源关闭责任。 (#observability-unification)
- Python Peer 可以将采集的二进制内容保存到 SFTP 目录，并通过 Block 指针读取这些内容。 (#sftp-storage)
- 新建 Source 时自动生成 info-base 锚点。MCP 可从锚点发现并显式检索支持该能力的 Source，也可为词法查询选择库外来源。 (#source-anchor-search)
- Source 可以使用 S3 兼容对象存储和 WebDAV 保存二进制内容。Python SDK 可创建、读取、更新和删除这些内容，同一部署的 TypeScript Peer 可按 Block 指针读取。 (#writable-storages)
- 新增独立的 `aliyun_oss` 可写存储类型，支持把不可变字节对象写入阿里云 OSS 的私有前缀。 (#234)

### Changed

- 统一使用 App 表示应用、Peer 表示参与运行的实例；Web 部署和开发种子的默认展示名改为 web 与 web-development，保持 Peer UUID 与协议身份不变，并更新部署和扩展连接说明。 (#app-peer-naming)
- 补齐独立 Python SDK 的使用入口，修正工作树联调、数据库验证和观测后端的说明。 (#documentation-entry)
- Python 服务统一由 run.py 启动和执行进程重启。HTTP 请求 DEBUG 日志省略查询参数。Core 统一排空可观测性队列并关闭导出器，移除已停用的 Logtail 写入器及旧 PostgreSQL 日志队列。 (#python-process-owner)

### Fixed

- 修复远端开发镜像缺少 SDK 源码与 LICENSE 的构建输入，固定 PDM 安装器的兼容依赖；构建失败时保留两个输出流中的原因并遮盖凭据。 (#browser-collection-runtime)
- 允许扩展按 ID 批量读取并锁定 Block，避免 CalDAV 为每个属性分别请求数据库。 (#caldav-dependency-batches)
- 启用 CalDAV 的 Python Peer 提供标准 `/.well-known/caldav` 发现入口，客户端可通过域名完成账户发现。 (#caldav-discovery)
- Core 候选与发行镜像使用同一套数据库契约导出与恢复；构建使用隔离 PostgreSQL，切换源码版本时保留基础镜像缓存。 (#cross-repository-candidate)
- 恢复 Python Peer 对 Local Files 扩展的启用，区分 Registry 扩展名和 Python 入口点名称。 (#python-package-identity)
- 提高 PDF、HTTP 与 CA 证书依赖的安全版本下限，并移除 Uvicorn 访问日志的查询参数，避免记录 OAuth 回调凭据。 (#python-runtime-hardening)
- Core 容器在等待数据库和恢复启用的精确扩展版本期间即可响应健康探测，启动完成后再接收业务请求。 (#241)


## 0.10.0 - 2026-10-27

### Added

- 增加普通 Markdown 源文解释与文字能力，并保持 HTML、纯文等既有内容合同。 (#hister-content)


## 0.9.0 - 2026-10-27

### Added

- Add a Python distribution that independently reads Capture graphs and remove the distribution-format allowlist from the shared participation protocol. Mac capture writes use standard graphs and Storage without requiring a Python Peer or Capture-specific tables. (#capture)
- Add readable names to MCP recall candidates while preserving entity references and mode-specific evidence. Candidates remain available when a name cannot be generated; read tools and the Resource protocol are unchanged. (#mcp-recall-labels)

### Fixed

- Keep runtime image builds compatible with PDM 2.28 by pinning its unearth installer dependency to 0.18.3. (#pdm-build)


## 0.8.0 - 2026-10-21

### Added

- 图事务支持共享命名空间锁、Block／Relation／PostgreSQL blob 行锁和一致性读取，保护 DAV 与普通 Peer 之间的条件写入。 (#caldav)
- 新增可配置的 Peer JWT 签发默认期限并移除 admission 的强制最大寿命；Host SDK 0.3.1 支持扩展在既有 Graph 事务中批量定位原生身份并串行合并。

### Changed

- Rename GitHub repository references from `InKCre/core-py` to `InKCre/impl-py`, including CI workflow repository checks, deployment docs, and the `cli` package Repository URL. The `core-py` peer instance name, GHCR image name (derived from repository), and `host-sdk = "core-py"` SDK identifier are preserved. (#rename-repository-impl-py)


## 0.7.2 - 2026-10-14

### Changed

- Extensions can now use independent, exact distribution selections and enabled intent per Peer while sharing extension identity, configuration, and state. (#129)

### Fixed

- Canonical production delivery now stops when either configured Heroku app cannot be read or does not match its expected identity, instead of treating lookup failures as permission to create an app. (#132)
- Before a new Core web process starts, it restores only this Peer’s enabled exact Python pins through Registry validation and fails startup if restoration would change existing Core, Runtime SDK, or base package versions. (#133)
- Cold startup resolves an enabled legacy extension only after verifying its exact Python release, preserving the pin and enabled intent while recording the distribution. (#135)
- Core production schema changes now use an explicitly confirmed maintenance workflow that stops configured services, transfers exact process images before downtime, checks observed database activity, and confirms a branch snapshot before migration. (#137)


## 0.7.1 - 2026-10-03

### Fixed

- 修复 Heroku 交付将应用日志后端强制设为 none 的覆盖：生产、预览及复用交付命令的自托管部署恢复 PostgreSQL 写库，console 保留，OTLP 仍默认关闭。 (#observability-pg-delivery)


## 0.7.0 - 2026-10-03

### Added

- 新增默认关闭的标准 OTLP 可观测性：保留 PostgreSQL 日志，关联跨 Peer Job、AI 调用与结果来源，并提供浏览器认证转发。 (#observability-foundation)

### Fixed

- 修复 client-web#121 涉及的 Core 运行时问题：扩展冷恢复失败明确阻止就绪并公开失败的启动步骤；启动完成后立即扫描待执行任务，并在核对 Registry 精确关联后复用已安装扩展，减少重复 wheel 获取与安装。


## 0.6.2 - 2026-09-23

### Changed

- Core Peer configuration schemas now expose readable field titles without changing stored values.


## 0.6.1 - 2026-09-22

### Changed

- Publish first-party Extension documentation from saved candidates, and keep the official production deployment inactive in forks. (#extension-documentation)
- Extension 安装改为只确认 published Release；Python 兼容性和已加载版本保护在启用前执行。 (#extension-install-boundary)
- Publish each running Peer's application version with its runtime identity. (#peer-runtime-identity)


## 0.6.0 - 2026-09-21

### Added

- Core Host SDK 0.3 提供公共 HTTP 基址读取接口，服务包版本仍由独立发行流程管理。
- 支持通过 GitHub Actions 将自托管实例部署到 Heroku 与 Neon。

### Fixed

- 修复 Web 无法通过所选 Core Host 安装 Python-only Extension 的接入缺口，复用既有精确版本安装与兼容性校验，不改变 Extension Host SDK 契约。
- 修复深层 worktree 路径下开发数据库 SSH control socket 超长导致启动失败的问题，保留实例独立的 tunnel 与清理归属。


## 0.5.0 - 2026-09-20

### Added

- Add the asynchronous Agent Query Sink, owner-local Agent read tools, and Sink type discovery.

### Changed

- 生产发布摘要明确区分版本未变的空操作、完整发布与失败／取消，并记录源码版本、提交、候选镜像和 stable 更新结果；数据库边界检查复用 Ruff 的源码范围，避免旧构建产物导致误报。


## 0.4.0 - 2026-09-19

### Changed

- 数据库运行时操作使用原生异步 I/O 与显式 UoW 事务边界，覆盖 Graph、配置、AI/Agent、Peer、Source/Sink、Job/Cron、扩展采集、检索、Organization 和 MCP；批量写入 flat graph 与检索投影，数据库日志独立批量写入，关闭时排空任务后释放连接池。新增全 runtime 数据库边界检查和长期维护指南。 (#105)

### Removed

- Extension Host 数据库操作与配置／状态持久化接口改为异步，Host 合同推进到 0.2；旧同步 Extension wheel 必须先停用并升级至匹配的正式版本。
  删除运行时 SessionLocal、同步 BlockManager／RelationManager、可选 raw session 持久化及旧 Storage 写入接口；组合写入使用必需的 UoW，独立业务入口需要 await。 (#105)


## 0.3.0 - 2026-09-14

### Added

- 提供独立 CLI 使用的普通 REST 管理与检索接口、动态输入 schema 发现、原生二进制与 multipart 内容交付；Job 新增 best-effort 停止请求，显式 rumination 通过 Job 受理。减少已验证配置在内部传递时的重复校验。


## 0.2.0 - 2026-09-12

### Added

- Add extensible semantic Organization behaviors, bounded graph-use queries, and Human-reviewed
  acceptance fixtures, composable Agent read tools and opt-in development traces; also recognize schema-v3 SVC development
  database provider configuration. (#100)


## 0.1.5 - 2026-09-01

### Fixed

- Production delivery no longer waits for pull-request checks to reappear on a protected-main merge commit. (#production-main-verification)


## 0.1.4 - 2026-09-01

### Changed

- Protected-main releases now start directly from the admitted main push instead of rerunning pull-request CI first. (#main-release-orchestration)


## 0.1.3 - 2026-09-01

### Changed

- Release publishing now builds and validates its database schema from the exact protected-main source instead of consuming a CI artifact. (#org-repository-cleanup)


## 0.1.2 - 2026-08-30

### Changed

- Select normal Core production delivery through a prepared Core version instead of every checked main commit.
