# Changelog

This changelog records notable changes to this first-party Python Distribution
association. New entries are rendered from project-local fragments by [Towncrier](https://towncrier.readthedocs.io/).

<!-- towncrier release notes start -->

## 0.10.0 - 2027-01-01

### Added

- Support opt-in x-monkey bookmark capture, ordered lists, and explicit membership changes across archive and Bookmark Source reads. (#bookmark-evidence)


## 0.9.4 - 2027-01-01

### Fixed

- 修复新版 x-monkey 带 merge=explicit 提交归档时的 422，区分用户资料中的缺省、显式清除与空值。 (#x-monkey)


## 0.9.3 - 2026-12-31

### Fixed

- 向原件索引区分视频超限、媒体格式不符和上游响应异常，保持手动归档的 HTTP 错误契约。 (#source-diagnostics)


## 0.9.2 - 2026-12-31

### Fixed

- X 视频读取和保存按码率降序选择符合下载大小限制的版本，超限时继续尝试较小版本。 (#media-variants)


## 0.9.1 - 2026-12-29

### Fixed

- 修复 X 返回 Available 时远程预览被跳过的问题。扩展启动时清理旧记录中的错误标记，保留真实不可用原因。媒体检索可以直接读取可用的照片和视频。 (#media-availability)


## 0.9.0 - 2026-12-20

### Added

- 可从已归档帖子的 URL 实体发现引用，不调用 X API。需要 Python Host SDK 0.3.18。 (#344)

### Changed

- 归档接口与本地模型复用一致的 V1 字段校验，保持归档格式和存储格式兼容。


## 0.8.1 - 2026-12-14

### Changed

- 归档帖子时默认只保存作者 UID，复用已有用户，仍为收藏账号保留书签关系。单独提交用户资料会关联已有帖子。按作者 UID 可检索帖子，作者改名不再使帖子索引过期。 (#author-uid)
- 整理归档接入、收集及媒体阅读说明。 (#orthogonal-knowledge)


## 0.8.0 - 2026-12-11

### Added

- 可指定常规采集的媒体存储或存储池。新一批归档先保存原生元数据，再由 Job 保存可获取的 X 图片和 MP4。 (#collect-media)


## 0.7.0 - 2026-12-07

### Added

- 通过 Core Peer 将已归档的 X 图片、视频和 GIF 保存到指定的可写 Storage 或可写存储池。 (#twitter-media-storage)
- 持久化授权账号对主帖的历史书签证据。采集与回填沿用 Core 的 Source 锚点，不写来源关系，并在选中主帖需要写入时解析账号身份。 (#184)


## 0.6.0 - 2026-11-04

### Added

- Bookmark Source 支持显式限定跳过数量、保存数量和分页大小的历史回填；逐页保存，在 Job 结果中报告已完成页面的计数，不推进普通采集游标，遇到重复帖子或循环游标时停止。


## 0.5.0 - 2026-10-21

### Added

- 支持以现有 JWT 连接 x-monkey，保存与合并用户、帖子和媒体元数据，与 Bookmark 共用原生身份；媒体保持按需读取，会话默认七天并自动续签。


## 0.4.1 - 2026-09-21

### Changed

- 声明兼容 Core Host SDK 0.3，保留 SDK 0.2 支持；不改变插件功能。


## 0.4.0 - 2026-09-19

### Removed

- 采用 Core Host 0.2 异步数据库合同，结束对旧同步 Host 窗口的兼容；发布为新的不可变 Extension 版本。 (#105)


## 0.3.1 - 2026-09-14

### Fixed

- 配置与 state 已由 runtime 恢复时直接使用 typed 值，保留真正的输入边界校验。


## 0.3.0 - 2026-08-26
### Added
* Add the Python Distribution for the 0.3 Extension Release.

## 0.2.1 - 2026-08-25
### Fixed
* Kept OAuth App credentials visible in setup and narrowed Core status to runtime-owned state.

## 0.2.0 - 2026-08-17
### Added
* Added the guided OAuth and Bookmark Source setup wizard.

### Changed
* Limited the Core setup protocol to OAuth and account operations; Bookmark Source scheduling now uses ordinary deployment resources.

## 0.1.1 - 2026-08-17

### Changed

- Recorded the existing published Python Distribution as the Changie baseline.
