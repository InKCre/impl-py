## 0.3.1 - 2026-12-01

### Fixed

- 批量读取事件、任务和联系人的关联属性，减少大日历中的数据库往返，并保持条件写入的行锁。 (#dependency-batches)


## 0.3.0 - 2026-10-21

### Added

- 新增 CalDAV 和 CardDAV 第一方扩展，日历、任务和联系人共享信息库；电话、描述及媒体通过通用 Block 和 Relation 复用，支持旧记录原子迁移与 DAV 双向同步。 (#caldav)


# Changelog
