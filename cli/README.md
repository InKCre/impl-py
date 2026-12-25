# InKCre CLI

使用已获准的部署连接。从命令行自身的帮助获取当前版本的操作。先确认选中的环境再发出写入。

[用户指南](https://inkcre.dev/guide/connect-cli) · [独立开发验证](docs/development.md)

用 `inkcre-cli upload <文件> [更多文件…]` 上传本机文件。每项返回文件块 ID 或错误，可使用 `--json` 获取结构化结果。文件大小上限为 16 MiB。
