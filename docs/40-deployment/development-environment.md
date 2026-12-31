# 隔离开发与验收

按[贡献入口](../../CONTRIBUTING.md#development-setup)安装依赖。回归会清空数据，联调会保留数据，两者使用不同的数据库。直接运行迁移或维护命令前先[确认环境文件和连接选择](../../migrations/README.md#选择数据库连接)。

<a id="shared-runtime-boundary-diagnostics"></a>
## 独占 PostgreSQL 回归

在 Python 工作树根目录执行。可在 `--isolated` 后加路径、`-k`、`-m` 或 `-x`。离线、数据库、邮件和各项真实模型验收都有固定范围。路径和 `-m` 只在当前范围内筛选。只想找用例时，用 `pdm run test:database --collect-only`。下列测试命令加 `--help` 或 `--collect-only` 都不会启动数据库。

```bash
pdm run test:database --isolated
pdm run test:database --isolated tests/test_readiness.py
```

命令用 Docker Compose 启动独立的 PostgreSQL 和 pgvector，完成迁移及角色初始化，再运行标记为 `database` 的测试。每次使用新端口和凭据，数据目录挂在 Linux 容器的临时内存盘上（上限 1 GiB）。停止容器后数据即丢弃。正常退出、测试失败或 Ctrl+C 时回收本次实例及卷。若进程被强制终止，按首行的 `inkcre-test-…` 项目名在对应 Docker 主机核对残留。

数据量较大或 Docker 主机不支持 tmpfs 时，准备独占的临时测试库。将 `INKCRE_TEST_DATABASE_URL` 设为运行角色连接，将 `MIGRATION_DATABASE_URL` 设为同一库的迁移角色连接（须能建库），执行 `pdm run test:database`。此模式自行初始化、回收。两种模式都会显示连接目标。运行前会核对两个角色实际连接同一库。使用当前表结构的用例还会先比对迁移版本。版本不符时会列出实际版本和源码所需版本，命令不会替你迁移手选的数据库。需要复现旧版本升级的用例在同一集群另建临时库。**别把联调库或日常库交给测试。**

### 自备测试库升级

优先用 `pdm run test:database --isolated`。需要复用自己创建的临时实例时，确认 **整个 PostgreSQL 实例都由这套测试独占**。初始化会改实例级角色和口令，并更新数据库权限、内置目录及开发数据。共享实例请另外建隔离环境。

1. 核对 `MIGRATION_DATABASE_URL` 明确指向测试库，`INKCRE_TEST_DATABASE_URL` 指向同一库的运行角色。不要依赖 `DATABASE_URL` 回退。使用该实例的 `CORE_DATABASE_PASSWORD` 和 `POSTGREST_DATABASE_PASSWORD`。
2. 在同一环境运行 `pdm run db:init --profile development`，完成迁移并给新增表授权。单独执行 Alembic 升级会漏掉授权。
3. 再运行 `pdm run test:database`。如果源码版本比库旧，换用匹配的工作树或新建独占实例，不要为测试降级已有库。

### 单跑通过，整套失败

用 `--with-offline` 明确加入离线用例，再用固定种子混排，检查上一个用例是否留下日志配置、全局注册或已提交的数据。默认顺序不变。

```bash
pdm run test:database --isolated --with-offline --random-order-bucket=global --random-order-seed=9 -xv
```

复现时保留同一提交、筛选条件和种子。把 `--isolated` 换成 `--collect-only` 并去掉 `-xv`，可直接查看执行顺序。缩小范围时，把可疑前置用例和失败用例的完整 ID 按先后传给同一命令，去掉两个 `--random-order-*` 参数。

## 启动与识别 Core

在声明 schema 6 的工作树使用 SVC。等 `up` 返回后，用状态报告核对实例、源码指纹、实际构建的提交、Core 和 PostgREST 地址。若未就绪，查看 `svc dev logs database`。

```bash
svc dev up database --workspace .
pdm run dev:database status
```

初次启动会构建镜像，需能访问基础镜像和依赖源。改动 `inkcre_core/` 源码后，如果依赖层仍在缓存，Core 的 wheel 在断网构建步骤中打包、安装。首次构建、基础镜像或依赖层失效时仍需要联网。扩展独立分发，单改 `extensions/` 不会重建 Core。本机 Compose 调用所选的 Docker 引擎构建镜像，只发送参与指纹计算的构建文件。SSH 模式不会把终端中的遥测设置或应用凭据代入远端 Compose 服务。

`pdm run dev:database ensure` 仅在地址变化时更新开发 Peer 的 `http_public_base_url`，保留 `extension_registry_url` 等其他设置。更新期间有其他写入时会重新读取配置。

确认能否使用当前源码时，查看 `status` 是否为 `ok`。`ready` 只表示端点可达，更新时旧服务可能仍在响应。

| 状态报告 | 下一步 |
| --- | --- |
| `source_matches=false` | 在这个 Python 工作树执行 `pdm run dev:database ensure`，更新源码并保留卷。 |
| `converged=false` | 更新仍在进行时查看启动日志。若上次已中断，重新执行 `pdm run dev:database ensure`。 |
| `provider_matches=false` 且已有实例 | 对照下文的配置来源，先恢复原有 Docker 主机与转发设置。 |
| 命令报告 Docker 引擎已更换 | 对照 `runtime.docker.daemon_id` 与原 Docker 上下文或 SSH 目标。先恢复原主机。即使别名相同，换过引擎也会拒绝更新、清空和删除。 |
| 配置匹配，SSH 断开或容器换了端口 | 执行 `pdm run dev:database ensure`。命令按实际端口重建隧道，保留开发库和本地地址。若提示控制路径被占用，先核对工作树和进程，切勿直接删除该文件。 |

`svc dev up` 会复用已完成的启动任务。直接重跑它可能一直等到超时。同一实例一次只接受一次启动、重置或停止操作。发生冲突时，先查状态再决定是否重试。其他实例和只读探测不受影响。

**重置会清空开发数据和自定义 Peer 配置。** 确认要清空时运行 `pdm run dev:database reset <实例名> --yes`。省略实例名会选中当前工作树的 SVC 实例。命令暂停 Core 和 PostgREST，使用原镜像和卷恢复开发基线，并等到 Core 重新注册。中途失败时，用 `pdm run dev:database ensure <实例名>` 恢复服务。该命令无法找回已清空的数据。

**`svc dev down database --workspace .` 会删除该工作树的开发数据库卷。** 需要保留数据时，只停止消费者。

## 选择 Docker 主机

回归和联调都默认使用本机 Docker Compose。通过 SSH 运行时，在 `.svc.env.local` 写入以下两项，替换 SSH 别名。本机需要 Docker CLI、Compose 插件和 OpenSSH。远端 PATH 上的 `docker` 负责访问引擎。数据库服务只向所选主机的回环地址发布，跨主机访问仍由 SSH 隧道处理。

```dotenv
INKCRE_DATABASE_PROVIDER=ssh
INKCRE_DATABASE_SSH_TARGET=my-dev-host
```

原先指定了其他 `INKCRE_DATABASE_SSH_DOCKER_BIN` 时，先用 `docker --host ssh://my-dev-host info --format '{{.ID}}'` 核对原实例的 `docker.daemon_id`，再移除旧选项。已记录其他可执行文件的旧实例继续通过原版工具访问。需要迁移时先备份，再在新工作树上验证新配置。不要通过清卷或手改描述文件切换引擎。

直接运行 PDM 命令时，优先读取进程环境，再依次查当前工作树、主工作树的 `.svc.env.local` 和当前工作树的旧版 `svc.local.json`。SVC 启动服务时会先把配置文件里的值写入进程环境，当前工作树优先。用 `pdm run dev:database status` 核对配置来源和运行实例。

实例生成的 Compose 配置优先于终端里的同名变量，包括镜像、端口和凭据。主机选择则按变量逐项覆盖。引号后的注释可以保留，例如 `INKCRE_DATABASE_SSH_TARGET="dev-box" # 本机 SSH 别名`。留空会阻止继承该值，缺少必需的别名时命令会报错。希望沿用主工作树设置时，删除当前工作树里对应的那一行。更新工作树后若缺少 `dotenv`，按[准备步骤](../../CONTRIBUTING.md#development-setup)同步依赖。

若直接探测成功而 `svc dev status database` 显示 `ready=false`，先比对 `selection.configuration_sources` 与 `runtime.provider`。SVC 后续探测可能读不到启动终端临时导出的变量。将服务依赖的设置写入同一工作树的 `.svc.env.local`，再查看状态。外部服务的 `state=unknown` 表示进程由 Docker 管理，是否可用看 `ready`。

## 跨仓消费者

在 Web 工作树运行 `pnpm dev --core-source <Python 工作树>`。核对启动报告中的两个实例和实际 Core 提交，从一个消费者写入，再由另一个消费者读回。真实第三方与凭据使用已授权的 [Preview](heroku.md#pull-request-previews) 或指定自部署。

浏览器验收在 Web 工作树运行 `pnpm test:e2e:core <Python 工作树> both`。需要追溯到某次提交时，使用干净的工作树。也可以在 Python 工作树单独运行以下命令，记下最后一行输出的回执路径（需要 Git、Docker 和 jq）。

```bash
receipt="$(mktemp)" && pdm run core:candidate > "$receipt" && echo "$receipt"
```

构建会包含已跟踪文件的本地修改，新增的构建输入先用 `git add` 暂存。构建不会切换分支或改写暂存区。查看源码声明的运行协议用 `pdm run db:contract`。`db schema` 需要服务镜像内随附的 SQL 和清单。在刚才的终端运行下列命令，核对输出的 `source_revision` 和 `schema.sha256` 与回执一致。

```bash
docker run --rm --pull never "$(jq -er .image "$receipt")" python scripts/container.py db schema --json
```

只改前端时，复用上次命令输出的回执路径，执行 `pnpm test:e2e:core --core-receipt <回执路径> both`。回执指向构建时的镜像。两端须使用同一个 Docker 主机。改过 Core 或清理过镜像后，重新构建。

## 编写数据库测试

需要跨事务核对写入的用例可同时标记 `pytest.mark.database` 和 `pytest.mark.usefixtures("empty_graph")`。[empty_graph](../../tests/conftest.py) 在每个用例前后清空块、存储内容和任务，连带清空关系、来源、定时任务及相关索引。此类用例独占数据库，同一库内串行运行。用 `seed_record` 插入的前置记录和 `create_storage`、`create_model` 创建的目标只回收本次新增的行。清空图后，按插入顺序的逆序逐条删除，避免留下外键引用。验证删除、回滚或共享引用时，在测试正文中执行操作并读回结果，避免依赖清理顺序。

## 邮件与存储验收

- 验证邮件图、刊物分组和自动展开用 `pdm run test:database --isolated tests/extensions/mail`。这些场景使用本地数据，不需要邮箱、Dovecot 或模型凭据。
- 运行 `pdm run test:mail` 需要支持 IMAP 的 Dovecot 2.4（已用 2.4.5 验证）。将 `dovecot` 加入 `PATH`，或让 `INKCRE_DOVECOT_ACCEPTANCE_ROOT` 指向含 `install/sbin/dovecot` 的目录。命令启动临时实例和独占的 `inkcre_mail_acceptance` 库，只向回环地址发送测试邮件。可用 `INKCRE_ACCEPTANCE_WORK_ROOT` 指定已有的临时目录。手工选库时，邮件验收会核对实际库名含有 `mail_acceptance`，再允许清空图。
- 单独运行邮件用例时可直接传入文件路径或完整的 pytest 用例 ID。只看 [IMAP → Job → 图 → 读取](../../tests/extensions/mail/acceptance/test_mail_vertical.py) 这一条路径时，用 `pdm run test:mail -k mail_collection_backfill_and_materialization`。加 `--collect-only` 可在启动数据库和邮箱前确认选择。排错时按 [Job 诊断范围](../30-unit-tdd/mail-extension.md#增量采集与排错) 区分同步、删除和已读回写。
- `pdm run test:s3` 启动本机的内存对象存储。首次运行需要 Go 1.24 以上。已有 gofakes3 时可将 `INKCRE_TEST_GOFAKES3` 设为可执行文件路径。
- 验证 IPFS 时将 `INKCRE_TEST_KUBO` 设为 Kubo 的 `ipfs` 可执行文件路径，运行 `pdm run test tests/info_base/integration/test_ipfs_storage.py`。测试使用独立的临时仓库和离线守护进程。

## 会计全年验收

在 Python 工作树根目录运行 `pdm run test:accounting`。命令每次启动新的隔离库，在本机临时端口加载当前会计扩展源码。无需手工安装扩展或指定 Peer 凭据。加 `-s` 可看分步结果与请求日志。

这项验收也随 `pdm run test:database --isolated` 和数据库 CI 运行，无需外部样本或模型。它按[全年手算账例](../../scripts/accounting/annual-example.md)核对凭证、对账、核销、结账、四张报表的逐行溯源与导出，并发记账时检查连续编号和幂等冲销。

## 隔离性能基准

在 Python 工作树根目录运行，使用与[数据库回归](#独占-postgresql-回归)相同的 Docker 配置。每次创建独占库，结束后回收。启动和迁移日志写入标准错误，标准输出只有一份 JSON。加 `--help` 查看参数，不启动容器。

```bash
pdm run bench:graph --nodes 100 --iterations 30 --concurrency 4
pdm run bench:aggregate --postings 2000 --repetitions 5
```

- **图读写**测每次提交一条链和批量回读所有块的耗时。预热一次后记录中位数、P95 和错误率，不含 HTTP。可用 `--output graph.json` 另存结果。
- **图聚合**用精确分数独立计算预期余额，核对全科目和单科目聚合。默认在 `.runtime/benchmarks/aggregate/` 更新两份执行计划，保留对照时每次指定不同的 `--plan-dir`。也可用 [synthetic_ledger.py](../../scripts/accounting/synthetic_ledger.py) 生成 JSONL，作为位置参数代替 `--postings`。

图聚合基准固定使用一个连接，禁用并行查询。比较改动前后时固定数据库主机、输入和参数，记录是否经过 SSH 隧道。隔离库有 1 GiB 临时盘上限。大样本可直接运行对应脚本并手动指定已迁移的本机专用库，执行后自行回收。图读写用 `DATABASE_URL` 和 `inkcre_bench_*` 库，图聚合用 `STAGE1_BENCH_DATABASE_URL` 和空的 `inkcre_stage1_*` 库。直连的主机、端口和库名写在 URL 主体中。

## 账单批量测量

账务数据库用例使用上文的 [empty_graph](#编写数据库测试)。单独重跑也会在用例前后清空图、任务和关联数据，避免沿用上一次的账簿和凭证。调试单个用例时把完整 pytest 节点 ID 传给 `pdm run test:database --isolated`，不要指定保有联调数据的数据库。

运行 `pdm run test:bill-scale`，在独占库导入两份合成账单，预览后分批生成并过账 3,500 笔凭证。要把这项测量纳入整套数据库回归，可用 `INKCRE_MEASURE_BILLS=1 pdm run test:database --isolated`。

在输出中查找 `BILL_MEASURE`。`SQL` 是驱动执行次数，`local` 是实测耗时，`projected` 是在实测基础上按每次执行另加 200 毫秒的估算。验收要求每个操作或批次的估算低于 15 秒，复核和生成回执的 JSON 合计小于 300,000 字节，并核对连续的凭证编号。详见[批量用例](../../tests/extensions/accounting/test_bills.py)。

## 真实服务验收

下列四个命令会向模型服务发送测试资料，可能产生费用。先加 `--collect-only` 查看用例。凭据只从进程环境读取，缺少必填项会跳过并列出变量名。每个命令仅运行所选场景。

| 场景 | 使用临时库 | 需要的环境变量 |
| --- | --- | --- |
| [语义检索与整理前后对照](../../tests/semantic_retrieval/acceptance/test_vertical_quality.py) | `pdm run test:acceptance --isolated` | `INKCRE_ACCEPTANCE_AI_API_KEY`、`INKCRE_ACCEPTANCE_EMBEDDING_MODEL`、`INKCRE_ACCEPTANCE_CHAT_MODEL` |
| [自动整理与人工复核](../../tests/organization/acceptance/test_black_box.py) | `pdm run test:organization-acceptance --isolated` | `INKCRE_ORGANIZATION_ACCEPTANCE_AI_API_KEY`、`INKCRE_ORGANIZATION_ACCEPTANCE_CHAT_MODEL` |
| [多模态词法检索](../../tests/lexical_retrieval/acceptance/README.md) | `pdm run test:multimodal-acceptance --isolated` | `INKCRE_ACCEPTANCE_AI_API_KEY`、`INKCRE_ACCEPTANCE_AI_BASE_URL`、`INKCRE_ACCEPTANCE_MULTIMODAL_MODEL` |
| [视频解读](../../tests/organization/acceptance/README.md) | `pdm run test:video-acceptance --isolated` | `INKCRE_ACCEPTANCE_AI_API_KEY`、`INKCRE_ACCEPTANCE_AI_BASE_URL` |

语义检索可另设 `INKCRE_ACCEPTANCE_AI_BASE_URL` 和 `INKCRE_ACCEPTANCE_EMBEDDING_DIMENSIONS`，默认 256 维。自动整理可另设 `INKCRE_ORGANIZATION_ACCEPTANCE_AI_BASE_URL`。人工复核时在输出中找 `ORGANIZATION_ACCEPTANCE_EVIDENCE`。

自行选库时去掉 `--isolated`，将 `INKCRE_TEST_DATABASE_URL` 指向已初始化、可丢弃的空独占库。这四个命令只需要运行角色。模型可能处理整张图，运行前会检查块、二进制内容、来源、任务和定时任务。有任一条记录时会停止，请换用临时库。测试期间不要连接其他写入者。

若 pytest 提示应用已载入另一数据库，请关闭提前导入 `app.settings` 的插件或交互式会话，再从新进程运行。

只想验证检索流程，可运行 `pdm run test:database --isolated tests/semantic_retrieval/acceptance`。这会执行语料入库和确定性模型两项测试，无需真实模型凭据。
