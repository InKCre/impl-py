# inkcre-ext-webdav Changelog

<!-- towncrier release notes start -->

## 0.2.1 - 2027-01-01

### Fixed

- WebDAV 目录读取和显式下载在收到响应前遇到连接中断时有限重试，禁止自动重放写入。错误、重试和恢复可通过 webdav.exchange 排查。 (#reconnect)


## 0.2.0 - 2027-01-01

### Added

- WebDAV Source 按目录同步引用，支持正则排除路径和远端文件管理。既有修订快照保留，新采集不再保存原件副本。 (#references)


## 0.1.0 - 2026-12-31

### Added

- 可从限定的 WebDAV 目录只读采集已有资料，按路径和内容保留原件版本，并利用强 ETag 跳过未变化的文件。 (#collection)
