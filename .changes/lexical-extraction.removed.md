词法维护和重建不再下载图片、音频、视频或通用文件，也不再触发整批 OCR、转写或字幕提取。新索引按已保存的文件信息和独立文字块检索。重建后不能靠解码得到的尺寸、编码和时长搜到原件。文档投影仍可能联网，已配置的媒体解读和语义索引仍可产生模型费用。

请升级所有执行任务的 Peer。旧 Peer 仍可认领旧任务并发起提取。已保存的文字和历史版本保留，无需迁移。需要新文字时，在指定媒体的 Resolver 上调用 `get_faithful_text(materialize_missing=True)`。旧的 `get_text(context="lexical", materialize_missing=True)`、`materialize_lexical_children` 和 `maintain(materialize_missing=True)` 不再提供提取。私有扩展如用到内部 `missing_targets`，请改从关系仓库读取需要的目标。
