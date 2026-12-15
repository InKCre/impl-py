## 0.6.0 - 2026-12-15

### Added

- 可用原 DAV 凭据和当前强 ETag 对单条任务发送 PATCH，补回勾选或修正完成时间，保留其他客户端的最新修改。

### Fixed

- 任务仅更换生成软件标识或显式声明默认公历时保留原版本，减少跨客户端同步的虚假冲突。


## 0.5.3 - 2026-12-15

### Fixed

- CalDAV 与 CardDAV 使用仍在历史内的同步令牌时只报告变更资源，包括已删除的项目。 (#incremental-sync)
- 复用按资源版本缓存的日历数据，减少大型集合 REPORT 和 PROPFIND 的数据库传输。 (#large-dav-reads)
- Nextcloud 写回结果未知时，后续修改会先核对远端版本，再用强 ETag 条件写回。远端已有目标内容时直接确认。发生冲突后，只有远端正文与当前意图完全一致时才确认恢复。运维可按当前失败 Job ID 重排已有记录。 (#nextcloud-writeback-recovery)
- 仅刷新修订时间的 CalDAV 任务写入保留原版本，避免待上传的完成操作产生虚假冲突。现有同步观测可记录任务的变化字段类别与冲突完成时间。


## 0.5.2 - 2026-12-14

### Changed

- 日历、任务和日志的词法搜索只索引本块中的业务字段，保留 UID、日期、时区、状态和重复规则。默认阅读和 DAV 同步仍还原完整资源。已有索引需重建后生效。 (#calendar-lexical)
- 收敛日历和任务扩展的维护说明。 (#orthogonal-knowledge)


## 0.5.1 - 2026-12-10

### Changed

- 记录 CalDAV 单资源操作和 REPORT 下发的版本，便于核对跨端同步差异。观测记录只包含协议元数据。


## 0.5.0 - 2026-12-07

### Added

- CalDAV 和 CardDAV 可以把新增的内嵌媒体保存到配置的可写存储或存储池。 (#attachment-storage)


## 0.4.8 - 2026-12-05

### Fixed

- 任务和日历事件的正文与提醒文案随原资源保存。用一次维护操作可以收回旧关系与独占的文本 Block。


## 0.4.7 - 2026-12-04

### Fixed

- CalDAV 启动时仅在存在 v1 记录时装载迁移所需的 DAV 图。旧集合提升后保留原发布状态。 (#skip-legacy-scan-on-startup)


## 0.4.6 - 2026-12-04

### Fixed

- 按集合 ETag 复用 CalDAV 与 CardDAV 的导出，减少全属性发现和重复导出时的数据库流量。 (#collection-export-cache)


## 0.4.5 - 2026-12-03

### Fixed

- 集合同步令牌、ctag 和 ETag 使用 PostgreSQL 计算的依赖摘要，避免发现和空同步反复传输整个集合的正文。单条资源 ETag 和首次同步枚举行为保持一致。 (#collection-sync-digest)


## 0.4.4 - 2026-12-02

### Fixed

- 已有资源的普通更新缩小到目标与属性，在需要提升旧资源或重绑引用时再核对集合。 (#target-only-update)


## 0.4.3 - 2026-12-02

### Fixed

- 单条 CalDAV PUT 按目标资源和需要重绑的引用保存差量，缩短大型集合批量同步的写锁等待。 (#247)


## 0.4.2 - 2026-12-02

### Fixed

- CalDAV 读取使用一致的数据库快照，避免列表发现和资源读取等待全局写锁而超时。 (#247)


## 0.4.1 - 2026-12-02

### Fixed

- 按请求路径读取 CalDAV 与 CardDAV 数据。发现只读取所需元数据，单资源和 multiget 按 href 读取，完整 REPORT 与写入按受影响的集合处理。要求 Host SDK 0.3.9 或更高的 0.3.x 版本。 (#scoped-graph)


## 0.4.0 - 2026-12-01

### Added

- 支持按日历集合启用的 Nextcloud 异步回写，需要 Core Host SDK 0.3.6 或更高的 0.3.x 版本。保留已有资源的 UID 与原始路径，使用条件 PUT，冲突保存在 Job，删除和移动不向外同步。 (#nextcloud-writeback)


## 0.3.1 - 2026-12-01

### Fixed

- 批量读取事件、任务和联系人的关联属性，减少大日历中的数据库往返，并保持条件写入的行锁。 (#dependency-batches)


## 0.3.0 - 2026-10-21

### Added

- 新增 CalDAV 和 CardDAV 第一方扩展，日历、任务和联系人共享信息库；电话、描述及媒体通过通用 Block 和 Relation 复用，支持旧记录原子迁移与 DAV 双向同步。 (#caldav)


# Changelog
