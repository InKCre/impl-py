# Changelog

This changelog records notable changes to this first-party Python Distribution
association. New entries are rendered from project-local fragments by [Towncrier](https://towncrier.readthedocs.io/).

<!-- towncrier release notes start -->

## 0.4.3 - 2026-12-20

### Changed

- Telegram 下载媒体后将文件信息与存储指针一起保存为原件块的内容。需要 Python Core Host 0.3.16 或更新版本。 (#materialized-file-content)


## 0.4.2 - 2026-12-20

### Changed

- 新收件的 Telegram 媒体保留消息身份和 caption 关系，下载的原件保存通用文件元数据。已保存的旧附件仍可补取。 (#media-message-root)


## 0.4.1 - 2026-12-14

### Changed

- 整理 Telegram 收件扩展的授权和维护入口。 (#orthogonal-knowledge)

### Fixed

- 生成附件检索文字时只读取本地元数据，避免访问文件副本。 (#local-projection)


## 0.4.0 - 2026-12-03

### Added

- Telegram Sources can receive authenticated webhooks and collect messages on HTTPS deployments that wake on demand. Existing Sources can keep polling. (#webhook)
- Telegram 附件可写入配置的外部存储，上传期间释放图数据库事务。 (#writable-storages)


## 0.3.2 - 2026-09-23

### Changed

- The Telegram Source configuration schema now marks its bot token for password-style rendering without changing how it is read or saved.


## 0.3.1 - 2026-09-21

### Changed

- 声明兼容 Core Host SDK 0.3，保留 SDK 0.2 支持；不改变插件功能。


## 0.3.0 - 2026-09-19

### Removed

- 采用 Core Host 0.2 异步数据库合同，结束对旧同步 Host 窗口的兼容；发布为新的不可变 Extension 版本。 (#105)


## 0.2.0 - 2026-08-30

### Added

- Collect useful text, captions, and attachment metadata sent directly to one sender-bound Telegram bot inbox.

### Removed

- Remove webhook and unbound polling Source configuration; existing Telegram message Blocks remain readable.


## 0.1.0 - 2026-08-17

### Changed

- Recorded the existing published Python Distribution as the Changie baseline.
