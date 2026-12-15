## 0.3.1 - 2026-12-14

### Changed

- 整理本地文件读取分发的内部说明。 (#orthogonal-knowledge)

### Fixed

- 本地文件 v1 和 v2 只索引文件路径与原件状态。提取正文由正文块独立索引，阅读时仍显示最后一次成功提取的内容。已有文件索引需要执行一次词法重建。 (#local-lexical-projection)


## 0.3.0 - 2026-10-27

### Added

- 读取 Local Files v2 的 HTML、Markdown 正文，同时保持 v1 文字合同和失败保留。 (#hister-content)


## 0.2.0 - 2026-10-27

### Added

- Read the body, original location, and invalidation state of local file material without taking ownership of directory execution. (#local-files)


# Changelog
