# 会计扩展

`inkcre/accounting` 是 Python Peer 的第一方会计扩展，默认停用。它在同一个 InKCre 信息库中保存账簿、凭证、独立分录和原始资料关系。兼容的 `core-py` 版本见 [pyproject.toml](pyproject.toml) 的 `host-sdk-version`。扩展使用 `openpyxl` 和 `xlrd` 读取账单。

## 安装和启用

**开发验收**可以直接运行源码。在仓库根目录用 `pdm run test:accounting` 核对[全年账例与 GnuCash 迁入](../../docs/40-deployment/development-environment.md#会计全年验收)，或用 `pdm run test:bill-scale` 测量[批量入账](../../docs/40-deployment/development-environment.md#账单批量测量)。检查扩展打包用 `pdm run check:extension-wheels`。

**首次在 Python Peer 上启用**时，先从该 Peer 的 Registry 确认要安装的准确发行版本，使用该 Peer 的 JWT 发出请求。

1. 向 `POST /extensions/inkcre/accounting/selection` 提交 `distribution` 为 `python`、`version` 为所选版本的 JSON 对象。宿主核对已有安装包。缺少对应版本时，支持暂停和重启的宿主会下载并应用 wheel，否则需要先在该 Peer 的 Python 环境中安装匹配的 wheel。
2. 用 `GET /extensions/inkcre/accounting/status` 查看 `extensions` 中的会计扩展条目。若宿主正在重启，等它恢复后确认 `version` 正确、`restart_required` 为 `false` 且没有错误。
3. 用 `POST /extensions/inkcre/accounting/enable` 启用。确认该条目的 `running` 为 `true`，再用 `GET /accounting/templates` 核对模板。

升级已有安装可用 [CLI 的扩展升级命令](../../cli/README.md)。来源选择、重启和旧数据读取见[扩展分发说明](../../docs/40-deployment/first-party-extension-distribution.md)。

## 通过 MCP 使用

个人和公司共用信息库时，按[指定账簿授权](../../docs/40-deployment/mcp-sink.md#只授权指定账簿)创建 `core.mcp-extension.v1` Sink。在 `blocks` 中填写账簿块 ID。用 `accounting_books()` 确认范围，`accounting_accounts` 查看科目，`accounting_vouchers` 和 `accounting_voucher` 查看凭证、分录与凭据引用。受限入口无法打开任意块、创建账簿或导入文件。制单、记账和冲销时，凭据与维度须归属同一账簿，`party` 必须指向本账簿的往来单位。已有的外部引用仍会显示 ID。草稿或其分录被其他块引用时，受限入口会拒绝编辑和删除，避免丢失凭据或维度关系。涉及这些引用的操作可由受信的 Peer 处理。

对于可访问整个信息库的客户端，在 `core.mcp.v1` Sink 的 `extensions` 中授权 `inkcre/accounting`，再用 `query_extensions` 运行 `help("accounting")`。可以查询账簿、科目、往来单位、凭证、余额、明细账、报表、期间和待核销分录，也可以取得 XLSX 或 CSV 下载链接。新建往来单位、草稿、记账、冲销及核销操作需要 Sink 写权限。函数返回的 ID 都是块 ID。按摘要或来源编号查找凭证、查看分录和原始资料，可以直接用 `query`、`read_blocks` 和 `expand_entities`。新凭证要等索引更新后才能搜到。先查科目再建草稿，向用户展示借贷分录后再记账。发现已记账凭证有误时使用冲销。

授权方法见 [MCP 部署说明](../../docs/40-deployment/mcp-sink.md)，下载链接需要先配置[公网地址](../../docs/40-deployment/downloads.md)。反结账、维护科目和报表定义，以及 GnuCash 导入通过 REST 操作。

### 月结和报表定稿

通过 `query_extensions` 核对期间、凭证和报表。生成结转草稿、记账、月结和定稿都需要 Sink 写权限，通过 `run_extension_action` 执行。每次写入的 `summary` 应说明账簿、期间和具体操作。

1. 用 `accounting_period_status` 确认该月可以记账，用 `accounting_vouchers` 和 `accounting_balances` 检查截至月末的草稿和余额。调用 `accounting_profit_transfer({"book": book, "period": "2026-02", "body": {"account_id": equity, "actor": "制单人"}})`，其中 `equity` 是该账簿可记账的权益科目 ID。系统按截至月末的累计损益余额生成结转草稿，无余额时返回 `None`。同月已有结转草稿时，错误会给出 `transaction_id`，用 `accounting_voucher` 取回。
2. 展示借贷分录并复核后，调用 `accounting_post` 记账。原始账务变动导致草稿过期时，核对后用 `accounting_delete_draft` 删除旧草稿，再重新生成。确认月结时调用 `accounting_close_period({"book": book, "period": "2026-02", "body": {"reason": "二月复核完成", "actor": "复核人"}})`。这会锁定该月及以前的记账日期。可用 `accounting_period_status` 回查 `closed`、`accepts_postings` 和操作记录 `history`。
3. 从 `accounting_report_definitions` 选择本账簿的报表定义。用 `accounting_report` 预览并核对检查项，确认后调用 `accounting_issue_report({"book": book, "definition": definition, "period": period})`。检查通过后返回定稿 ID、时间、期间和定义版本。定稿和月结是独立操作。
4. 结果不确定时，用 `accounting_issued_reports({"book": book, "period": period})` 查阅从新到旧的定稿回执。只有明确需要另行定稿时，才在定稿请求中将 `previous` 设为同期间、同定义的最新定稿 ID。旧版仍然可读。
5. 用 `accounting_issued_report({"book": book, "report": report_id})` 读取快照。按需传 `trace=True` 追踪主列及比较列的凭证和分录。用 `accounting_export_issued_report({"book": book, "report": report_id, "format": "xlsx"})` 导出已保存的数字，格式也可为 `csv`，下载链接有效期为 15 分钟。`accounting_report` 和 `accounting_export` 始终按当前账务重新计算。

## 个人账单导入

同一组账单操作通过 MCP 函数和 REST 暴露，两条入口共用同一实现。HTTP 客户端使用 [REST API](#rest-api) 中的账单路由完成同一流程；路由把 `book` 放在路径中，请求体不再重复 `book`，其余参数和响应与下列 `accounting_bill_*` 函数一致。

1. 用 `query_extensions` 执行 `help("accounting")`。准备好 Core 文件块 ID。邮件附件可用 `query` 找到邮件，再用 `read_blocks` 打开附件。若是加密 ZIP，按 [Core 解压说明](../../docs/40-deployment/mcp-sink.md#解压-core-文件块)先取得独立文件块。
2. 通过 `accounting_books()` 选人民币账簿。需要新账簿时，可操作 `accounting_create_personal_book({"name": "个人账簿"})`。也可用 `inkcre-cli upload` 上传本机账单。使用上传返回的文件块 ID 或已取回的附件块 ID，对每份原件执行 `accounting_bill_import({"book": book, "file": file_id})`。接受微信 XLSX、支付宝 CSV、美团 CSV 和建行全部交易明细 XLS，格式按内容识别。校验失败会给出行号或声明值和计算值，整份文件没有写入。
3. 先导完同一期间的来源。用 `accounting_accounts({"book": book})` 取得科目 ID，将返回的 `unmapped` 字符串作为键传给 `accounting_bill_map({"book": book, "methods": {...}})`。每张银行卡和每个钱包分别映射到对应资产或负债科目。映射在同一账簿内复用，传 `None` 可移除。
4. 用 `accounting_bill_preview` 查看汇总。它列出各状态、待处理原因、交易对象的笔数和金额，以及推断配对笔数。可按日期、账单行或状态过滤，用 `group_by` 按对方、商品、交易类型或来源汇总。分类规则按顺序取首条匹配，`overrides` 覆盖单笔分类。
5. 用 `detail=True` 和 `status="pending"`、`"inferred"` 或 `"suspected"` 复核例外。确认汇总后，用同一组参数及 `token` 调用 `accounting_bill_generate`。汇总 token 覆盖整个筛选范围，每批最多处理 300 组。用响应的 `next_token` 继续，直到它为空。默认生成草稿。用户已明确批准记账时，可用 `post=True` 同步记账。也可以复核草稿后按日期或凭证 ID 调用 `accounting_bill_post`，每批最多 500 张。记账校验失败时整批回滚。
6. 用 `read_blocks` 打开凭证及其 `evidence` 账单行。账单行的 `bill_file` 指向文件块。对解压文件用 `expand_entities` 沿 `core.zip.member` 回到 ZIP，再沿入边查看邮件附件。

```python
args = {
  "book": 1,
  "start": "2031-06-01",
  "end": "2031-06-30",
  "status": "all",
  "rules": [{"title_contains": "地铁", "account": 13}],
  "overrides": {42: 14},
  "fee_account": 15,
}
accounting_bill_preview(args)
```

通过 `default_expense` 和 `default_income` 显式填写默认分类。普通消费按同日、同卡、同额配对。附言缺少渠道时，数量守恒的配对会标为推断。平台账单未覆盖且没有疑似重复的银行行可以先记账。后到的银行、平台或美团行参与同一组核对，对上的证据与说明补到已有凭证。银行合并扣款可以由多张凭证共同引用，冲销其中一张后可以单独补回它对应的订单。

美团订单找不到对应扣款时，先核对付款渠道、方向和金额。通过微信或支付宝支付的订单，付款记录还要出现“美团”字样。以交易成功时间为准，微信前后各 10 秒、支付宝前后各 120 秒，含边界。银行卡直付按交易日核对。一笔微信或支付宝付款和它的银行卡扣款只能共同认领一张订单。已忽略的流水、已手动配给其他订单的扣款不会再自动认领订单。若订单与付款或对应扣款中的任一行已确认是不同交易，就不会通过另一行重新配到一起。超出范围时仍可能提示同日同额的疑似重复，先查看双方凭证，再决定是否分别入账。

- `matches` 把银行行 ID 指向同笔交易的另一行。多账户候选的充值要指定实际银行行。完整对方账号按完整号码核对。
- `independent` 请求单独入账。普通独立交易按同日、同额、同资金账户查疑似重复。缺少资金流水佐证的美团明细，会跨账户检查同日同额的候选。使用美团月付的消费已有负债资金来源，与同日同额的银行还款分别入账。先核对行 ID 和已有凭证，再用 `separate_from={行ID: [已核对的不同交易行ID, ...]}` 逐对确认。同样的复核适用于 `resolutions` 批量独立规则。
- `funding_accounts` 按行指定实际资金科目。未确定对方的转账用 `transfer_accounts` 指定另一个资金科目，或用 `overrides` 指定已核实的对外收支分类。
- `ignore` 保存无需入账的决定。也可用 `resolutions` 按来源、交易类型、日期、对方或商品批量决定。用 `restore` 加行 ID 撤回已有决定，再以 `status="all"` 复核。
- 混合支付核对实际扣款后，用 `matches` 指定银行扣款，并映射支付宝余额。银行行已被记账且与完整资金分录对不上时，预览会显示差额。可修改或删除草稿，也可冲销已记账凭证后重建。用户明确编辑过的草稿可以记账，预览仍会显示差异。
- 零钱通赎回可在 7 天内核对银行到账。跨月时自动凭证以平台交易日期为准，月末在途金额需要手工分期处理。


## 账簿和模板

创建账簿时提供 `name`、`entity` 和 `base_currency`，可选 `fiscal_start_month` 及 `template`。省略 `template` 即从空账簿开始。模板里的科目和定义会复制到本账簿，可独立修改。已有账簿通过 `POST /accounting/books/{book}/templates/{template}` 补装缺失的报表定义，可使用 `PUT /accounting/books/{book}/report-definitions/{id}` 更新既有定义及科目映射。

- `general` 按科目类别取数，适合 GnuCash 导入账簿和个人账簿。为收支或对方科目设置 `cash_flow` 后可以完成现金流量分类。
- `personal-cn` 提供现金、银行卡、零钱、支付宝余额、信用卡、月付和常用收支科目。
- `small-enterprise-cn` 包含 66 个科目及三张主表定义。资产负债表列示期末和年初余额，利润表、现金流量表的月报和季报分别列示本月或本季金额，并列本年累计金额。年报列示本年与上年金额。官方附录也给出部分行业增列及分析填列方法。到期重分类和行业增列项目须按实际账簿配置，附注和其他附表由业务另行编制。报表导出采用扩展的行列布局。科目表见附录第 1–3 页，主表和填列说明见第 68–84 页。[财会〔2011〕17 号通知](https://kjs.mof.gov.cn/zhengcefabu/201111/t20111107_605525.htm) · [准则正文](https://kjs.mof.gov.cn/zhengcefabu/201111/P020111118325852319878.pdf) · [科目和报表附录](https://kjs.mof.gov.cn/zhengcefabu/201111/P020111118325852734144.pdf)

在 `templates/` 增加 JSON 文件即可增加模板。公式仅能对本表前序行做加减。报表定义可按科目类别、编码、前缀、范围匹配，并可拆分往来借方和贷方余额。

## GnuCash 导入

以原始请求体上传 XML v2 或 gzip。新原件以 Core 文件块保存，可从凭证的 `evidence` 直接打开。旧回执继续支持原件下载端点。压缩请求最多 64 MiB，解压后最多 128 MiB。XML 深度上限为 48。

```text
POST /accounting/imports/gnucash?name=示例&base_currency=CURRENCY:CNY
POST /accounting/imports/gnucash/{id}/commit
POST /accounting/imports/gnucash/{id}/retry
GET  /accounting/imports/gnucash/{id}
GET  /accounting/imports/gnucash/{id}/source
```

上传和提交均返回 `202 Accepted`。按 `Location` 和 `Retry-After` 查询同一导入回执，读取 `id`、`phase`、`job_id`、`status` 和 `issues`。预览任务为 `finished` 时可读科目、期间、币种、未导入内容和问题，也可发出提交请求。提交任务为 `finished` 时可读 `book_id` 和导入计数。

`book_id` 可指定已有账簿。对需要换算的凭证，在提交 JSON 中传 `{"rates":{"交易GUID":"7.125"}}`。汇率始终表示一单位交易币种对应的本位币金额。新账簿缺少可判断的本位币时，重新上传并指定 `base_currency`。后台提交在一个事务中完成，跳过已经导入的相同凭证，报告已记账 GUID 内容冲突。

上传重发时复用 `Idempotency-Key`。重复的提交请求复用当前任务。省略 `rates` 时沿用该次提交已提供的汇率，显式传 `{"rates":{}}` 表示提交空表。复用同一键时须保持原写法，否则新回执返回 `409`。旧版提交回执未区分两种写法，仍按原规则重放。

同一个回执可在任务失败、取消、超时或执行进程中断后调用 `/retry`，继续当前阶段。提交重试可在请求体中提供修正后的 `rates`。待执行任务由 Core 在启动后继续发现。校验失败的原因见 `issues`，后台运行异常可用 `job_id` 查询 Core Job 记录。

原始文件默认以资料块保留，导入凭证可以回查原件。上传时传 `retain_source=false` 可在提交后删除该上传文件。发票、计划交易和预算只统计，账务凭证照常导入。作废凭证留痕并排除出账表，模板交易只统计，GnuCash 结账凭证计入资产负债表并排除出利润表。

## REST API

以下均相对于 `/accounting`，使用 `Authorization: Bearer <Peer JWT>`。写接口接受 `Idempotency-Key`。同一路径同一键须复用原请求。校验以 `issues` 返回字段、行和原因。

| 路径 | 用法 |
| --- | --- |
| `/books`、`/books/{book}` | 创建、列出、读取及修改设置 |
| `/books/{book}/accounts`、`/commodities` | 浏览和维护科目与币种。科目默认树形，`tree=false` 返回平铺列表 |
| `/books/{book}/parties` | 列出和新建往来单位。同名时返回已有的往来单位 |
| `/books/{book}/bills/import` | `POST` 导入一个 Core 文件块或指向文件的附件块，返回新增、重复、状态变化和未映射支付方式 |
| `/books/{book}/bills/payment-methods` | `PATCH` 保存支付方式到资金科目的映射，`methods` 的值为 `null` 时移除该映射 |
| `/books/{book}/bills/preview` | `POST` 预览个人账单。默认返回汇总和复核 token；`detail=true` 返回明细分页。支持日期、行、状态、`rules`、`overrides`、`matches`、`separate_from`、`independent`、`ignore`、`restore`、`resolutions`、`transfer_accounts` 和 `funding_accounts` 等复核参数 |
| `/books/{book}/bills/generate` | `POST` 凭预览 token 生成草稿，或经明确批准后以 `post=true` 同步记账。每批最多 300 组，用 `next_token` 继续。请求建议带 `Idempotency-Key`，断线后用同一键重试可取回原结果 |
| `/books/{book}/bills/post` | `POST` 按日期范围或凭证 ID 记账已保存的账单草稿，每批最多 500 张 |
| `/books/{book}/transactions` | 草拟、读取和筛选凭证，`PUT`、`DELETE` 修改或删除草稿 |
| `…/transactions/{tx}/validation`、`/post`、`/reverse` | 校验、记账和红字冲销。冲销请求包含日期与理由。冲销凭证不能再次冲销，更正时重新制单 |
| `…/transactions/{tx}/postings/{posting}/reconciliation` | 追加对账状态和对账日期，保留理由与可选原始资料 |
| `…/transactions/{tx}/postings/{posting}/cash-flow` | `POST` 追加或更正已记账分录的现金流分类。请求包含 `cash_flow`、`reason` 和可选 `actor`。传 `cash_flow: null` 清除指定分类 |
| `…/transactions/{tx}/evidence` | 以 `block_id` 关联已有资料，`DELETE /evidence/{block}` 解除关联 |
| `/books/{book}/settlements` | 指定收款分录、往来分录和金额进行核销，`POST /{id}/revoke` 按理由撤销 |
| `/books/{book}/periods/{YYYY-MM}` | 读期间状态。`closed` 表示该月自身已结账，`accepts_postings` 表示该月能否记账，后续月份结账后也为否。`POST /profit-transfer` 生成结转草稿，审核后记账。`POST /close`、`/reopen` 结账或按理由反结账 |
| `…/periods/{YYYY-MM}/rebuild-summary` | 从该月已记账凭证重建月度汇总 |
| `/books/{book}/ledgers/{kind}` | `trial-balance`、`general`、`detail`、`journal`、`open-items`。按需指定 `start`、`end`、`account` 和分页 |
| `/books/{book}/report-definitions` | 读取、新建及改版 |
| `/books/{book}/reports/{definition}` | `?period=2026-12&format=json` 预览，期间也可为会计季度 `2026-Q4` 或会计年度 `2026` |
| `…/reports/{definition}/issue`、`…/issued-reports/{id}` | 检查通过后定稿，按原定义版本和数据取回。导出支持 `json`、`csv`、`xlsx` |

凭证可填写来源编号 `reference`，例如 `wechat:4200001234`。同一账簿内每个编号只能录入一次，重复时返回 `409` 和已有凭证的 ID。建议以来源名称作前缀，避免不同机构的编号相同。凭证作废或被冲销、草稿被删除后，编号可以重新使用。修改草稿时省略 `reference` 会保留原编号，传 `null` 可清除。GnuCash 导入按交易 GUID 判重，不填写来源编号。

草稿请求的 `lines` 至少包含 `account_id`、`side`（`debit` 或 `credit`）、`value`。同币种、同计量单位时其他金额由扩展填充。金额以字符串传递，例如 `"123.45"` 或 `"1/3"`。外币和证券须按校验提供计量数量、本位币转换条件及可选的指定差额行。辅助核算用 `dimensions` 中的角色与块 ID 表示。负金额保留原借贷方向。CSV 带 UTF-8 BOM。XLSX 将 Excel 精度范围内的金额保存为可求和的数值。超出 15 位有效数字、Excel 数值范围或无法用有限小数表达的金额以黄色标记的精确文本保存，位置列在「精度说明」工作表。

现金行可分别填写 `cash_flow`。报表以这些行的本位币带符号金额归类。例如分别记现金借方 100 和现金贷方 1，就可以分别列示收款和手续费。如凭证只记一条净收款 99 的现金行，报表按 99 归类。未指定的现金行继续根据对方分录或科目默认值推导，无法明确分配的余额计入未归类。科目一旦有已记账分录，`PATCH` 修改 `cash` 返回 `409`，包括冲销后余额为零的科目。

报表预览、导出和定稿共用 `period`。月报按自然月（`YYYY-MM`），年报按财年起始年（`YYYY`），季报从财年首月起每三个月一季（`YYYY-Q1` 至 `YYYY-Q4`）。例如 `2026Q4` 与 `2026-Q4` 都返回 `2026-Q4`。默认覆盖 2026 年 10 月至 12 月，若 `fiscal_start_month=4`，则覆盖 2027 年 1 月至 3 月。期间状态、损益结转和结账仍按自然月操作。

用 `trace=true` 展开报表行的凭证、分录、带符号贡献及原始凭证块 ID。定稿保存主列和比较列的金额与溯源。自定义行的 `cash_sign` 只作用于 `cash_flows` 列出的分类。内置行按原始符号列示。没有指定未归类行时，系统补一行，行键与自定义行冲突时从 `__unclassified__2` 起顺延。已结账期间允许补充或更正现金流分类，历史保留原分类、新分类、理由、所填操作人和时间，可重新预览或另行定稿。结账仍锁定截至该月的账务日期，须从最近的已结期间开始反结账。整月余额和常规现金流预览可使用月度派生汇总。追溯、部分月份、缺少汇总及现金标记不匹配的期间按需从凭证计算。用 `rebuild-summary` 重建旧现金流汇总。

## 已知限制

指定账簿的授权只约束对应的受限 MCP 入口。Peer 权限和通用 MCP 的读取范围仍覆盖整个部署。制单、审核和操作人字段由调用方填写，没有可信身份或岗位分离。扩展 API 通过冲销更正已记账金额，通用资料接口可绕过账务语义。当前实现未做防篡改和电子档案接口，未宣称符合财会〔2024〕12 号。结转有外币计量数量的损益科目时，先手工编制并校验结转凭证。
