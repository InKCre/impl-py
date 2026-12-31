# Python Peer 的 WebDAV Source

在执行采集的 Python Peer 上安装并启用 `inkcre/webdav`。扩展使用 Core 的 Source 类型注册、Collect Job 和可写 Storage 配置，无需新建数据库表。WebDAV 扩展的全局使用说明列出了具体配置示例和操作方式。

连接秘密由执行 Peer 的环境提供，保存的 Source 配置只引用连接 ID。每个秘密包含授权根 URL，覆盖该目录及其子目录。协议客户端先核对原点和路径分量，再发送凭据。对于目录清单中的每条路径，会检查是否属于当前目录的直接子资源。跳转不被跟随。

DAV 没有通用的目录清单分页协议，扩展以 `Depth: 1` 为遍历单位，每个目录清单单独限额，每个文件独立下载和提交。强 ETag 用于增量，请求时使用 `If-Match` 检查文件是否变化。以原件路径和内容摘要关联 Source 范围内的文件修订，保证没有 ETag 的文件亦可重复采集。旧快照留作证据。

收录的路径和内容摘要保存为 `extensions.webdav.revision.v1` 块。Source 锚点通过 `contains` 关联各快照，快照块以 `content` 关系关联使用 Core Storage 持有的 `core.file.v1` 原件块。对同一 Source 的修订写入在 Source 行锁下完成，以免并发采集产生重复快照。
