# Changelog

This changelog records notable changes to this first-party Python Distribution
association. New entries are rendered from project-local fragments by [Towncrier](https://towncrier.readthedocs.io/).

<!-- towncrier release notes start -->

## 0.4.0 - 2026-12-20

### Added

- 可直接复用已收录的 GitHub 仓库作为跨来源引用，也可以显式指定 GitHub 来源补采仓库首页。需要 Python Host SDK 0.3.18。 (#344)

### Changed

- 简化 GitHub 收藏扩展的使用和维护入口。 (#orthogonal-knowledge)


## 0.3.2 - 2026-09-23

### Changed

- The GitHub Source configuration schema now marks its token for password-style rendering without changing how it is read or saved.


## 0.3.1 - 2026-09-21

### Changed

- 声明兼容 Core Host SDK 0.3，保留 SDK 0.2 支持；不改变插件功能。


## 0.3.0 - 2026-09-19

### Added

- 为 GitHub Resolver 增加绑定事务的异步身份查询，继续按 node_id 协调已有 Block，并明确拒绝重复身份。 (#105)

### Removed

- 采用 Core Host 0.2 异步数据库合同，结束对旧同步 Host 窗口的兼容；发布为新的不可变 Extension 版本。 (#105)


## 0.2.0 - 2026-08-24
### Added
* Synchronize the authenticated account's Stars, Lists, memberships, and repository ownership as reusable graph facts.

## 0.1.0 - 2026-08-17

### Changed

- Recorded the existing published Python Distribution as the Changie baseline.
