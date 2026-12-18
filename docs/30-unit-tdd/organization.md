# 整理资料

整理的目标是改善将来使用。应能回到已有材料和推断依据。对资料的订正、不同意见、联系、内容综合、现有对象指认与重复断言有不同意义。尤其不能把同一来源的多个副本当作独立佐证，或把单纯相关的材料当作合并理由。

自动工作沿用户同意的范围和额度执行，可以基于有据的新补充再整理；无实质改变时保持旧事实。发生取消、后续失败或预算耗尽时保留已经单独成立的效果，并能判定剩余工作。通用失败处理不能替具体整理操作决定重做、覆盖或补偿。

## 媒体解读

`core.organization.behavior.media-interpretation.v1` 处理 `core.image.v1`、`core.audio.v1` 和 `core.video.v1`。
显式 Job `core.organization.media_interpretation.explicit.v1` 与 Peer 能力
`core.organization.media_interpretation.v1` 共用请求 `{block, recompute=false}`。
Peer HTTP 入口为 `POST /organization/media-interpretation`，成功返回空正文的 204。
自动 Job `core.organization.media_interpretation.v1` 每批最多选择 20 个缺少 `interpretation` 的媒体 Block，
优先考虑指向该行为描述 Block 的 `candidate for` 标记。Job 报告解读、不可用、失败和无输出的数量。

配置键 `core.organization.media_interpretation` 使用 `core.organization.media_interpretation.config.v1`，
分别指定 `image_agent`、`audio_agent` 和 `video_agent`。图片和音频按原模态发送。视频 Agent 需要支持文本输入，
若也支持图片则附带最多六张带时间戳的关键帧，与 OCR 共用关键帧提取。视频消息包含媒体事实、标题线索、
直接关系以及已落库的忠实文本频道。视频缺少忠实文本和关键帧时跳过，自动 Job 记录 `media_input_unavailable`。

普通执行遇到已有 `interpretation` 立即返回。重算时提供最新解释的 Block ID，并刷新视频忠实文本。
Agent 可通过 `get_draft_graph_schema`、`draft_graph` 草拟解释，再用 `submit_graph` 原子创建解释并写入
`媒体 --interpretation--> 新解释`。重算时在同一次提交加入 `旧解释 --edited--> 新解释`。
Agent 将频道正文与图标签当作来源数据处理，保留时间戳、渠道归属和不确定性。
证据不足以支持可靠解读时，Agent 以 `NO_INTERPRETATION:` 开头简述原因，直接结束且不提交图。
若 Agent 结束时既未提交解读，也未明确弃权，且仍有调用额度，系统只提醒一次，可保存有据的解读或明确弃权。
未保存解读时，自动 Job 保留 `no_output`，用 `insufficient_evidence` 标记明确弃权，其余记为
`missing_interpretation_relation`。

### 视频忠实文本与运行时分页

`core.resolver.video` 使用 `core.resolver.video.config.v1`，可独立配置 `transcript_model`、`text_model`
和 `subtitle_lookup`。部署配置保留 OpenSubtitles 凭据原值，默认输出掩码，频道不可用日志记录失败类别。
`get_faithful_text` 优先复用已物化文本。字幕依次取直接邻居或同父节点的字幕文件、内嵌字幕和匹配的公开字幕。
默认缺少字幕时才转写音频分段，也可通过 `include_transcript_with_subtitle` 同时请求转写。
关键帧 OCR 独立执行。Resolver 以 `subtitle`、`transcript` 和 `text` 关系连接 `core.text.v1` 子块，
每种角色单独提交。指定 `materialize_missing=False` 时只读取已物化的子块。刷新会追加有变化的非空文本。
单个频道不可用时继续处理其他频道。媒体解析、提供方调用和 Agent Turn 在图事务外执行。

`get_faithful_text_channels` 返回每个频道的角色、持久化 Block ID 和总字符数，不在首轮消息内联大段预览。
Agent 通过 `resolver` 工具调用各频道 Block ID 的 `get_text` 获取正文；当任何工具输出超过 Agent 运行时阈值
（默认 8,000 字符或 200 行）时，运行时将其截断并缓存在 Thread 作用域内，同时按需暴露 `read_tool_output`
工具供 Agent 按 `output_id` 与 `offset` 翻页续读至 `has_more=false`，并在长对话下支持上下文自动/手动压缩。
视频本块以媒体事实参与词法检索，忠实文本和解读子块分别独立索引。
