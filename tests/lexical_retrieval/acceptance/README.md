# 多模态词法检索验收

本用例下载 NASA 的《GPM: Meet the Team: Dave McComas》，将画面、音轨、视频和原作字幕写入 PostgreSQL 的二进制存储，检查多模态提取、解读和词法召回。运行会把测试材料发送给阿里云百炼，可能产生费用。

在 Python 工作树根目录执行。先加 `--collect-only` 可只列用例。正式运行前从环境提供 `INKCRE_ACCEPTANCE_AI_API_KEY`、`INKCRE_ACCEPTANCE_AI_BASE_URL` 和 `INKCRE_ACCEPTANCE_MULTIMODAL_MODEL`。用例只读取这些变量，不读取本地凭据别名。

```sh
pdm run test:multimodal-acceptance --isolated
```

临时库随命令退出回收。手工选库和其他模型场景见[真实服务验收](../../../docs/40-deployment/development-environment.md#真实服务验收)。

[素材准备脚本](prepare_media_assets.py) 固定源地址、ETag 和 SHA-256。脚本提取一帧和原始音轨，把作者提供的 WebVTT 字幕封装进 Matroska，保留原始音视频流。原文件和派生文件均缓存在 Git 忽略的 `.assets/`。授权和署名请查阅 [NASA 媒体使用指南](https://www.nasa.gov/nasa-brand-center/images-and-media/)。
