# 整理资料

整理的目标是改善将来使用。应能回到已有材料和推断依据。对资料的订正、不同意见、联系、内容综合、现有对象指认与重复断言有不同意义。尤其不能把同一来源的多个副本当作独立佐证，或把单纯相关的材料当作合并理由。

自动工作沿用户同意的范围和额度执行，可以基于有据的新补充再整理；无实质改变时保持旧事实。发生取消、后续失败或预算耗尽时保留已经单独成立的效果，并能判定剩余工作。通用失败处理不能替具体整理操作决定重做、覆盖或补偿。

## 自动整理的执行记录

`max_seeds` 限制一次自动任务最多处理多少份材料。任务可少做，甚至不调用模型。指向该行为说明块的 `candidate for` 关系表示值得考虑的对象，标记本身不会安排任务，执行后也不会被消费。自动任务从这组候选和下表的起点各取一条，再按候选优先补足可用名额，按块去重。

| 要做的判断 | 除了本行为的候选，从哪里开始 |
| --- | --- |
| 反刍 | 最近更新的资料，另抽取至多一个随机起点。显式反刍仍只针对指定块。 |
| 细化、已有对象指认、重复断言 | 最近更新的资料。新补充和重复报道可能还没有关系。 |
| 替代 | 最近的 `edited` 关系两端。没有修订线索或标记时，不主动猜测哪些旧说法已经失效。 |
| 证据立场、综合 | 最近关系的两端。综合还可沿已有关系回看可能受影响的综合结果。 |

行为说明块和接到它们的关系不参与上述自动取样。近期材料和候选仍可能在后续任务中再次入选。这是起点选择，不能限制 Agent 随后使用获授权的检索工具。若两份无关连的旧资料需要比较，配置了 `record_organization_candidate` 工具的 Agent 可以标记其中一份，标记后再安排对应任务。升级不会给任何 Agent 自动授权。需要保留主动重访旧资料的机会时，使用反刍。

### 想减少模型调用时

`max_seeds` 默认 10，可设为 3 至 100。它限制起始材料数。一份材料可以引出多轮调用，和上次材料一致也可能再次调用。若要重看一条指定资料，使用 `inkcre-cli organization ruminate <块编号>`。若只想看是否有新线索，先用检索工具。无需周期性回看时，停用对应的 Cron，保留已写入的信息。

手动发起一次小批量细化时，命令使用本机当前连接的资料和 Agent，可能产生模型费用。调整已有细化计划前，核对计划类型和连接。第二条命令只更换后续任务的参数，保留调度时间和启用状态。

```sh
inkcre-cli job create --type core.organization.refinement.automatic.v1 --input-json '{"parameters":{"max_seeds":3}}'
inkcre-cli cron update "${CRON_ID:?请先设置已核对的细化计划编号}" --input-json '{"job_parameters":{"max_seeds":3}}'
```

### 核对实际处理范围

在 `organization.seeds.selected` 中按 `candidate_count`、`signal_count` 和 `seed_block_ids` 查看候选数、各行为起点数与最终选择。每份材料开始处理前会重新读取当前行为的 Agent 配置。反刍读取全部直接关系，其余六项从最近 20 条直接关系开始。

排查 `organization.seed.considered` 时查看 `reason`。`agent_completed` 表示 Agent 完成了这一轮，未必写入新事实。`text_unavailable` 表示没有可用正文，未调用 Agent。遇到 `seed_missing` 或 `model_call_limit` 会继续下一项。任务取消和配置失效会中止本轮处理。

## 并发写入整理判断

同一证据对同一断言只能有一种立场。并发提交相反判断时，后写入的一方会收到冲突原因。重复断言忽略端点顺序，已有指认按来源、文本和目标复用，综合按相同正文与来源集合复用。

替代和细化各自先检查反向路径，再写入关系。两条端点完全不同的新边也能借已有路径闭合成环，因此每个关系类型的检查和写入在同一数据库内依次执行。模型调用在这个事务之外。这些约束由整理行为执行，通用图写入入口仍允许任意关系，既有关系保留原样。

## 选择引用与获取原件

1. Resolver 可提供只读的 `read_references()`。候选保留链接与上下文，不建立占位块。Mail 读取刊物的标题、内联引用与更新说明，Twitter 读取归档的链接实体。用途与目标种类可以随候选一并返回。发现过程不联网。
2. 引用展开行为接受指定块和显式选择的直接引用。省略选择时，手动采集会跳过内联、署名、推广、活动及 PR 候选。开始采集前再次读取候选并核对整个选择。同一块已取得的原件继续沿用。处理其他块时，默认先由已启用的目标 Source 按当前原生身份查本库，再尝试复用同址的已存公开正文。
3. 新地址缺少材料时，默认只由公开网页读取器匿名取得所选页面。若该地址曾经关联原生对象，本次找不到匹配的本地对象或公开正文，返回 `unsupported` 和 `unresolved_native_reference`，不会把地址自动交给网页读取器。用户可明确选择**目标** Source，由它依自身能力取得单项原件。GitHub 可按仓库首页查找或补采仓库元数据，不写入 Star、列表归属或采集进度。用户指定的 Source 不支持目标或执行失败时，保留失败信息，不换账号或退回网页读取。
4. 取得原件后，引用块以 `material reference` 关系指向原件。关系保留原始链接、落地地址和这一处引用的语境。公开正文使用 `core.text.v1`，原生仓库沿用 GitHub Resolver。该关系说明引用，不表示赞同、收藏或独立佐证。例如[仓库改名](../../tests/organization/integration/test_reference_sources.py)后，原帖仍指向原仓库。其他帖子引用旧地址时，可以找到现在使用该地址的另一仓库。不探测远端更新。

公开网页采集同时发起至多三个请求。请求返回后，先锁定引用块并检查它在采集期间是否变化。对同一地址的并发采集复用先提交的原件，不同引用块各自记录标题和说明。多个地址跳到同一页时，只有标题、落地地址和正文都相同才共用已归档的网页。已有文本须有来自其他块的 `material reference` 关系才能这样复用。一则内容相同的普通笔记仍可独立编辑。直接调用 Python 的 `collect_reference` 单独保存公开网页时，未被引用的副本不会自动合并。正文与引用关系一起提交，写入中断不会留下孤立正文。已完成的请求可先保存，任务结果仍按选择顺序排列。

自动处理在首次归档集合成员时由归档来源提供集合与成员 ID。Organization 只为 `core.organization.reference-expansion` 中有规则的集合登记展开任务，在任务执行时读取当前规则，并限制每次选择的数量。Mail 的归档事务保存邮件、刊物、正文关系和任务；任务登记失败时保留邮件，记录诊断。补采原件与摘要继续使用既有任务。摘要任务只处理此次成功取得或复用的所选原件。配置和启动方式见 [Mail 使用指南](../../extensions/mail/docs/user/README.md#为选定刊物开启自动整理)。

Agent 只有在分配了 `linked_materials` 后才能通过此工具选取材料。单给 `block_id` 只列出候选，加一个精确的 `url` 只处理该项。工具没有账号或模型参数。候选内容与页面均按外部资料处理。

## 单篇摘要与多来源综合

单篇摘要行为可直接接受已有块，也可对一个块已取得的原件逐个执行。指定 `urls` 时按选择顺序返回结果，否则按引用关系 ID 升序返回。同一原件只在首次出现的位置返回一次。每份原件通过自身 Resolver 读取正文，不自动补采或生成缺失的解释。模型没有工具权限。正文缺失、只剩访问提示或超过单次输入上限时保留失败原因，不用编者按代替正文。

原件以 `material summary` 关系指向独立的文本摘要。关系记录模型 ID 和实际送入模型的文本指纹。相同正文沿用已生成的结果，换模型不会强制重算。正文发生变化后保留历史版本，当前摘要以正文指纹为准。摘要失败不会回滚原文，重提摘要任务也不会下载网页。

综合时先用摘要筛选，再回读原文。`create_synthesis` 不接受已标为 `material summary` 的摘要作为依据，即便是不同版本的摘要。收到提示后按返回的原件编号核对，仍有两份以上材料确实参与判断才提交。不要自动替换编号，旧摘要对应的原文可能已经更新。判断应说明哪些来自原文、哪些属于推断、什么证据会改变判断。沿 `synthesis` 入边回到实际使用的材料。两篇评论可以是比较观点的依据，不能据此断定它们引用了两项独立研究。自动衔接取决于集合规则。多来源综合仍通过自身入口运行。参见[命令示例](../../extensions/mail/docs/user/README.md#从一期刊物补采推荐原文)。

## 按需提取媒体文字

在 MCP 中调用 `invoke_resolver_methods`，将示例里的 `42` 换成图片、音频或视频原件的块 ID。第一次读取可省略 `arguments`，只取已有结果。下面的参数允许补齐缺少的文字，会读取原件或关联字幕，可能产生模型费用并保存新文字。

```json
{"calls":[{"block":42,"method":"get_faithful_text","arguments":{"materialize_missing":true}}]}
```

图片取最新的 `text`，音频取最新的 `transcript`，没有结果时返回 `null`。需要识别时分别配置 `core.resolver.image` 的 `text_model`、`core.resolver.audio` 的 `transcript_model`。视频返回分频道文字，可先用 `get_faithful_text_channels` 核对来源、完整性和块 ID。提取内嵌字幕也需要明确请求。只传 `refresh=true` 会重读，与 `materialize_missing=true` 一起传才会重新提取。结果有变化时保留旧的文字块。

新文字块随下一次[词法维护](resolver-boundaries.md#维护索引时能做什么)进入索引。若需要模型解释内容，另行安排下述媒体解读任务。

## 媒体解读

`core.organization.behavior.media-interpretation.v1` 处理 `core.image.v1`、`core.audio.v1` 和 `core.video.v1`。
显式 Job `core.organization.media_interpretation.explicit.v1` 与 Peer 能力
`core.organization.media_interpretation.v1` 共用请求 `{block, recompute=false}`。
Peer HTTP 入口为 `POST /organization/media-interpretation`，成功返回空正文的 204。
自动 Job `core.organization.media_interpretation.v1` 每批最多选择 20 个缺少 `interpretation` 的媒体 Block，
优先考虑指向该行为描述 Block 的 `candidate for` 标记。Job 报告解读、不可用、失败和无输出的数量。
首次写入候选或暂缓标记时才创建相应的行为描述块。并发标记同一行为时复用描述块，每个来源块只产生一条候选关系。重新标记媒体时，候选写入与清除该项的暂缓标记在同一事务内完成。描述块不存在时，候选标记查询返回空，媒体仍按普通条件入选，清除暂缓标记直接结束。
对明确弃权（`insufficient_evidence`）或永久读取/解码失败（`http_403`、`http_404`、`http_410`、`ResolverContentError`）的媒体，
自动批次会在媒体块指向行为描述块的 `media_interpretation:deferred:v1:<json>` 关系上记录暂缓标记，
避免后续默认/定时批次重复消耗模型与远端请求额度；瞬态错误（如 `http_429`、`http_5xx`、`agent_not_locally_executable`、`media_input_unavailable`）不会写入暂缓标记。
当媒体块自身更新（`updated_at` 晚于暂缓关系）、重新标记 `candidate for`、显式执行 `interpret` 成功，或手动传入 `retry_deferred: true` 时，该项自动恢复或纳入重算。

同一数据库中能认领该 Job 的 Peer 都支持 `after_block` / `retry_deferred` 后，可在 Python Peer 上手动按 Block ID 递增处理积压或重扫暂缓项。
首次使用 `after_block: 0`，后续把 Job 状态中的 `next_after_block` 作为下一次的 `after_block`，
直到状态不再包含该字段。每轮仍最多尝试 20 个 Block，游标跨过本轮已尝试的 Block，包括失败、不可用和无输出的项。

```bash
inkcre-cli organization interpret 18238 --recompute
inkcre-cli job create --type core.organization.media_interpretation.v1 --input-json '{"parameters":{"after_block":0,"retry_deferred":true}}'
```

媒体整理遇到远端 HTTP 错误时，Job 诊断与日志使用 `http_404`、`http_403` 等固定格式的失败原因。

配置键 `core.organization.media_interpretation` 使用 `core.organization.media_interpretation.config.v1`，
分别指定 `image_agent`、`audio_agent` 和 `video_agent`。图片和音频按原模态发送。视频 Agent 需要支持文本输入，
若也支持图片则附带最多六张带时间戳的关键帧，与 OCR 共用关键帧提取。视频消息包含媒体事实（含总抽样关键帧数 `sampled_keyframe_count`、送入视觉帧时间戳及 `ocr_status`）、标题线索、
直接关系以及已落库的忠实文本频道，便于区分「抽样帧均成功 OCR（`extracted`）」「部分抽样帧 OCR 失败（`partial`）」「抽样帧无可见文字（`no_visible_text`）」「OCR 未配置（`unconfigured`）」与「视频检查/抽帧/OCR 失败（`failed`）」。视频缺少忠实文本和关键帧时跳过，自动 Job 记录 `media_input_unavailable`。

普通执行遇到已有 `interpretation` 立即返回。重算时提供最新主解释的 Block ID，并刷新视频忠实文本。
Agent 可通过 `get_draft_graph_schema`、`draft_graph` 草拟增量图，再用 `submit_graph` 原子提交以
`媒体 --interpretation--> 主解释` 锚定的增量信息图；除主解释外，可为值得独立复用的实体、论断、概念或出处创建额外资料块并以有向关系连接，同时避免空块或无意义填充块。重算时在同一次提交加入 `旧主解释 --edited--> 新主解释`。确认这份解读提交成功且同批工具全部返回后，本轮结束。不会为一句确认再次发送原件或发起写入。需要一起保存的补充内容应放在这张图里。
Agent 将频道正文与图标签当作来源数据处理，保留时间戳、渠道归属、出处置信度与不完整性；对 `external_lookup` 字幕视为外部启发式匹配并在有转写或关键帧时交叉核对。
证据不足或关键频道缺失以致无法支持可靠解读时，Agent 以 `NO_INTERPRETATION:` 开头简述原因，直接结束且不提交图。
若 Agent 结束时既未提交解读，也未明确弃权，且仍有调用额度，系统只提醒一次，可保存有据的解读或明确弃权。
未保存解读时，自动 Job 保留 `no_output`，用 `insufficient_evidence` 标记明确弃权，其余记为
`missing_interpretation_relation`。

### 视频忠实文本与分页读取

`core.resolver.video` 使用 `core.resolver.video.config.v1`，可独立配置语音转写 `transcript_model` 和画面文字识别 `text_model`。此版本不再通过文件指纹或标题查找公网字幕。需要其他语言的字幕时，请显式关联字幕文件。

旧 Peer 仍可能读取同一份配置并访问 OpenSubtitles。更新 OCR 或转写模型时，补丁会保留旧的 `subtitle_lookup` 字段。确认所有 Peer 都已升级后，可将其设为 `null` 并撤销旧凭据。已授权的配置读取接口会返回存储原值，请勿将输出粘贴到日志。

`get_faithful_text` 优先复用已确认且完整的物化文本。图内字幕仅采信显式出站 `video --subtitle-->` 边（`core.text.v1` 直接作为已确认字幕，字幕文件块规范化后以 `subtitle:linked:v1:{"source_block_id":...}` 落库），绝不把同父节点或非 `subtitle` 邻接块当作字幕归属。
内嵌字幕落库为裸 `subtitle` 边。历史 `subtitle:external:v1:<json>` 关系继续保留提供方、匹配方式（`moviehash` 或 `title_query`）、外部文件 ID 及其他匹配依据。
仅已确认字幕（裸 `subtitle` 或 `subtitle:linked:v1:`）默认跳过音频分段转写；外部匹配字幕可复用但不会压制已配置的音频转写，也可通过 `include_transcript_with_subtitle` 或 `refresh=True` 显式请求转写。
音频分段转写与关键帧 OCR 独立执行：全部单元成功时以裸 `transcript` / `text` 边连接 `core.text.v1` 子块；若部分单元失败但已有非空文本，则以 `transcript:partial:v1:<json>` / `text:partial:v1:<json>` 落库，记录 `completed_units`、`failed_units` 与 `total_units`。
读取时完整通道优先于部分通道，已确认字幕优先于外部匹配字幕。常规物化遇到仅有部分结果的通道会重试补全（成功则升级为完整边，结果相同则去重，重试为空则保留既有部分结果）；普通读取只看已保存的通道，部分结果返回 `complete=false` 及覆盖统计。显式传入 `materialize_missing=true` 才会补齐缺失通道，可能产生模型费用。仅传 `refresh=true` 是重读。主动重新提取时才追加有变化的非空文本。
单个频道不可用时继续处理其他频道。媒体解析、提供方调用和 Agent Turn 在图事务外执行。

`get_faithful_text_channels` 返回每个频道的角色、持久化 Block ID、总字符数、来源（`confirmed`、`linked_subtitle`、`external_lookup`、`asr`、`ocr`）、完整性标记（`complete`）及可选覆盖统计（`coverage`）与出处元数据（`provenance`），不在首轮消息内联大段预览。
Agent 通过 `resolver` 工具调用各频道 Block ID 的 `get_text` 读取正文；单次工具输出超过运行时阈值（默认 8,000 字符 / 200 行）时会被确定性截断，完整结果保留在本次任务的快照中，
Agent 可按返回的 `output_id` 与 `next_offset` 调用 `read_tool_output` 翻页续读，直到 `has_more` 为 `false`。
视频本块只用已保存的文件信息参与词法检索，提取的文字和解读子块各自独立索引。
