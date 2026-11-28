# 语义内容验收素材

共享 pytest fixture 调用 `generate_assets.py`，用仓库自有数据为每个 pytest 进程生成独立的 PNG、WAV、MP4、带字幕的 MKV、PDF、EPUB、ZIP 和通用二进制文件。手工运行生成器时，文件写入此目录并由 Git 忽略。

```shell
pdm run python tests/assets/semantic-content/generate_assets.py
```

RSS 集成用例用这些文件验证 enclosure 下载和媒体类型选择。媒体解释用例使用同一组字节验证字幕、PDF 正文和派生文本检索。
