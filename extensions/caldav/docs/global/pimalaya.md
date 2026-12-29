# 用 Pimalaya 访问日历、任务和联系人

[Calendula](https://github.com/pimalaya/calendula/releases/tag/v1.0.0) 和 [Cardamum](https://github.com/pimalaya/cardamum/releases/tag/v1.0.0) 可以直接读写 InKCre。需要离线编辑日程和联系人时，再加上 [Neverest](https://github.com/pimalaya/neverest/releases/tag/v1.0.0)。以下示例使用三个工具的 1.0.0 版和 InKCre CalDAV 扩展 0.7.0。

## 先确认连到了哪个信息库

在目标部署启用 CalDAV 扩展，取得 DAV 连接地址和扩展密码。两个客户端都使用同一个以 `/caldav/` 结尾的地址，保留部署的路径前缀。用户名为 `inkcre`。请勿填入 Peer JWT。

在一个新目录下保存以下配置，替换示例地址。在 Bash 或 Zsh 中执行下面的命令，输入 DAV 密码后回车。输入时屏幕不显示字符。这个终端启动的子进程会继承密码，也可以跳过这一步，将配置中的 `printenv` 命令换成从密码管理器读取密码的命令。

```sh
read -rs INKCRE_DAV_PASSWORD && export INKCRE_DAV_PASSWORD
```

将日历配置保存为 `calendula.toml`。

```toml
[accounts.inkcre]
default = true
calendar.default = "calendar"
caldav.server = "https://inkcre.example.org/caldav/"
caldav.auth.basic.username = "inkcre"
caldav.auth.basic.password.command = "printenv INKCRE_DAV_PASSWORD"
```

将通讯录配置保存为 `cardamum.toml`。

```toml
[accounts.inkcre]
default = true
addressbook.default = "contacts"
carddav.server = "https://inkcre.example.org/caldav/"
carddav.auth.basic.username = "inkcre"
carddav.auth.basic.password.command = "printenv INKCRE_DAV_PASSWORD"
```

先列出集合。默认应看到日历 `calendar`、任务列表 `tasks` 和通讯录 `contacts`。若目标集合不同，请按返回的 ID 调整后续配置和命令。

```sh
calendula -c calendula.toml --json calendar list
cardamum -c cardamum.toml --json addressbook list
```

日程和任务需要分开查询。`event list` 只列出日程，即使选中任务列表，结果也可能为空。用 `VTODO` 查询任务可取回原始 iCalendar 内容。

```sh
calendula -c calendula.toml --json event list
calendula -c calendula.toml --json caldav report query tasks --component VTODO
cardamum -c cardamum.toml --json card list
```

只需在线访问时，直接使用这两个配置即可。用脚本根据之前读到的内容修改记录时，在 `event update` 或 `card update` 上加 `--if-match '<读到的 etag>'`。若返回 412，重新读取记录并核对双方修改。结束后执行 `unset INKCRE_DAV_PASSWORD`。

## 离线编辑日程和联系人

Neverest 在本机保留资料副本，双向同步会将本机编辑写回 InKCre。请选择仅自己可访问的新目录作为本地库，将下文三处 `/absolute/path/to/pimdir` 换成同一绝对路径。同步后的资料可能在远端删除后仍留在本机。

将同步配置保存为 `neverest.toml`，替换两处服务地址。

```toml
[accounts.inkcre]
store.root = "/absolute/path/to/pimdir"
caldav.server = "https://inkcre.example.org/caldav/"
caldav.auth.basic.username = "inkcre"
caldav.auth.basic.password.command = "printenv INKCRE_DAV_PASSWORD"
carddav.server = "https://inkcre.example.org/caldav/"
carddav.auth.basic.username = "inkcre"
carddav.auth.basic.password.command = "printenv INKCRE_DAV_PASSWORD"
```

初始化后预览同步计划。这里每次都用 `-m` 限定两个集合。

```sh
neverest -c neverest.toml init
neverest -c neverest.toml sync -m calendar -m contacts --dry-run
```

确认首次只会从预期集合拉取资料，再执行同步。

```sh
neverest -c neverest.toml sync -m calendar -m contacts
```

接下来让两个客户端读取本地库。本地集合 ID 带账号和来源前缀，记录 ID 也可能与直连时不同。

将本地日历配置保存为 `local-calendula.toml`。

```toml
[accounts.inkcre]
default = true
calendar.default = "inkcre/caldav/calendar"
pimdir.root = "/absolute/path/to/pimdir"
pimdir.account = "inkcre"
```

将本地通讯录配置保存为 `local-cardamum.toml`。

```toml
[accounts.inkcre]
default = true
addressbook.default = "inkcre/carddav/contacts"
pimdir.root = "/absolute/path/to/pimdir"
pimdir.account = "inkcre"
```

断网后也能列出日程和联系人。

```sh
calendula -c local-calendula.toml --json event list
cardamum -c local-cardamum.toml --json card list
```

若要试写，请选一位专用测试联系人，将 `<本地ID>` 换成上一步返回的该记录的 `id`。下面的命令会替换备注，然后列出等待上传的编辑。

```sh
cardamum -c local-cardamum.toml --json card update '<本地ID>' --note '离线测试'
cardamum -c local-cardamum.toml pimdir queue list
```

## 确认写回和处理冲突

`queued: true` 表示编辑已在本机排队。联网后重新执行上面的两条 `sync` 命令，先预览再同步。用直连配置 `cardamum -c cardamum.toml --json card list` 核对备注已写入 InKCre。其他设备还要等各自的客户端拉取。

两端分别修改同一联系人的姓名和备注时，Neverest 可以合并这两项编辑。若两端把同一日程的地点改成不同值，同步可能以退出码 3 结束。即使队列已空，也要单独检查冲突。

```sh
neverest -c neverest.toml conflict list
neverest -c neverest.toml conflict show '<冲突ID>'
```

用第一行返回的 ID 查看共同的原始版本、本机版本和 InKCre 版本。先保留双方仍需使用的内容，再按 `neverest -c neverest.toml conflict resolve --help` 选择处理方式。解决后再次同步，确认冲突列表为空，并分别读回本机和 InKCre 的记录。

操作结束后执行 `unset INKCRE_DAV_PASSWORD`。下次直连或同步前重新输入密码。
