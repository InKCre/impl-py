# 会计扩展

`inkcre/accounting` 是 InKCre Python 实现中的第一方会计扩展，默认停用。它在同一个 InKCre 信息库中保存账簿、凭证、独立分录和原始资料关系。运行需要兼容的 `core-py`（`>=0.3.24 <0.4.0`）。扩展使用 `openpyxl` 和 `xlrd` 读取账单。

## 安装和启用

Python 服务需要从配置的扩展 Registry 解析与已安装 wheel 版本一致的 Python 分发元数据。选定版本后，扩展保持停用，直至执行启用操作。

1. 在运行 InKCre 服务的 Python 环境中安装带分发元数据的 `inkcre-ext-accounting` wheel。
2. 使用 Peer JWT 请求 `POST /extensions/inkcre/accounting/selection`，请求体为 `{"version":"0.1.0","distribution":"python"}`。使用 Registry 中实际可用的版本。
3. 请求 `POST /extensions/inkcre/accounting/enable`。状态返回 `running: true` 后，请求 `GET /accounting/templates` 验证。

当前分支提供 wheel 源码和仓库构建检查。开发构建可执行 `pdm run check:extension-wheels`，安装验收使用本地 Registry 夹具。

## 通过 MCP 使用

个人和公司共用信息库时，按[指定账簿授权](../../docs/40-deployment/mcp-sink.md#只授权指定账簿)创建 `core.mcp-extension.v1` Sink。在 `blocks` 中填写账簿块 ID。用 `accounting_books()` 确认范围，`accounting_accounts` 查看科目，`accounting_vouchers` 和 `accounting_voucher` 查看凭证、分录与凭据引用。受限入口无法打开任意块、创建账簿或导入文件。制单、记账和冲销时，凭据与维度须归属同一账簿，`party` 必须指向本账簿的往来单位。已有的外部引用仍会显示 ID。其他块引用整张凭证时仍可补充分录。若要删除的凭证或替换的分录有外部引用，操作会被拒绝，错误中的 `referenced_targets` 指明被引用的本账簿块 ID。

对于可访问整个信息库的客户端，在 `core.mcp.v1` Sink 的 `extensions` 中授权 `inkcre/accounting`，再用 `query_extensions` 运行 `help("accounting")`。可以查询账簿、科目、往来单位、凭证、余额、明细账、报表、期间和待核销分录，也可以取得 XLSX 或 CSV 下载链接。新建往来单位、草稿、记账、冲销及核销操作需要 Sink 写权限。函数返回的 ID 都是块 ID。按摘要或来源编号查找凭证、查看分录和原始资料，可以直接用 `query`、`read_blocks` 和 `expand_entities`。新凭证要等索引更新后才能搜到。先查科目再建草稿，向用户展示借贷分录后再记账。发现已记账凭证有误时使用冲销。

授权方法见 [MCP 部署说明](../../docs/40-deployment/mcp-sink.md)，下载链接需要先配置[公网地址](../../docs/40-deployment/downloads.md)。反结账、维护科目和报表定义，以及 GnuCash 导入通过 REST 操作。

### 复核往来与草稿

`accounting_vouchers` 按页返回凭证币种、借贷双方总额、凭据数和往来方 ID。需要明细时，对完整信息库可用 `read_blocks` 批量读取该页凭证的 solved 内容。只查过账前的分录错误和核销提示，可在 `query_extensions` 中运行

```python
page = accounting_vouchers({"book": 1, "state": "draft"})
ids = [v["id"] for v in page["rows"]]
accounting_validate_drafts({"book": 1, "transactions": ids}) if ids else []
```

按账簿替换示例 ID，用 `offset` 和 `limit` 继续取下一页。每批校验 1 至 1000 张，结果按请求顺序返回。核对 `issues` 和 `warnings`，前者阻止过账，后者说明未进入核销清单等影响。每次过账都会重新检查草稿及其关联依据。

小企业模板中的其他应收款和其他应付款默认启用 `open_items`。可以先保存欠缺对象的草稿，待确认真实往来方后补上 `dimensions.party` 才能过账。旧账簿保留原配置。若科目与模板往来科目同码同名同类别或分录已标明往来方，但科目未启用核销，校验会提示。启用前先区分暂估与已确认的往来，避免为通过校验而虚构个人债权。未发生过账的科目可以通过 `PATCH /accounting/books/{book}/accounts/{account}` 修改 `open_items`。

按往来方核对余额可调用 `accounting_party_balances({"book": book, "account": account, "end": "2026-12-31", "include_drafts": True})`，REST 对应 `GET /books/{book}/ledgers/party-balances`。可用 `party` 指定往来方，省略科目和往来方时返回账簿所有往来科目的分组余额。金额采用本位币借方减贷方，`posted_balance` 为已记账余额，`draft_difference` 为纳入试算的草稿差额，`scope` 显示期末和凭证覆盖范围。未归户余额的 `party_id` 为空，`open_items` 表示科目的核销配置。启用核销的科目可以通过 `accounting_open_items` 查询待核销分录。草稿校验中的同科目核销提示合并显示，`lines` 为涉及的分录行号，`missing_party_lines` 为未归户行号。

### 月结和报表定稿

通过 `query_extensions` 核对期间、凭证和报表。生成结转草稿、记账、月结和定稿都需要 Sink 写权限，通过 `run_extension_action` 执行。每次写入的 `summary` 应说明账簿、期间和具体操作。

1. 用 `accounting_period_status` 确认该月可以记账，用 `accounting_vouchers` 和 `accounting_balances` 检查截至月末的草稿和余额。调用 `accounting_profit_transfer({"book": book, "period": "2026-02", "body": {"account_id": equity, "actor": "制单人"}})`，其中 `equity` 是该账簿可记账的权益科目 ID。系统按截至月末的累计损益余额生成结转草稿，无余额时返回 `None`。同月已有结转草稿时，错误会给出 `transaction_id`，用 `accounting_voucher` 取回。
2. 展示借贷分录并复核后，调用 `accounting_post` 记账。待核实或需排除的草稿，使用 `accounting_review_draft`，在 `body` 中提供 `state`（`held` 暂缓、`excluded` 排除、`draft` 恢复）、`reason`、`actor`。复核记录保留决定时间及凭据。暂缓和排除的凭证占用本账簿的来源引用，不参与记账或重新推荐。暂缓的草稿需恢复或明确排除后才能月结。补件或更改摘要时用 `accounting_patch_draft`，在 `body` 中传 `append_evidence`（账单行或原始资料的块 ID）或 `memo`。仅未经复核且无核对入边的误建草稿可用 `accounting_delete_draft` 物理删除。确认月结时调用 `accounting_close_period({"book": book, "period": "2026-02", "body": {"reason": "二月复核完成", "actor": "复核人"}})`。这会锁定该月及以前的记账日期。可用 `accounting_period_status` 回查 `closed`、`accepts_postings` 和操作记录 `history`。
3. 从 `accounting_report_definitions` 的轻量清单选择本账簿的报表定义，需要行规则时传 `detail=True`。用 `accounting_report` 预览，检查 `reconciliation_ok`、`scope` 和 `issue_blockers`，确认 `can_issue` 后调用 `accounting_issue_report({"book": book, "definition": definition, "period": period})`。签发时会重新核对当下的草稿和已过账数据。定稿和月结是独立操作，`scope.period_closed` 会提示该期间是否已锁定。签发成功返回定稿 ID、时间、期间和定义版本。
4. 结果不确定时，用 `accounting_issued_reports({"book": book, "period": period})` 查阅从新到旧的定稿回执。只有明确需要另行定稿时，才在定稿请求中将 `previous` 设为同期间、同定义的最新定稿 ID。旧版仍然可读。
5. 用 `accounting_issued_report({"book": book, "report": report_id})` 读取快照。按需传 `trace=True` 追踪主列及比较列的凭证和分录。用 `accounting_export_issued_report({"book": book, "report": report_id, "format": "xlsx"})` 导出已保存的数字，格式也可为 `csv`，下载链接有效期为 15 分钟。`accounting_report` 和 `accounting_export` 始终按当前账务重新计算。

`scope.opening` 和 `scope.period` 分别统计期初之前和期间以内的已过账、普通草稿、暂缓和明确排除凭证。比较列有单独的 `comparison_scope`，例如季报利润表的本年累计金额。若 `opening_status` 为 `no_prior_posted_activity`，说明账中缺少期初之前的过账记录，需要核对实际期初，系统无法据此确认真实期初为零。普通草稿和暂缓未处理时不能签发。明确排除的凭证不会参与计算。完全缺少已过账记录的范围也不能签发，有往期已过账记录的无活动期间可以签发。

年结复核可在 `accounting_report` 或 `accounting_balances` 传 `include_drafts=True`，将基币金额和数量完整的普通草稿纳入试算。`scope.included_draft_ids` 和 `scope.excluded_drafts` 列出纳入及排除的草稿，`draft_difference` 表示相对已过账金额的变化。试算无写入操作，不能签发。REST 的 `reports/{definition}` 和 `ledgers/trial-balance` 也支持 `include_drafts=true`。`accounting_export` 和报表 REST 入口可以导出试算，文件名带 `-trial`，金额及比较列的草稿差额、来源口径和核对状态一并列出。XLSX 的“检查”和“口径”工作表提供完整核对信息，MCP 下载结果及 REST 导出响应也提供勾稽状态。

小企业模板的三个主表按财政部附录第 74–75、78、82 页的 25 项勾稽关系逐列核对。例如利润表第 22 行营业外收入应大于等于第 23 行政府补助。`checks` 中的 `line`、`operator`、`terms` 标明涉及的行次及公式，`left_value` 和 `right_value` 为公式两侧金额，包含关系的 `difference` 是不足额（合格为零）。不满足的勾稽关系会阻止签发，预览和导出仍可用于定位及复核。`rows` 中的 `role` 区分正式报表项目（`statement`，包含“其中”明细）、计算中间项（`calculation`）、诊断项目（`diagnostic`）及试算平衡表的科目（`account`），小企业正式行另有 `line_number` 对应附录行次。 [小企业会计准则附录](https://kjs.mof.gov.cn/zhengcefabu/201111/P020111118325852734144.pdf)

首年迁移复核时，`scope.first_posted_date` 给出首笔已过账凭证的日期。`scope.fiscal_opening_basis` 为 `recorded_movements_only` 时，本会计年度的报表余额仅由账内变动累计，须自行核实是否缺失年初余额；`recorded_history` 表示年初前有账内活动，仍须核对历史资料完整性。`comparison_basis=missing_recorded_activity` 表示比较期间无已纳入计算的账内活动，JSON 中保留原数值字段，表格比较列留空。

可从已经核对的原始科目余额表或上年报表录入临时试算基数。调用 `accounting_report` 时传入 `opening_trial={"date":"2026-01-01","evidence":[来源Block ID],"balances":[{"account_id":科目ID,"balance":"100.00"},{"account_id":科目ID,"balance":"-100.00"}]}`。填写本会计年度第一天的全部已有余额（借方正数、贷方负数），外币同时填写有符号的 `quantity`，往来科目须按 `party_id` 细分。年初基数适用于该年度的全年、各季度和各月份，年初前已存在凭证或同一来源已绑定凭证时会拒绝试算。`accounting_balances` 也接受 `opening_trial`，须指定 `start`，且基数日期不得晚于 `start`。年度利润表、现金流量表以及资产负债表的年初比较列可另传 `prior_year={"period":"2025","definition_version":1,"evidence":[来源Block ID],"rows":{正式行编号:金额字符串}}`，所有正式行须完整（包含确认为零的行），并通过报表勾稽验证；比较期已有凭证时拒绝重复补入。资产负债表同时传入科目级期初和归档行时，二者数值须一致。单独传入归档行仅填充比较列，不改变本年余额。试算不写账、不产生可签发财务报表。`scope.opening_trial`、`prior_year` 保留输入来源和数据，`opening_trial_difference` 表示相对未补入基数的报表行变化。

### 首年正式启用

先用上述试算核对余额和比较列。需要在新账中正式承接时，通过写入入口调用 `accounting_opening_draft({"book": book, "opening": opening_trial, "comparisons": [{"definition": annual_flow_id, "comparison": prior_year}]})`。只接受财年首日和本位币科目。比较资料可省略，按利润表、现金流量表等年度流量定义分别提供，要求版本相符、行次完整且勾稽通过。资产负债表的年初数来自科目余额，重分类应有独立依据和分录。

生成的期初凭证日期为启用日前一日。核实来源、借贷明细和往来对象，再用普通记账操作过账。发现错误时删除未审核的期初草稿，复核后重建。过账前再查有无冲突的历史业务。启用日前的期间仅为余额承接边界，不用于编制旧年度发生额报表。请勿再补录已包含在余额中的历史业务。首年年度流量表仅在此前唯一业务为已过账期初凭证时采用所附比较资料，未提供的比较列留空。比较资料保留在凭证和定稿中。临时试算仍不可签发。

补记以前期间实际收付且有证据证明不属于本期收付时，可在现金科目分录上明确填写 `cash_flow="inkcre:opening-cash-adjustment"`。该金额计入现金流量表的期初调节，不增加本期收付，保留账面发生日与原有损益分类。若自定义报表已将同名代码映射为普通流量，沿用其原有规则。签发前核对现金流量表期初与所附上年期末，差异会阻止定稿。

小企业利润表行 19 利息费用由财务费用分录的 `financial_expense` 补充分类生成。录入草稿时填写 `interest`（利息净额的借贷分录）或 `other`（手续费等其他费用），已有凭证可在核实原始单据后调用 `accounting_classify_financial_expense({"book":book,"tx":凭证ID,"posting":分录ID,"body":{"financial_expense":"interest","reason":"核对来源"}})`。该操作记录分类历史并同步红字冲销对应分录。原模板定义无需变更；用户已配置行 19 的映射规则时仍按其规则生成。`financial_expense_classification` 检查会列出财务费用下尚未分类的分录，供复核。

## 账单导入与银行对账

建行个人活期明细保留银行原始摘要，按金额正负判断方向。新增摘要不影响整份导入，仍校验币别、流水序号、日期、余额链和汇总。支付宝零元全额抵扣可以只列优惠名称。零元行保留在账单内，核对时跳过，不生成凭证。

同一组账单操作通过 MCP 函数和 REST 暴露，两条入口共用同一实现。HTTP 客户端使用 [REST API](#rest-api) 中的账单路由完成同一流程；路由把 `book` 放在路径中，请求体不再重复 `book`，其余参数和响应与下列 `accounting_bill_*` 函数一致。

1. 用 `query_extensions` 执行 `help("accounting")`。准备好 Core 文件块 ID。邮件附件可用 `query` 找到邮件，再用 `read_blocks` 打开附件。若是加密 ZIP，按 [Core 解压说明](../../docs/40-deployment/mcp-sink.md#解压-core-文件块)先取得独立文件块。
2. 通过 `accounting_books()` 选人民币账簿。需要新个人账簿时，可操作 `accounting_create_personal_book({"name": "个人账簿"})`。也可用 `inkcre-cli upload` 上传本机账单。使用上传返回的文件块 ID 或已取回的附件块 ID，对每份原件执行 `accounting_bill_import({"book": book, "file": file_id})`。接受微信 XLSX、支付宝 CSV、美团 CSV、建行个人活期账户全部交易明细 XLS、建行对公账户交易明细 TXT、中行个人借记卡交易流水明细清单 PDF，格式按内容识别。校验失败会给出行号或声明值和计算值，整份文件没有写入。
3. 先导完同一期间的来源。用 `accounting_accounts({"book": book})` 取得科目 ID，将返回的 `unmapped` 字符串作为键传给 `accounting_bill_map({"book": book, "methods": {...}})`。每张银行卡和每个钱包分别映射到对应资产或负债科目。映射在同一账簿内复用，传 `None` 可移除。
4. 用 `accounting_bill_preview` 查看汇总。它列出各状态、待处理原因、交易对象的笔数和金额，以及推断配对笔数。可按日期、账单行或状态过滤，用 `group_by` 按对方、商品、交易类型或来源汇总。分类规则按顺序取首条匹配，`overrides` 覆盖单笔分类。
5. 用 `detail=True` 和 `status="pending"`、`"inferred"` 或 `"suspected"` 复核例外。确认汇总后，用同一组参数及 `token` 调用 `accounting_bill_generate`。汇总 token 覆盖整个筛选范围，每批最多处理 300 组。用响应的 `next_token` 继续，直到它为空。默认生成草稿。用户已明确批准记账时，可用 `post=True` 同步记账。也可以复核草稿后按日期或凭证 ID 调用 `accounting_bill_post`，每批最多 500 张。记账校验失败时整批回滚。
6. 用 `read_blocks` 打开凭证及其 `evidence` 账单行。账单行的 `bill_file` 指向文件块。对解压文件用 `expand_entities` 沿 `core.zip.member` 回到 ZIP，再沿入边查看邮件附件。

### 银行账单文件与覆盖期间

中行 PDF 使用带文字层、全部收支及全部币种筛选、仅含人民币交易的原始导出。用借记卡号作为银行账户，映射返回的 `中行账户(完整卡号)`。校验每页的账号、期间、页码、行数、借贷发生数和跨页余额。建行和中行尾号相同也不会互相充当覆盖凭证。附言换行时保留完整明细，不猜测不确定的交易对方。

加密 PDF 需 Core 0.43.0 或更新版本。将口令放入 `run_extension_action` 的 `password`，在同一次脚本中先打开再核对，示例中的文件和账簿 ID 需替换。

```python
core_open_pdf({"file": 123})
accounting_bill_inspect({"book": 456, "file": 123})
```

正式导入时重新提供口令，将第二行改为 `accounting_bill_import`。检查不会导入任何流水。HTTP 检查与导入接口用 `X-File-Password` 请求头，避免在 URL、请求体、脚本和摘要中包含口令。

- `accounting_bill_inspect({"book": book, "file": file_id})` 只读校验一份明细，返回 `format`（建行个人 `ccb_personal_xls`、对公 `ccb_corporate_txt`、中行个人 `boc_personal_pdf`）、账号、文件自身查询起止日 `start` / `end`、首末笔交易日期 `first_transaction_date` / `last_transaction_date`、推算期初余额和末笔余额。邮件正文若写明期间，可同时提供 `expected_start`、`expected_end`，从 `warnings` 检查与文件实际期间的差异。
- 建行个人账单附言从 `***` 补为明文时，仅在两份记录一一对应、除附言和派生编号外全部字段相同时沿用原行。两份文件均保留关联，按明文匹配渠道。先导入明文时不会退回掩码。已有重复行不会被批量改写。
- 建行对公 TXT 包含独立借贷发生额以及汇总尾行。导入会校验账户、币种、记账日期范围、逐笔余额、借贷发生额和笔数。原始 `corporate_reference`（账户明细编号-交易流水号）及 `booking_date`（记账日期）随行保存，重叠期间由账号和流水号去重。同一行可沿 `bill_file` 追溯到多份原件。
- 零笔的对公文件只含表头与汇总，导入时需提供 `bank_account`，回执以 `bank_account_source="provided"` 标明所填账号来源。零笔文件同样记录覆盖期间，无法确定的余额以 `null` 表示。
- `accounting_bill_coverage({"book": book, "start": "2026-01-01", "end": "2026-12-31"})` 返回各银行账号在目标日期范围内合并后的 `covered` 及 `gaps`，并列出实际导入文件资料。用 `bank_account` 仅查询特定银行账号。零笔区间、相邻区间和重叠区间均合并，末笔日期与查询结束日期分别显示。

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

- `link` 只补原始资料，不改写已有凭证摘要或分录。
- `matches` 把银行行 ID 指向同笔交易的另一行或多行，例如 `{银行行ID: [明细行ID1, 明细行ID2]}`。拆分的多个银行行也可用各自 ID 指向同一明细行。显式指定可跨交易日期，金额须守恒、方向和账户须一致。预览会展示各行原始日期，并标记日期不同的配对。多账户候选的充值要指定实际银行行。完整对方账号按完整号码核对。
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

上传重发时复用 `Idempotency-Key`。重复的提交请求复用当前任务。同一个回执可在任务失败、取消、超时或执行进程中断后调用 `/retry`，继续当前阶段。提交重试可在请求体中提供修正后的 `rates`。待执行任务由 Core 在启动后继续发现。校验失败的原因见 `issues`，后台运行异常可用 `job_id` 查询 Core Job 记录。

原始文件默认以资料块保留，导入凭证可以回查原件。上传时传 `retain_source=false` 可在提交后删除该上传文件。发票、计划交易和预算只统计，账务凭证照常导入。作废凭证留痕并排除出账表，模板交易只统计，GnuCash 结账凭证计入资产负债表并排除出利润表。

## REST API

以下均相对于 `/accounting`，使用 `Authorization: Bearer <Peer JWT>`。写接口接受 `Idempotency-Key`。同一路径同一键须复用原请求。校验以 `issues` 返回字段、行和原因。

| 路径 | 用法 |
| --- | --- |
| `/books`、`/books/{book}` | 创建、列出、读取及修改设置 |
| `/books/{book}/accounts`、`/commodities` | 浏览和维护科目与币种。科目默认树形，`tree=false` 返回平铺列表 |
| `/books/{book}/parties` | 列出和新建往来单位。同名时返回已有的往来单位 |
| `/books/{book}/bills/import` | `POST` 导入一个 Core 文件块或指向文件的附件块，返回新增、重复、状态变化和未映射支付方式 |
| `/books/{book}/bills/inspect` | `POST` 只读校验账单文件，返回文件实际查询期间、交易日期、推算余额以及声明期间不一致的警告 |
| `/books/{book}/bills/coverage` | `POST` 按账簿及可选银行账号合并 `start` 到 `end` 期间的已导入账单覆盖范围与缺口，列出原件信息 |
| `/books/{book}/bills/payment-methods` | `PATCH` 保存支付方式到资金科目的映射，`methods` 的值为 `null` 时移除该映射 |
| `/books/{book}/bills/preview` | `POST` 预览账单。默认返回汇总和复核 token；`detail=true` 返回明细分页。支持日期、行、状态、`rules`、`overrides`、`matches`、`separate_from`、`independent`、`ignore`、`restore`、`resolutions`、`transfer_accounts` 和 `funding_accounts` 等复核参数 |
| `/books/{book}/bills/generate` | `POST` 凭预览 token 生成草稿，或经明确批准后以 `post=true` 同步记账。每批最多 300 组，用 `next_token` 继续。请求建议带 `Idempotency-Key`，断线后用同一键重试可取回原结果 |
| `/books/{book}/bills/post` | `POST` 按日期范围或凭证 ID 记账已保存的账单草稿，每批最多 500 张。暂缓或排除的草稿会在 `skipped` 中列出 |
| `/books/{book}/transactions` | 草拟、读取和筛选凭证，`PUT`、`DELETE` 修改或删除草稿 |
| `…/transactions/validate` | POST 只读批量校验，提供草稿 ID 数组 `transactions` |
| `…/transactions/{tx}/validation`、`/post`、`/reverse` | 校验、记账和红字冲销。冲销请求包含日期与理由。冲销凭证不能再次冲销，更正时重新制单 |
| `…/transactions/{tx}/postings/{posting}/reconciliation` | 追加对账状态和对账日期，保留理由与可选原始资料 |
| `…/transactions/{tx}/postings/{posting}/cash-flow` | `POST` 追加或更正已记账分录的现金流分类。请求包含 `cash_flow`、`reason` 和可选 `actor`。传 `cash_flow: null` 清除指定分类 |
| `PATCH …/transactions/{tx}` | 可选 `memo` 和 `append_evidence`（块 ID 数组），只更新摘要及追加凭据，保留分录 ID；账单行可用独立的行块 ID |
| `POST …/transactions/{tx}/review` | 暂缓（`held`）、排除（`excluded`）或恢复（`draft`），需填写 `state`、`reason`、`actor`，返回含 `review_history` 的凭证 |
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

用 `trace=true` 展开报表行的凭证、分录、带符号贡献及原始凭证块 ID。定稿保存主列和比较列的金额与溯源。已结账期间允许补充或更正现金流分类，历史保留原分类、新分类、理由、所填操作人和时间，可重新预览或另行定稿。结账仍锁定截至该月的账务日期，须从最近的已结期间开始反结账。整月余额和常规现金流预览可使用月度派生汇总。追溯、部分月份、缺少汇总及现金标记不匹配的期间按需从凭证计算。用 `rebuild-summary` 重建旧现金流汇总。

## 已知限制

指定账簿的授权只约束对应的受限 MCP 入口。Peer 权限和通用 MCP 的读取范围仍覆盖整个部署。制单、审核和操作人字段由调用方填写，没有可信身份或岗位分离。扩展 API 通过冲销更正已记账金额，通用资料接口可绕过账务语义。当前实现未做防篡改和电子档案接口，未宣称符合财会〔2024〕12 号。结转有外币计量数量的损益科目时，先手工编制并校验结转凭证。
