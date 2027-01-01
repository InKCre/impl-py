# 用 x-monkey 保存帖子

核对脚本使用的自部署地址，从可信 HTTPS 页面确认接入。连接成功后用一篇已捕获素材验证能在信息库回读。过期后通过同一可信部署重新接入。更多会话与撤销限制见[归档信任边界](https://github.com/InKCre/docs/blob/main/20-product-tdd/twitter-archive-contract.md#连接信任)。

提交帖子或媒体时，随附的 `users` 不会创建或更新用户资料。每一项返回 `unchanged`，原因字段说明如何单独保存。只有 UID 的作者在用户资料查询中返回 `missing`。

需要保存资料时，向同一个归档提交接口单独提交 `users`，例如 `{"users":[{"id":"17","name":"示例作者","handle":"example"}]}`。已归档且作者 UID 一致的帖子也会关联这份资料。

新版脚本提交的 `merge: "explicit"` 适用于独立的用户资料更新。未提供的字段沿用旧值，允许清除的资料字段可用 `null` 表示已确认不存在，空字符串和空列表则保留为空。帖子和媒体仍须省略未知字段。收到 422 时，本批尚未写入，可查看响应的 `detail`，或按请求时间查找 `http.validation_failed` 的首个字段路径和校验类别。未知字段名隐藏为 `*`。
