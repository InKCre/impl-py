# 临时下载

Peer 通过 `/downloads?file=…` 向浏览器提供程序生成的文件。链接中的随机令牌就是访问凭据，无需登录，15 分钟内有效。

下载地址使用当前 Peer 配置中的 `http_public_base_url`（Public HTTP URL），未设置时不能生成链接。隧道或反向代理需要将 `/downloads` 转发到同一 Peer 并保留查询串，代理访问日志应省略查询串。

文件保存在生成它的 Peer 进程内存中，总量不超过 32 MiB 和 128 个文件。部署多副本时将下载路由到同一实例。Peer 重启后需重新导出。停用扩展或 Sink 不会撤回已发出的链接。

## 上传本机文件

`POST /files?filename=<URL 编码的文件名>` 接收单个文件的原始字节，需要普通 Core REST Peer JWT。文件名应是可打印的基本名称。请求可用 `Content-Type` 声明媒体类型。省略时优先按扩展名推断，再按内容签名检测，未知类型用 `application/octet-stream`。服务端在读取请求体时实施 16 MiB 上限，超限返回 413。

成功响应含 `id`、`filename`、`media_type`、`size` 和 `reused`。同一个库中，通过这个接口上传的字节、文件名和媒体类型都相同时返回同一文件块 ID，`reused` 为真。可将 ID 直接交给解压或账单导入工具。

```sh
inkcre-cli upload "微信账单.xlsx" "支付宝账单.csv"
```

CLI 使用选定的本机 REST 连接，逐项报告结果。有失败项时以非零状态退出，已成功上传的文件可继续使用。
