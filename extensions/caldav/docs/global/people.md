# 在 MCP 中按人查询

本扩展通过 CardDAV 管理通讯录，通过 CalDAV 管理日历。可以直接用名片上的邮箱查邀请，无需启用 People。新建或修改名片不会自动创建人物，也不会确认邮箱归属。

使用支持扩展程序的 Python Host SDK 0.3.21 或更高版本。在 MCP Sink 的 `extensions` 中授予 `inkcre/caldav` 读取权限后，用 `query_extensions` 执行 `help("caldav")` 查看函数签名和分页方式。此能力只读，查询活跃的 DAV 集合成员，不读取照片或附件内容。

```python
# 按已知名片 Block ID 查姓名和原有邮箱，也可按邮箱或姓名精确找卡片。
caldav_contacts({"contact": 123})
caldav_contacts({"email": "person@example.invalid"})
caldav_contacts({"name": "示例联系人"})
caldav_contacts({})

# 按名片中的邮箱查日历原生邀请属性。
caldav_invitations({"addresses": ["person@example.invalid"]})
```

以上查询返回 `block`（名片或日历资源的 Block ID）、`collection`（所属通讯录或日历集合的 Block ID）。邮箱仅规范化域名（统一 IDNA 与大小写），保留 `@` 前本地部分的大小写。姓名采用 Unicode 规范化及不区分大小写的完整值比较。联系人结果含姓名、原有邮箱和通讯录路径；邀请结果含原生 UID、组件类型、组织者或受邀者角色、邮箱、原有 PARTSTAT、RECURRENCE-ID、DTSTART 和时间属性参数。重复事件的例外单独返回，不展开规则计算出的实例。PARTSTAT 的 `ACCEPTED` 表示资料中记录了接受邀请，实际出席情况需要其他证据。

两种查询均可传 `collection` 限定集合，并以 `limit`（1–100，默认 50）控制每页上限。按块 ID 推进候选范围，可能出现没有匹配项但仍需继续的页面。用相同查询条件将返回的 `next` 作为下一次的 `after`，直到 `next` 为 `null`。`complete` 说明本页是否已到扫描末尾且没有无法解释的资料。`scanned` 为本页检查的候选资源数，非空 `omitted` 列出本页无法建立可靠事实的块 ID。分页在同一次查询程序中共享数据库读快照；跨程序多次读取时，资料可能同时被 DAV 客户端修改。
