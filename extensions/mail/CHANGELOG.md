# Changelog

This changelog records notable changes to this first-party Python Distribution
association. New entries are rendered from project-local fragments by [Towncrier](https://towncrier.readthedocs.io/).

<!-- towncrier release notes start -->

## 0.9.1 - 2026-12-27

### Fixed

- 实时检索会在超时前交付已检查的邮件，后续批次超时或断线时仍可从原位置继续。登录后立即断线时，允许在原有期限内重新连接并重试一次只读查询。 (#partial-fetch)


## 0.9.0 - 2026-12-27

### Added

- 实时邮件搜索可以按 UID 继续翻页。长邮件头、连续核验未命中及 QQ 组合检索均保留后续候选。需要 Python Host SDK 0.3.22。 (#live-search-pages)


## 0.8.5 - 2026-12-27

### Fixed

- 个人 QQ 邮箱实时搜索同时查询正文、主题和发件人，明确提示可能漏检。组合查询不可用时仍核验主题和发件人。 (#qq-search)


## 0.8.4 - 2026-12-26

### Fixed

- 连续实时搜索可复用已登录的只读连接和同类查询的探测结论。每次重新读取邮箱，访问参数变化、连接失效或邮箱重置时重新核验。 (#live-search-reuse)


## 0.8.3 - 2026-12-26

### Fixed

- 实时搜索记录脱敏的阶段耗时、搜索范围和候选计数，帮助判断慢查询和部分覆盖的原因。 (#search-diagnostics)


## 0.8.2 - 2026-12-25

### Fixed

- 修复 IMAP 邮箱的中英文实时搜索。正文搜索条件被忽略时，改查主题和发件人并标明覆盖范围。搜索失败时区分超时、登录失败、协议错误和邮箱不可用。 (#live-search)


## 0.8.1 - 2026-12-21

### Fixed

- Meetup 的单场活动链接会归为活动，普通刊物的默认自动补采规则会跳过这些链接。


## 0.8.0 - 2026-12-21

### Added

- 从刊物的标题、段落和更新列表离线识别直达链接，区分原文、PR、贡献者、活动和推广。可为选定刊物开启自动补采及摘要，需要 Python Host SDK 0.3.19。


## 0.7.0 - 2026-12-20

### Added

- 邮件 Resolver 可离线读出归档刊物的推荐链接、栏目与编者按，供整理行为选择。需要 Python Host SDK 0.3.18。 (#344)


## 0.6.0 - 2026-12-20

### Added

- 支持为已有邮件列表设置可检索的常用名，在刊物和普通邮件阅读之间切换。设置同时作用于历史和新邮件，保留原文、附件及来源关系。管理前请先更新使用同一信息库的 Mail 阅读插件。 (#mailing-list-settings)

### Changed

- 批量读取 IMAP 邮件头，按 UID 顺序处理正文。保留附件按需下载、已读标记和回填时间范围。 (#imap-reads)


## 0.5.0 - 2026-12-14

### Added

- 通过 Mail Source 锚点搜索 IMAP 邮箱，可查看尚未收录的邮件预览和原生定位，查询不更改已读标记。 (#source-search)
- Mail 的 MIME 部件可写入配置的外部存储，上传期间释放图数据库事务。 (#writable-storages)

### Changed

- 邮件标志随邮箱中的邮件位置保存，按邮箱独立同步。保留旧版标志块和已有引用。为邮件生成词法索引时只读取本块的主题或邮件标识。 (#mailbox-flags)
- 整理邮件与刊物阅读扩展的使用说明。 (#orthogonal-knowledge)

### Fixed

- 更正 Newsletter 指南的发布状态，直接链接邮件采集和阅读说明。 (#reader-guide)


## 0.4.0 - 2026-10-21

### Added

- 为具有有效 List-ID 或显式 Beehiiv 刊物声明的邮件建立刊物归档，提供保留原文的 newsletter 正文清理和文本索引，保留文章链接、功能参数及 MIME 多段正文。

  Newsletter HTML 的 lexical 投影仅提取可见文字，避免布局 Markdown 和属性派生的跳转地址污染摘要；default 投影、原文和阅读链接保留。已有索引需显式 rebuild。 (#newsletter)


## 0.3.2 - 2026-09-23

### Changed

- The Mail Source configuration schema now marks its password for password-style rendering without changing how it is read or saved.


## 0.3.1 - 2026-09-21

### Changed

- 声明兼容 Core Host SDK 0.3，保留 SDK 0.2 支持；不改变插件功能。


## 0.3.0 - 2026-09-19

### Removed

- 采用 Core Host 0.2 异步数据库合同，结束对旧同步 Host 窗口的兼容；发布为新的不可变 Extension 版本。 (#105)


## 0.2.1 - 2026-09-14

### Fixed

- 取消收集时等待同一次 IMAP 阻塞调用结束后再释放连接，避免取消提前释放锁或并行断连；使用有限的连接和读取超时，保留已恢复的 typed 配置。


## 0.2.0 - 2026-08-26
### Added
* Add the Python Distribution for the 0.2 Extension Release.

## 0.1.0 - 2026-08-17

### Changed

- Recorded the existing published Python Distribution as the Changie baseline.
