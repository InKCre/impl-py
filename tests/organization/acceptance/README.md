# 视频媒体解读 L3 实测

这组验收通过真实 PostgreSQL 二进制 Storage 写入视频，由媒体解读行为执行，再读回图谱及检索结果。Model Studio 负责 ASR 和 OCR，也默认提供 Agent 聊天。可通过 OpenAI Responses 运行聊天 Agent。OpenSubtitles REST API v1 提供公开字幕。

## 运行

按[独占 PostgreSQL 回归](../../../docs/40-deployment/development-environment.md#独占-postgresql-回归)启动一个专用、可丢弃的 pgvector 实例，用迁移角色执行 `pdm run db:init --profile development`。用该实例的 `inkcre_core` 连接运行验收。用例会清空该实例的图谱、二进制 Storage、Job 和检索数据。

通过运行环境提供凭据。

| 变量 | 用途 |
| --- | --- |
| `INKCRE_TEST_DATABASE_URL` | 已初始化的独占 PostgreSQL 业务角色连接 |
| `INKCRE_ACCEPTANCE_AI_API_KEY`、`INKCRE_ACCEPTANCE_AI_BASE_URL` | Model Studio API key 与 OpenAI-compatible API 根地址 |
| `INKCRE_ACCEPTANCE_OPENSUBTITLES_API_KEY` | OpenSubtitles REST API v1 的应用 key |
| `INKCRE_ACCEPTANCE_OPENSUBTITLES_USERNAME`、`INKCRE_ACCEPTANCE_OPENSUBTITLES_PASSWORD` | 可选的 OpenSubtitles 登录凭据，成对提供 |
| `INKCRE_ACCEPTANCE_VIDEO_CHAT_MODEL` | Model Studio 聊天模型，须支持图像输入及工具调用，默认 `qwen3.5-omni-flash` |
| `INKCRE_ACCEPTANCE_OPENAI_API_KEY` | 可选。提供后，Agent 聊天使用 `core.openai-responses.v1` |
| `INKCRE_ACCEPTANCE_OPENAI_BASE_URL` | 可选的 OpenAI Responses API 根地址 |
| `INKCRE_ACCEPTANCE_OPENAI_MODEL` | OpenAI Responses 聊天模型，默认 `gpt-6-luna` |
| `INKCRE_ACCEPTANCE_OPENAI_REASONING_EFFORT` | OpenAI Responses 推理强度，默认 `high` |
| `INKCRE_ACCEPTANCE_VIDEO_ASR_MODEL`、`INKCRE_ACCEPTANCE_VIDEO_OCR_MODEL` | ASR、OCR 模型，默认均为 `qwen3.5-omni-flash`。账号具备权限时也可指定 `qwen3-asr-flash` 和 `qwen-vl-ocr` |
| `INKCRE_ACCEPTANCE_VIDEO_EVIDENCE_PATH` | 可选 JSON 输出路径，记录已通过场景的图谱正文、字幕及提取边的 `relation_content`、完整 Markdown。序列化时检查凭据泄漏 |

```sh
pdm run pytest tests/organization/acceptance/test_media_interpretation_video_live.py -q -s
```

验收将 Model Studio 请求间隔设为至少两秒，整套执行需数分钟。

六组用例均通过后，按需在同一独占实例上运行 `pdm run test:database`，并同时提供该实例的 `MIGRATION_DATABASE_URL`。完成后销毁该测试实例和卷。

## 覆盖

| 场景 | 验收结果 |
| --- | --- |
| NASA GPM 内嵌字幕 | 从视频提取带时间戳的字幕，跳过 ASR，执行 OCR，写入 Markdown。词法检索可找到字幕和解读 |
| 无字幕 NASA GPM 发言 | PyAV 保留音视频轨，重复原片以产生多段输入。每段 MP3 经真实 ASR 转写，Agent 写入基于发言内容的解读 |
| 无声技术简报 | 三张静态幻灯片从 108 帧缩减到三次 OCR，保存三张画面的文字和综合解读 |
| 大视频与图谱外挂字幕 | 大于 7.5 MiB 的二进制视频经显式 `subtitle` 边关联 SRT，共享父 Block 下另有一份未关联的 SRT 用来验证归属。视频标题来自文件元数据。自动 Job 优先整理已标记的视频，再发现未标记视频。重跑跳过已解读视频，显式重算写入 `edited` 修订 |
| OpenSubtitles | 完整《Sintel》经真实标题查询、字幕下载和解析产生带来源依据的外部字幕，同时执行 ASR。三秒仿录屏参与真实 moviehash 查询，没有附加字幕 |
| 超长字幕分页 | 真实 Agent 通过 `resolver.get_text` 触发运行时工具输出截断，再经 `read_tool_output` 翻页续读并通过 `submit_graph` 写入同时涵盖开场主题和尾部决策的 Markdown |

NASA 素材沿用[词法检索验收的固定版本](../../lexical_retrieval/acceptance/README.md)。短片《Sintel》由 Blender Foundation / Durian Open Movie Project 制作，采用 CC BY 3.0。用例从 Internet Archive 下载全片并校验 SHA-256。下载缓存位于 Git 忽略的 `.assets/`，派生视频位于 pytest 临时目录。[素材和许可](https://durian.blender.org/about/)

Agent 通过 `submit_graph` 保存主解读 Block，并可在同一次提交中附加有独立复用价值的实体或主张。
