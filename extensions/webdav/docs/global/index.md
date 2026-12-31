# WebDAV 资料来源

WebDAV Source 通过已有 DAV 目录采集资料原件，每个 Source 可指定一个根目录。原有的 WebDAV Storage 是归 InKCre 管理的二进制写入位置，这里读取 Nextcloud 等服务中的既有文件。Source 使用 `PROPFIND (Depth: 1)` 逐目录遍历，只使用 `GET` 下载文件，不修改远程目录。

## 配置

在执行采集任务的 Peer 中配置一个专用环境变量，名称形式为 `INKCRE_WEBDAV_CONNECTION_<ID>`。其值为 JSON（下例是合成数据）：

```json
{
  "root_url": "https://dav.example.org/remote.php/dav/files/user/finance/",
  "username": "user",
  "password": "APP_PASSWORD"
}
```

请通过部署的秘密配置机制提供该值。连接根目录约束该凭据可发送到的 HTTPS 主机和路径，建议使用服务端限制为所需目录的只读账号。配置 URL 应为目录 URL，末尾包含 `/`，允许 URL 编码的目录名。HTTP 仅限本机回环地址测试。

安装并在执行 Peer 启用 `inkcre/webdav` 后，新建 Source，类型为 `extensions.webdav.source.Source`，配置如下：

```json
{
  "collection_url": "https://dav.example.org/remote.php/dav/files/user/finance/",
  "connection_id": "FINANCE"
}
```

上例使用环境变量 `INKCRE_WEBDAV_CONNECTION_FINANCE`。Source 配置只保存连接 ID 与目录，普通 Source API 不传递凭据。目录可以是连接授权根目录或其子目录。连接仅存在于配置了相应秘密的 Peer。

Source 的 Storage 字段指定 InKCre 存放已采集原件的位置。省略则使用 Core 默认 Source Storage（默认 PostgreSQL）。可以将其配置为其他 InKCre 可写 Storage。应为 InKCre 选择独立于原件目录的存储位置。

## 采集及查阅

使用普通 Source 的 Collect 命令启动采集，也可以通过现有 Job 调度定期运行。每份原件保留相对路径、采集时服务器报告的修改时间（如有）和内容摘要。每次按目录遍历，通过强 ETag 跳过已采集的文件版本。无 ETag 时，通过内容 SHA-256 复用原件。文件变更会保留新旧快照，远程移除不会清除已收入的信息库原件。根目录下的同源文件才会被访问，HTTP 跳转不会被跟随。

采集结果关联到该 Source 的锚点块，`extensions.webdav.revision.v1` 包含可检索的远端路径、URL、内容摘要，并关联一个可通过现有文件读取工具打开的 `core.file.v1` 原件块。搜索路径或文件名可定位账单，再通过同一文件块使用现有的账单导入工具。

`request_timeout_seconds` 默认为 30 秒，`max_listing_bytes` 默认为 8 MiB（每次目录清单），`max_file_bytes` 默认为 16 MiB（每文件）。超限和其他读取失败会使任务报告失败，已成功收录的文件仍可安全重试。
