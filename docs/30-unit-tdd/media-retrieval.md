# 特征检索中的媒体

## 检索边界

遵循[检索架构](../_shared/20-product-tdd/retrieval-architecture.md)。写入关系时，数据库将原件、正文和字幕等绑定投影到 `inkcre_internal.feature_bindings`。迁移时会回填存量绑定。特征查询使用绑定、当前版本的词法投影和采样索引。字幕改写后，旧投影立即失效，新内容随词法维护生效。删除绑定会同步撤掉相应证据。查原帖、上下文和路径由图检索负责。需要两者时用检索程序组合。

## 调用

HTTP 的 `POST /retrieval/features` 使用现有 Peer JWT。MCP Sink 通过 `query` 接收相同的特征查询。两者调用 `retrieve_features`，与检索程序共享排名、证据和特征错误。HTTP 读取 `items`，MCP 沿用 `results`。可先通过 `media_index_status` 或 `GET /retrieval/media/status` 核对索引覆盖。以下 ID 均为示例。

| 目标 | HTTP 请求体或 MCP 参数 |
| --- | --- |
| 文字找画面 | `{"query":"海边日落","target":"media","features":["semantic"]}` |
| 文字同时找画面、字幕和普通资料 | `{"query":"海边日落","features":["semantic","words","lexical"]}` |
| 从已知图片找同一文件和近似副本 | `{"reference":{"block":42},"features":["exact","duplicate"]}` |
| 从视频第 8 秒附近取参考帧，补充文字找图 | `{"reference":{"block":42,"at_ms":8000},"query":"同样的构图，背景是雪山","features":["semantic"]}` |
| 只比轮廓，适用于已画好的草图 | `{"reference":{"image_base64":"<PNG 的 Base64>"},"features":["shape"]}` |
| 用参考图上半部分匹配视频 | `{"reference":{"block":42,"region":{"left":0,"top":0,"right":1,"bottom":0.5}},"features":["shape","semantic"],"filters":{"resolver":{"eq":"core.video.v1"}}}` |
| 按声音找相似片段 | `{"reference":{"audio_base64":"<WAV 的 Base64>"},"features":["sound"]}` |
| 只搜字幕、转写或 OCR 中的原话 | `{"query":"下一站","features":["words"]}` |

`reference` 中的 `block`、`image_base64`、`audio_base64` 三选一。临时输入使用标准 Base64，省略 Data URI 前缀，最多 1400 万字符。服务不会将临时输入写入资料库或索引。区域坐标以方向校正后的图片左上角为原点，范围 0 到 1。视频取离 `at_ms` 最近的采样帧，音频取最近的声音窗口，临时音频取首个非静音窗口。

使用参考物、媒体特征、媒体 Profile 或 `target="media"` 时，`semantic` 查画面。只配置了一个媒体 Profile 时可以省略 `profile`，有多套媒体空间时需指定 ID。纯文字的 `lexical` 和 `semantic` 仍可按原有方式查正文和文本向量。一次查询使用一个向量空间。需要同时查文本向量和图像向量时，在检索程序里用 `features(["semantic"], query="海边") | features(["semantic"], query="海边", target="media")` 融合两路候选。

在 `POST /retrieval/features` 请求顶层提供 `limit`、`filters` 和可选的 `profile`。`min_score` 和 `entity_types` 在融合前筛选向量结果。`items[].score` 是排名分，`reasons[].score` 是相应特征的原始分数。媒体命中为 Block。指定 `route_to_peer` 时由该 Peer 执行 `core.feature_retrieval.v1`。续页将 `next_cursor` 传给同一 Peer，查询参数保持一致。

只有显式选择 `semantic` 才会为检索调用计费模型。可直接复用已索引画面的向量。图文组合向模型发送一次融合请求。Core 读取参考物时仍可能访问对应的 Storage 或来源。

| 通道 | 分数和证据 |
| --- | --- |
| `exact` | 原始字节 SHA-256 相同为 1。选区无法判断文件相同 |
| `duplicate` | 64 位差值哈希，最多允许 10 位不同。分数为相同位的比例，不能证明同一文件 |
| `shape` | 梯度方向直方图加轮廓距离，按余弦相似度排序。没有可用边缘时不产生轮廓结果 |
| `semantic` | 同一 Profile 的图文向量余弦相似度。视频按关键帧比较，未做动作识别 |
| `words` | 对已关联的文字子块进行忽略大小写的连续子串匹配。返回命中片段和文字块 ID。OCR、转写和字幕沿用既有提取流程，不会因一次查询启动新的转写 |
| `sound` | 每 5 秒提取单声道频谱，按余弦相似度排序。适合比较音色和频率分布，不理解声音的语言描述 |

每个命中沿用 `entity`、`score` 和 `reasons`。`reasons[].feature` 表明特征，`rank` 和 `score` 是该路排名及原始分数。各路按最佳证据排名，先合并同一目标的倒数排名，再分页。相似通道会返回最近邻，融合分数不能解释成概率。每个特征对同一个目标只贡献一次排名。

`evidence.entity` 指向实际命中的原件，`copies` 包含同种类、同字节的副本，出处由图检索按需追溯。封面证据标为 `cover`。视频帧、声音窗口及可解析的字幕行保留 `at_ms`。文字证据还带有 `text_block`。使用库内块作参考时排除该原件，保留其他副本。Resolver 和 Storage 的精确筛选在分组和排名之前执行。

`limit` 为 1 到 100，默认 20。`matches_limit` 为每个目标每种特征预览的证据数，默认 8，最多 100。`matches_total` 和 `matches_shown` 说明是否还有未展示的位置。下一页保持查询、参考物、筛选和特征不变，把 `next_cursor` 传入 `cursor`。索引变更可能改变页边界。每页独立查询，需生成查询向量时会再次计费。

## 从视频追到原帖

通过 HTTP 的 `POST /retrieval/programs` 或 MCP 的 `run_retrieval_program` 运行下面的脚本。参考画面和原话共同参与排名。先保存命中，再沿入边查找出处，返回视频及关联资料，避免为第二步重新调用模型。

```python
found = fetch(features(["semantic", "words"], block=42, query="海边", resolver="core.video.v1"))
hits(found) | hits(found).expand(direction="in")
```

各特征按排名融合，一条证据也可能入选。要求两种证据同时命中时，先用脚本按 `hit.reasons` 中的特征筛选，再沿图查找。若只关心某一类入边，可以给 `expand` 传入对应的 `via` 条件。

## 查看缺口

`GET /retrieval/media/status?profile=7&block=42` 对应 MCP 的 `media_index_status({"profile":7,"block":42})`。省略 `block` 查整套索引。提供块 ID 时返回解析到的原件和 `positions` 中的各采样位置。状态查询只读已有记录，不下载原件，也不发起模型请求。

要定位失败项，先从 `targets` 选择实际出现的原因，再用 `media_index_status({"profile":7,"reason":"http_403"})` 或 `GET /retrieval/media/status?profile=7&reason=http_403`。保持 `profile` 和 `reason`，把返回的 `next_after_block` 作为下一页的 `after_block`，直到没有下一页。每页默认 20 项，`limit` 可选 1 至 100。列表按原件 Block ID 升序排列，反映各页查询时的当前状态，已恢复的项会退出列表。`matching` 中的 `retry_at` 是计划重试时间，处理中的项只标 `processing`，不会把租约到期时间当成重试时间。按 `block` 查采样位置和按 `reason` 列出目标是两种独立查询。

### 原件读取诊断

读取失败时，目标状态、维护作业和 `source.read_failed` 事件使用同一原因码。交互请求与后台作业都直接向观测后端发送该事件，无需开启普通应用日志或外发内容。事件可按 `operation=media.read`、`inkcre.retrieval.profile` 和 `inkcre.block.id` 关联，另有 `reason`、`error.type` 及适用时的 `http.response.status_code`。作业的诊断列表有长度限制，当前失败项可通过上述状态查询继续翻页。

| 原因码 | 可确认的事实 |
| --- | --- |
| `http_401`、`http_403` | 服务端要求认证或拒绝请求。仅凭 403 无法区分签名过期、访问策略或账号权限。 |
| `http_404`、`http_410` | 服务端报告未找到或资源已移除。404 本身不能证明原件永久丢失。 |
| `http_429`、`http_503` 等 | 来源返回的实际 HTTP 状态。与模型调用阶段的限流分开记录。 |
| `source_dns`、`source_tls`、`source_connection`、`source_timeout` | 域名解析、TLS 校验或握手、连接错误、超时。 |
| `source_payload`、`source_redirect`、`source_invalid_url` | 响应体传输错误、重定向次数过多、地址无效。 |
| `source_too_large`、`source_invalid_content` | 读取超出大小上限、内容未通过格式检查。后续解码器失败另记为 `decode_failed`。 |
| `source_not_found`、`source_permission` | 读取端明确报告对象缺失或权限错误。 |
| `source_failed` | 历史笼统记录或未识别的错误。没有原始证据时不推断具体原因。 |

新诊断不存储原始异常消息、签名地址和响应体。历史目标在下次正常处理时更新。用 Block 作查询参照时，如需读取原件且读取失败，特征错误消息也会携带原因码。

- `targets` 按材料计数。`not_indexed` 表示尚无目标，`pending` 等待处理，`processing` 正在处理，`partial` 等待续作。`unavailable` 表示没有适用材料，`source_failed` 表示一般原件读取失败，`decode_failed` 表示内容无法解码。
- X 视频索引与保存共用下载规则。优先选码率最高的可信 MP4，声明大小或流式读取超过 64 MiB 时依次尝试较小版本。请求共用 30 秒时限。访问被拒、重定向和格式不符时不会遍历其他版本。
- 原件读取失败保留已有样本，一小时后重试。HTTP 403、404、410 分别记录为 `http_403`、`http_404`、`http_410`。连续出现同一状态后，每 24 小时重试一次。更新块内容、存储或 Resolver 后，原目标失效，下轮按新资料处理。
- `samples` 按证据计数。`local` 是本地证据，`ready` 是已生成语义向量的画面。`duplicates` 是除首份以外的相同文件数。
- `rejected` 表示提供商明确拒绝该内容。保留字节摘要、可用的图像特征、音频和已有文字。后续帧和其他材料继续处理。同一空间内有拒绝记录的样本不会自动重发，也不会转交其他提供商。整条视频可同时包含可搜帧和被拒帧。主动重建会清理旧记录并重新处理。
- `declined` 是其他明确拒绝，`rate_limited` 按限流指示等待，`budget` 等待额度，`failed` 表示其他调用失败。查询阶段的通道问题单列在 `errors` 中，检索程序将部分失败写入 `diagnostics[].feature_error`，其他通道的命中仍会返回。

## 启用和停用

先迁移到 `d9234cb0e825` 或之后的版本，按现有部署流程刷新运行角色权限。PostgreSQL 18 的存量库请直接使用包含该修订的 Core 执行升级。它在迁移事务内使用通用执行计划，让历史回填能够处理普通关系名。新修订只替换绑定解析函数，不改写原始关系。原有文本 Profile 的 `media` 默认关闭。媒体 Profile 与分段文本 Profile 独立，不能同时开启两种模式，也无需更改默认文本空间。

在负责执行的 Core 环境提供 `DASHSCOPE_API_KEY`，或通过对应 Provider 的 `api_key` 配置。示例创建一套人民币月限额为 2 元的空间。提交后即可触发后台处理，生产环境应使用实际批准的额度。没有批准额度时不要执行示例。

```sql
WITH provider AS (
  INSERT INTO inkcre.ai_providers (name, dialect, config)
  VALUES ('DashScope media', 'core.dashscope-multimodal.v1',
          '{"monthly_budget_cny":"2"}') RETURNING id
), model AS (
  INSERT INTO inkcre.ai_models (provider, native_model_id, capabilities)
  SELECT id, 'qwen3-vl-embedding',
    '[{"type":"embedding","input_modalities":["text","image"],"output_modalities":["vector"]}]'::jsonb
  FROM provider RETURNING id
)
INSERT INTO inkcre.embedding_profiles (name, ai_model, dimensions, media)
SELECT 'Media v1', id, 1024, true FROM model RETURNING id;
```

现有语义维护调度按 Resolver 登记存量和新增材料，不依赖文字投影。支持 Core 图片、视频、音频和能识别相应签名的文件。X 优先使用 `content` 原件，缺少副本时通过扩展读取受支持的 X CDN 照片或 MP4。X 扩展启动时会删除旧内联媒体记录中值为 `Available` 的错误 `unavailable` 字段。B 站扩展读取 hdslb.com 下的封面，不下载完整视频。Core 上的图像处理和声音分析不需要安装本地 AI 模型。

停用 X 或 B 站扩展后，已有索引仍可查，库里已有的 Core 原件仍按保存位置读取。只靠来源才能取得的材料要等具备该能力的 Peer 处理。查询如果需要重新读取原件，例如裁剪参考图，在没有相应能力的 Peer 上会返回 `reader_unavailable`。可指定仍启用该扩展的 Peer 或提供图片。停用来源不会撤销已接收的读取，也不会关闭整个 Profile。

维护只领取本机能读取的媒体。另一端发现的材料可以留在 `pending`，无需等待来源故障的退避时间。有能力的 Peer 下轮可直接接手。**主动重建只清除本机能处理的媒体目标**。若要让所有来源都重新取材，请在具备全部相应能力的 Peer 上发起。重新启用扩展会恢复增量维护，不会自动丢弃历史特征或重发已拒绝的内容。

图像和视频关键帧先缩至最长边 1024 像素，再转换为 JPEG。视频沿用抽帧器，每段视频最多采样 24 帧。提交块内容、Storage、Resolver 或归档关联变更时，旧索引和未完成回执一起失效。来源归属查询使用最新图关系。相同 URL 背后的静默替换需来源刷新或主动重建。升级特征算法时使用新 Profile 或重建。

提供商预算单独按 UTC 月计算，零额度暂停外发。按[百炼北京站模型价格](https://help.aliyun.com/zh/model-studio/qwen3-vl-embedding)，本版本按每百万文本 token 0.7 元、每百万视觉 token 1.8 元结算。每次调用前按 32000 token 和本次输入最高单价预占，余额不足以预占时暂停。明确拒绝释放预占，超时和异常回执保留预占。旧美元记录保持原金额。核算时按币种分组。

```sql
SELECT period, provider, currency, purpose,
       sum(input_tokens) AS text_tokens, sum(visual_tokens) AS image_tokens,
       sum(settled_nano) / 1e9 AS settled,
       sum(reserved_nano) FILTER (
         WHERE settled_nano IS NULL AND released_at IS NULL
       ) / 1e9 AS held
FROM inkcre_internal.ai_cost_reservations
GROUP BY period, provider, currency, purpose;
```

禁用对应 Provider 或模型可暂停模型调用。将 Profile 的 `media` 设为 false 会清除该空间的派生特征和进度，保留原始资料及费用记录。
