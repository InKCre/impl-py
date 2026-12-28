# Changelog

This changelog records notable changes to this first-party Python Distribution
association. New entries are rendered from project-local fragments by [Towncrier](https://towncrier.readthedocs.io/).

<!-- towncrier release notes start -->

## 0.4.5 - 2026-12-28

### Fixed

- 兼容 Moe Memos 2.2 的新建及编辑请求，分别保存创建和更新时间。校验拒绝时记录脱敏的字段分类与原因。 (#moe-timestamps)


## 0.4.4 - 2026-12-20

### Changed

- Memos 新上传的附件将文件信息与存储指针一起保存为原件块的内容，附件 ID 和下载地址保持兼容。需要 Python Core Host 0.3.16 或更新版本。 (#attachment-file-content)


## 0.4.3 - 2026-12-20

### Changed

- 新上传的 Memos 附件直接使用语义原件的块 ID，文件信息和存储位置保存在同一个块上。旧附件继续沿用原有 ID，笔记中的附件顺序和下载地址保持兼容。新版本需要 Python Core Host 0.3.15 或更新版本。 (#attachment-original)


## 0.4.2 - 2026-12-16

### Changed

- 分页读取笔记、评论和附件时批量查询关系与内容块。保留附件顺序和归属校验，下载时按文件原有存储位置读取。 (#batch-reads)
- 整理 Memos 接入及附件验收说明。 (#orthogonal-knowledge)
- 在已迁移的 Core Host 0.3.13 上按索引读取笔记并分页读取评论，保留旧时间格式、归档筛选和现有翻页令牌。在 0.3.12 上继续使用原有读取方式。 (#pagination)
- Memos 更新时只解析一次附件标识，继续区分未选中、清空及有序替换。读取笔记时批量加载附件元数据，按原有顺序返回。 (#update-plans)

### Fixed

- 直接删除附件后，笔记里的其他附件保持原顺序并连续编号。从笔记移除存量共享附件时，保留其他笔记引用的原件。若多条笔记仍在引用同一附件，直接删除会返回 400。 (#attachment-writes)
- 修复 MoeMemos 编辑无位置笔记时，更新字段列表中的 location 导致整条笔记无法同步的问题。 (#moememos-location)


## 0.4.1 - 2026-12-10

### Fixed

- 按 Memos 0.29.1 的格式返回整秒时间戳，修复 Apple 平台的 Moe Memos 登录后无法加载笔记的问题。


## 0.4.0 - 2026-12-07

### Added

- 新附件可按配置分配到可写存储池。已有附件继续按各自的存储地址读取和删除。 (#writable-storage-pool)
- Memos 支持为新上传的附件选择外部可写 Storage，已有附件继续使用原存储。 (#237)


## 0.3.0 - 2026-09-21

### Added

- 通过 Memos 自有的 Peer 能力提供客户端连接地址，使用 Core 公共 HTTP 地址入口。
  鉴权读取当前已保存配置，使其他 Peer 正常修改或撤销 PAT 后的后续请求无需重启即可生效。


## 0.2.0 - 2026-09-19

### Removed

- 采用 Core Host 0.2 异步数据库合同，结束对旧同步 Host 窗口的兼容；发布为新的不可变 Extension 版本。 (#105)


## 0.1.1 - 2026-08-17

### Fixed

- Made the Memos Python Distribution reproducibly buildable and publishable.
