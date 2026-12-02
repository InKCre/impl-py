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
