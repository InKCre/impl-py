# Changelog

此文件由本 Distribution 的 Towncrier 发布片段生成。

<!-- towncrier release notes start -->

## 0.2.0 - 2026-12-29

### Added

- 媒体检索可以读取 B 站视频封面，结果明确标注封面来源。 (#media-cover)
- 新增 B 站收藏夹的 Python 读取 Distribution，解释同一插件 Web 采集的账号、收藏夹、视频和收藏条目 v1 图，为现有词法索引提供标题与简介投影；不采集源站、不保存视频二进制。 (#reader)

### Changed

- 整理收藏采集与读取分发的维护入口。 (#orthogonal-knowledge)
- 说明 Python 分发如何读取和索引其他 Peer 已采集的收藏图，以及浏览器采集所需的分发。 (#reader-guide)
