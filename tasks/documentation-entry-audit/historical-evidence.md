# 部署历史证据

以下是文档审查时从旧部署指南归档的一次性事实。来源为本次审查基线 `9f75cbb` 的对应文档，记录中的旧现场未在本任务复查。

- 2026-07-24 退役 `inkcre-core-staging` 和 `inkcre-pgrst`。前者的 Logtail addon 与 Better Stack drain 一并移除。两者无自定义域名。旧 staging environment 和 Heroku all-events webhook 也已撤下。来源为旧 `heroku.md` 的 Retired Runtime。
- 2026-08-13 Neon project-root 切换将 `production` 恢复到新项目的根和默认分支。直接加密的 custom archive 恢复前后，无值 manifest 和归一化 schema dump 一致。生产与当时打开的 PR 验证切换后，旧项目（含 `master` 根与 staging 线）进入软删除，旧 API keys 被撤销。来源为旧 `neon.md` 的 Production Branch、Current Topology And Retired Project。
- Neon 隔离恢复资格使用固定 parent LSN 创建分支，并恢复带子分支的父分支。恢复目标返回备份数据点，保留分支继续保有较晚数据点，角色、成员关系、表 ACL 和 SELECT 行为一致。另一项 3d→e6 迁移资格保留 23 个既有应用表 hash、旧 selection snapshot 与角色/成员 manifest。两项均未证明控制面密码回退。来源为旧 `neon.md` 的 Manual Recovery Evidence。

## CalDAV 真机与共享图验收

以下记录承接原 [CalDAV 设计的验证依据](https://github.com/InKCre/impl-py/blob/9f75cbb7ffc3bb92dedcfc8d27a2bebff9848ec0/docs/30-unit-tdd/caldav-extension.md#验证依据)。日期与版本限定了证据适用范围。

2026-10-20 在华为 JKM-AL00a（Android 9）上使用 DAVx⁵ 4.5.14-ose、Tasks.org 15.3
及系统日历／通讯录完成了真实同步验证：重复事件与提醒、离线修改单次例外、任务完成与
恢复、手机新建父子任务、服务端删除、联系人双向修改及照片往返。DAVx⁵ 在旧 token
失效后能够重新同步。服务重启后原生内容和集合 ETag 保持一致。该记录不代表其他客户端
版本或大型集合已经验收；协议集成检查也不能替代 Android 字段映射证据。

同日 PR #146 的 HTTPS preview 通过独立 Registry wheel 选择、进程重启和正常启用流程，
再次验证了上述双向同步、父子引用、照片往返和旧 ETag 的 412 响应。停用返回 404，
重新启用后内容不变；撤销密码返回 401，恢复密码后恢复访问。PostgREST 能读取同一批
原生资源 Block。手机当前网络的域名解析异常，验收使用 DAVx⁵ 应用内 HTTP 代理和
仅允许该 preview 主机的 CONNECT 隧道；TLS 仍由手机与 Heroku 终止。

华为 JKM-AL00a 的系统日历在两种新建流程中都将全天事件的 `eventTimezone` 写成
`java.util.SimpleTimeZone[...]`。DAVx⁵ 因无效 ZoneId 在上传前失败，服务端无法修复
尚未发出的请求。Etar 1.0.57 使用同一 Android 日历存储写入 `UTC`，全天事件已成功
上传为 DATE 类型，并保留正确的排他结束日期。此设备的全天事件创建以 Etar 为验收
基线；系统日历的重复事件显示、单次例外编辑仍有独立通过证据。

2026-10-21 的共享图升级验收使用 Python `342ae9a`（0.2.0）和 Web `fc07fe7`。14 项 DAV 脚本检查覆盖电话重排、共享内容写入、blob 行锁、迁移回滚和删除保留；两分发共用 fixture 检查原生参数、时区、例外与二进制附件。旧 preview 的 9 个根 ID 和 5 份资源内容迁移后不变，共享扩展配置摘要不变。

通过 PostgREST 修改电话 Block #18 和图片 #17 的 blob 后，DAV 正文／ETag 改变，旧 ETag PUT 返回 412；华为联系人显示新号码和头像。手机改名上传时保留电话 #18，将重新编码的照片关联到新图片 #25，原图片 #17 的独立引用和字节摘要不变。Tasks.org 删除测试任务 #22 并同步后 DAV 返回 404，成员关系消失，但根、描述 #23 和外部引用 #24 保留；Web 可继续读取原任务和描述。Web 还实际验证了父任务跳转、独立图片与电话视图、390px 内容阅读及正常向导，截图在两分发教程目录。

## 其他历史观察

- 开发手册曾记录附着者 teardown 拒绝已有回归覆盖，而 reset 拒绝当时尚无单独负例。这是当时的测试盘点。附着者无权 reset 或 teardown 的运行约束保留在联调指南。
- 可观测性调试曾观察到与 Cloud 的首次 TLS 往返超过一秒。实验用一秒超时观察失败；生产默认与每信号覆盖以 SDK 配置为准。
- Mail 的教程截图来自 2026-10-20 至 21 日的桌面验收，输入是 Python Weekly 邮件。截图是用户操作示例；运行时能力仍由所用 Python 分发与 Web Peer 版本决定。
