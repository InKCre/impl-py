# Python Peer 的 WebDAV 客户端

与 WebDAV 来源共用连接。扩展挂载的管理接口沿用 Peer JWT。它们操作配置中的远端目录。若将来要让外部 WebDAV 客户端挂载信息库，应由 WebDAV Sink 提供对外协议。

## 接口

下表路径相对于 `/webdav/sources/{source_id}`。路径参数 `path` 由客户端按普通查询参数编码一次。目录以 `/` 结尾。根目录只支持浏览，跨根、跳转、排除路径和路径穿越会被拒绝。

| 操作 | 请求 | 输入 |
| --- | --- | --- |
| 列出直接成员 | GET `/entries` | 查询参数 `path`，省略时列根目录 |
| 流式下载 | GET `/file` | `path`，可传 `If-Match` |
| 创建或覆盖 | PUT `/file` | `path` 和原始字节流。省略 `If-Match` 仅创建，替换需提供当前强 ETag |
| 新建目录 | POST `/directory` | `path` |
| 移动、改名或复制 | POST `/transfer` | JSON 字段 `operation`（`move` 或 `copy`）、`path`、`destination`、`etag` |
| 删除文件或整棵目录 | DELETE `/entry` | `path` 和 `If-Match` |

有些服务器在目录清单中列出 ETag，却拒绝用该版本操作目录。仅在能接受目录内容并发变化时，可为目录明确传入 `*`（`If-Match` 或 `etag`），只检查其存在。文件不接受此选项。客户端不会在 412 后自动降低条件。引用读取还会核对已知的字节数。若服务器在同一时间粒度内复用版本号，且大小及修改时间都没有变化，单靠目录清单无法发现这次修改。

写入成功返回 `applied` 和 `refresh_job`。如刷新任务无法提交，返回 `warning`，此时只重试 Collect。遇到 412 先重读目录，核对版本和目标冲突。网络中断或服务器报告多状态写入错误时，先核对远端实际结果。显式 MOVE 随刷新保留块身份和目录下的引用。外部改名缺少可靠身份时按旧路径消失、新路径出现处理。

## 图与事务

每次遍历复用一个 HTTP 会话，以 Depth 1 读取目录并限制并发，完整清单到齐前不持有图事务。提交时在 Source 行锁下比对版本、批量写入变化并更新状态。普通文件存放 `pointer` 和 `file_metadata`，指针由内置 WebDAV Storage 解释，带相对路径、可用的强 ETag、修改时间和预期字节数。自管对象仍使用 UUID。文件夹由 `core.files.folder.v1` 解释，成员由 `contains` 关系表达。旧版 `extensions.webdav.revision.v1` 继续链接到原件快照。

安装这版扩展前先升级到支持 core-py SDK 0.3.25 的 Core 并同步内置目录。所有读取 Peer 都要配置相同连接。连接变量缺失、过期或指向其它根目录时，应修正部署配置，不能靠重新采集修复凭据。
