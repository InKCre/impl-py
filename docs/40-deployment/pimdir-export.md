# 从 Pimdir 导出本地资料

`scripts/export_pimdir.py` 从一个明确选择的 Pimdir 远端来源导出
邮件、联系人、日程和待办的原始正文，供 InKCre 的 EML/Maildir、ICS 和
VCF 导入工具逐集合使用。它是本地文件工具，需 Python 3.12+ 和 BLAKE3
Python 包，可由 uv 创建独立运行环境。

## 准备快照

1. 停止写入和收集对象，准备已经 checkpoint 的本地 Pimdir 快照。
   快照目录须包含 `pimdir.db` 和对应的 `objects/`。如需从运行中的
   Pimdir 建立快照，使用所属实现支持的一致备份操作。
2. 确认目录、数据库文件及已有 SQLite sidecar 归当前用户所有，且其他用户
   无访问权限（通常目录为 `0700`，文件为 `0600`）。
3. 确认要迁移的精确 `sources.source` 标识。它是 Pimdir 内部的来源标识，
   在同一个 store 内唯一。

工具使用 SQLite 的只读 immutable 连接，拒绝存在非空 `pimdir.db-wal`
或 `pimdir.db-journal` 的快照，并在扫描结束时检查数据库及 sidecar
是否发生变化。源目录中既有文件均保持原样。请保留快照直到迁移验收完成。
当前实现已用 `storage-v1.0.0` 对应的官方 schema 验证。

## 检查和导出

用替换后的路径和来源标识运行：

```sh
uv run scripts/export_pimdir.py inspect \
  --store /path/to/private/snapshot \
  --source selected-source

uv run scripts/export_pimdir.py export \
  --store /path/to/private/snapshot \
  --source selected-source \
  --output /path/to/private/new-export-directory
```

导出目的地必须是新目录，位于快照之外，其上级目录须归当前用户所有且
其他用户不可写。输出目录及子目录使用 `0700`、文件使用 `0600`，
不使用服务端的文件名或集合名构造路径。正文对象的哈希需符合 Pimdir
标准的文件名编码，读取时拒绝对象目录、分片目录和正文的符号链接，
验证文件长度和完整 BLAKE3 digest 后才能保留输出。
挂起队列、凭据、远端游标、收件人和主题等字段均不会出现在终端报告中。

两个操作在标准输出提供相同的聚合计数：

- `0` 表示所选集合内已检查的可迁移项目均可用，且没有发现需要关注的状态。
- `2` 表示检查或导出完成，但发现缺失、跳过、未同步或其他需关注的状态。
  导出结果可用于后续审阅和迁移。
- `1` 表示整个操作失败（如来源不存在、schema 不兼容、活动日志或
  I/O 错误）。若本次操作已经创建目的地，将清理本次未完成的导出。

退出码与项目原始正文的可迁移性有关。后续导入工具还会验证其中的
MIME、iCalendar 或 vCard 内容及目标集合。

## 导出结构

```text
new-export-directory/
  manifest.json
  items.jsonl
  queue.jsonl
  collections/
    000001/
      maildir/
        cur/
        new/
        tmp/
    000002/
      contacts/
        000000000001.vcf
    000003/
      events/
        000000000002.ics
      tasks/
        000000000003.ics
```

- `manifest.json` 保留 store id、incarnation、来源标识、原集合 id、
  名称、类型、父集合 id 与编号化目录的对应及计数。编号根据所选来源的
  集合 id 排序。迁移时使用其中的集合对应关系，逐个选择相应的目标集合。
- `items.jsonl` 每行记录一个所选集合内的 placement，含集合编号、Pimdir
  seq、相对输出文件路径（如已导出）及问题代码。绑定所选来源或由其保留的
  placement 还记录原有的 flags 信息。
- `queue.jsonl` 每行记录一个所选集合涉及且尚未应用的 queue 行，包括
  id、关联集合编号、状态及是否携带正文。队列内容和执行错误详情仍留在
  源 store 中。

邮件按 RFC 822 正文输出到各集合独立的 Maildir。已知系统 flags
映射到 Maildir 的 D、F、R、S、T 后缀，未知 flags 的邮件进入
`new/`。联系人按集合输出到 `contacts/`。同一原日历集合里
`summary.component=event` 的资源放到 `events/`，`task` 放到
`tasks/`，供日程和待办导入器分别使用。各文件保留完整原始 bytes，
包括邮件 MIME 附件和单个 VCALENDAR 资源内的全部主事件、例外、
时区组件等。

## 需要审阅的状态

工具以 `sources.source` 选择集合，并以 `bindings` 判断当前
placement 是否属于该来源。可迁移的活跃、无冲突 placement 使用
`items.object` 指向的共享当前正文。尚待推送的当前正文可以导出，
对应的 `pending_create`、`unreconciled_binding`、`remote_refusal`
仍在报告中标出。导出器不会执行队列或重新联网同步。

以下状态会出现在计数和项目报告中，相关项目需回到源 store 审阅：

- `missing_body`、`missing_object_row`、`missing_blob`、
  `corrupt_blob`、`unsafe_blob_path`、`invalid_object_hash`、
  `invalid_object_size`、`unreadable_blob`。正文缺失、损坏或
  不符合路径要求，不能导出。
- `shared_conflict`、`binding_conflict`。共享正文或来源同步发生
  未解决的冲突，当前正文及其分歧均留在快照中，避免自动选择冲突版本。
- `not_bound_to_source`、`tombstone`、`retained`。所选集合内
  没有该来源绑定的 placement、删除墓碑、或保留的历史项目。
- `unsupported_item`。没有对应导入格式的项目（例如 VJOURNAL、
  普通二进制文件或无法判定类型的日历资源）。
- `missing_summary`。没有 summary 的当前正文，邮件和名片仍可尝试
  原样导出；日历资源需要类型才能路由。

`queue_pending`、`queue_parked`、`queue_unconfirmed` 分别统计
未应用、已挂起和外部效果未知的相关动作。邮件集合报告中
`coverage_not_recorded`、`limited_coverage`、`open_round` 表示
缓存的完整覆盖范围未知、受时间限制或同步轮次未结束。即使检查无问题，
也需要用户确认选择的快照是否已经覆盖希望迁移的远端资料。

## 导入 InKCre

日程、待办和联系人可以分别导入，不依赖 Mail 或 People。只保留原有客户端时，也可以直接[连接 InKCre 的日历和通讯录](../../extensions/caldav/docs/global/pimalaya.md)。邮件导入步骤需要提供 `extensions.mail.import_archive` 的 Mail 版本。尚未启用时，可以先保留导出的 Maildir。

先根据 `manifest.json` 核对原集合到目标集合的映射，审阅项目与队列报告，
仅选择含正文的导出目录。邮件按所选来源建立一个本地 archive Source，
为每个原邮箱分别指定稳定、唯一的邮箱名称。同一来源多次导入时保持这些名称一致。
日程、待办和联系人各选择 InKCre 已存在的对应类型的 DAV 集合 URL。

在已准备依赖的 InKCre Python checkout 中运行。以下路径与上面的导出结构
示例对应，实际集合编号以 manifest 为准。默认只预览。

```sh
export_dir=/path/to/private/new-export-directory

pdm run python -m extensions.mail.import_archive "$export_dir/collections/000001/maildir" \
  --format maildir --archive "Pimdir Local" --mailbox "Inbox"

pdm run python scripts/import_dav.py --collection https://peer.example/caldav/inkcre/contacts/ \
  "$export_dir/collections/000002/contacts"
pdm run python scripts/import_dav.py --collection https://peer.example/caldav/inkcre/calendar/ \
  "$export_dir/collections/000003/events"
pdm run python scripts/import_dav.py --collection https://peer.example/caldav/inkcre/tasks/ \
  "$export_dir/collections/000003/tasks"
```

逐个核对预览计数和异常，确认邮件工具连接的是目标 InKCre 数据库，DAV
工具连接的是目标 InKCre 集合。确认后在原命令尾部添加 `--apply`。
DAV 工具通过终端输入 DAV 密码，或从当前进程的 `INKCRE_DAV_PASSWORD`
环境变量取得密码。账号和密码使用目标 InKCre 的配置。

应用后核对结果：

- 邮件导入报告的 `imported` 和 `existing` 之和应与成功解析的邮件
  placement 数相符。检查各邮箱的成员、flags、正文和附件。同一封邮件可
  出现在多个邮箱，复用一个 Email。
- DAV 导入报告的 `created` 和 `skip` 记录资源结果，导入器会读回验证
  新资源 UID 和内容。检查联系人的字段、任务以及日程的重复规则和例外。
  DAV 服务端可能重新序列化资源，原始字节仍在导出目录保存。
- 用相同参数再次执行应用。已成功导入的邮件应报告 `existing`，DAV
  资源应报告 `skip`。审阅所有冲突及失败后再完成迁移验收。

完整导入参数和格式限制见
[邮件归档导入](../../extensions/mail/docs/user/README.md) 和
[DAV 集合导入](../30-unit-tdd/caldav-extension.md)。

## 验证

工具只依赖本地合成数据即可回归验证：

```sh
uv run --no-project --with blake3 python -m unittest discover -s tests/pimdir -v
```

使用官方固定版本 schema 再运行同一组测试时，将
`PIMDIR_STORAGE_SCHEMA` 环境变量设为下载到本地的
[`migrations/storage/0001_init.sql`](https://github.com/pimalaya/pimdir/blob/storage-v1.0.0/migrations/storage/0001_init.sql)。
格式、对象校验、读取安全和源状态的依据为
[Pimdir storage-v1.0.0 规范](https://github.com/pimalaya/pimdir/blob/storage-v1.0.0/STORAGE.md)。
