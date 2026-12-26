# 人物与身份

如果你只想从通讯录查往来邮件或日历邀请，可以[直接从名片查询](#从名片找到邮件和邀请)，无需创建人物或启用 People。

例如，林明换了工作，你在两个通讯录里各有一张他的名片。保留这两张原始名片，可以分别核对它们的来源。需要把新旧邮箱和 GitHub 身份放在一起查时，再创建一个人物，分别确认名片描述的是谁、他在什么时间使用哪个邮箱。

`inkcre/caldav` 通过 CardDAV 管理原始名片。People 引用名片已有的块 ID，不复制名片字段，也不会把确认关系写回通讯录。人物只保存你给出的名称和新建请求的去重键。身份关系还可以引用已有的邮件地址、GitHub、哔哩哔哩和 X 用户资料块。扩展不连接外部服务。

## 查找和核对

启用 `inkcre/people`，为所选 MCP Sink 授予该扩展的读取权限。在 `query_extensions` 中调用 `help("people")` 查看当前函数。用 `people_find({"name": "林明"})` 按完整姓名查询，结果保留所有同名人物的块 ID。

```python
people_get({"person": 42, "on": "2026-04-10"})
```

将示例 ID 换成实际编号。`on` 只返回当天有效的确认记录，省略时返回所有时期的记录。每条记录提供来源块编号、类型、关系编号及依据。可用 `open_entities` 查看对应的原始资料。

名片上的地址可能由多人共用。一张名片描述某人，不代表卡片上每个邮箱都由此人独占。若要关联邮箱，另行核对并确认邮件地址块。名片改动、身份同名、正文引用和通讯录导入都不会自动确认身份。

## 确认与撤销

仅在需要整理时额外授予该扩展写入权限。在 `run_extension_action` 中提交已核对的操作。以下示例中的 81 是联系人块，93 是邮件地址块。先核对来源再替换。

```python
p = people_create({"name": "林明", "key": "ee28932a-937e-44e6-8188-b3adaac84bb7"})
people_confirm({"person": p, "identity": 81, "basis": "本人提供的名片"})
people_confirm({"person": p, "identity": 93, "basis": "本人确认的工作地址", "since": "2026-04-01"})
people_get({"person": p})
```

为每次新建人物生成单独的 UUID。上例仅用于演示。重试原操作时沿用原值，避免重复创建。姓名相同的两个人使用不同 UUID。一个程序内的写入一起提交，任意一步遭拒均不保存。若提示结果未知，先查证当前记录。

同一人物与同一身份在一段时间内只保留一项决定。`since` 包含当天，`until` 不含当天。省略一端表示该端不限。可将同一个共享地址关联给多人。

更正时先读取该人物的关系。将人物 ID 和要撤销的关系 ID 传入 `people_revoke({"person": 42, "relation": 207})`。撤销只移除该项确认，保留人物、名片、账号和原邮件。核对后可以在同一个写入程序中撤销旧记录并提交新依据。

## 从名片找到邮件和邀请

查询名片和邀请只需在 MCP Sink 上授予 `inkcre/caldav` 读取权限。要查邮件，再授予 `inkcre/mail` 读取权限。用 `help("caldav")` 和 `help("mail")` 核对当前 Peer 提供的函数。

从名片出发时，先用 `caldav_contacts({"name": "林明"})` 找到目标卡片。遇到同名时，核对通讯录和地址。假设选中的卡片为 81，下面的只读程序会按卡片上列出的地址寻找往来邮件。

```python
cards = caldav_contacts({"contact": 81})["contacts"]
emails = cards[0]["emails"] if cards else []
mail_correspondence({"addresses": emails}) if emails else None
```

这次查询没有建立任何身份关系。默认只匹配邮件头中的发件、收件和抄送地址。核对结果中的参与角色和 `address_block` 后，可以按前文单独确认一个地址。共享邮箱的往来仍需查证具体经手人。

## 从已确认的人物找到邮件和邀请

要用下面的示例从已确认的人物出发，需在同一 MCP Sink 上额外授予 `inkcre/people` 读取权限。在 `query_extensions` 里可以一次取回相关邮件和邀请。这个示例从人物 42 在指定日期有效的身份中挑出邮件地址。请按实际情况替换日期和 ID。

```python
p = people_get({"person": 42, "on": "2026-04-10"})
ids = [r["identity"] for r in p["bindings"] if r["resolver"] == "extensions.mail.email_address.v1"]
rows = mail_addresses({"blocks": ids}) if ids else {"addresses": [], "missing": []}
addresses = [r["address"] for r in rows["addresses"]]
{
    "missing": rows["missing"],
    "mail": mail_correspondence({"addresses": addresses}) if addresses else None,
    "meetings": caldav_invitations({"addresses": addresses}) if addresses else None,
}
```

`on` 只筛选身份的有效日期。结果展示这些地址的使用线索，跨越身份有效期的记录不能直接归到该人物。需限定邮件时间时，在 `mail_correspondence` 中使用 `since` 和不含当天的 `before`。邀请按日历中记载的原始时间、角色和回复状态核对，接受邀请不等于出席。

以上示例只取首批结果，每批至多传 100 个 Mail 地址或 50 个 DAV 地址。检查 `missing` 及 DAV 结果的 `omitted`。继续查询时保持过滤条件一致，分别把邮件的 `next_cursor` 传给 `cursor`，把 DAV 的 `next` 传给 `after`。游标非空的页即使无匹配也需要继续。
