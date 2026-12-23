# 会计扩展

`inkcre/accounting` 是 Python Peer 的第一方 REST 扩展，默认停用。它在同一个 InKCre 信息库中保存账簿、凭证、独立分录和原始资料关系。运行需要兼容的 `core-py`（`>=0.3.16 <0.4.0`）。`openpyxl` 是扩展依赖。

## 安装和启用

将扩展 wheel 安装到 Peer 使用的 Python 环境。Peer 需要从配置的扩展 Registry 解析同一个版本的 Python 分发元数据。选定版本后，扩展保持停用，直至执行启用操作。

1. 在 Peer 使用的 Python 环境安装带分发元数据的 `inkcre-ext-accounting` wheel。
2. 使用 Peer JWT 请求 `POST /extensions/inkcre/accounting/selection`，请求体为 `{"version":"0.1.0","distribution":"python"}`。使用 Registry 中实际可用的版本。
3. 请求 `POST /extensions/inkcre/accounting/enable`。状态返回 `running: true` 后，请求 `GET /accounting/templates` 验证。

当前分支提供 wheel 源码和仓库构建检查。开发构建可执行 `pdm run check:extension-wheels`，安装验收使用本地 Registry 夹具。

## 账簿和模板

创建账簿时提供 `name`、`entity` 和 `base_currency`，可选 `fiscal_start_month` 及 `template`。省略 `template` 即从空账簿开始。模板里的科目和定义会复制到本账簿，可独立修改。已有账簿通过 `POST /accounting/books/{book}/templates/{template}` 补装缺失的报表定义，可使用 `PUT /accounting/books/{book}/report-definitions/{id}` 更新既有定义及科目映射。

- `general` 按科目类别取数，适合 GnuCash 导入账簿和个人账簿。为收支或对方科目设置 `cash_flow` 后可以完成现金流量分类。
- `small-enterprise-cn` 包含 66 个科目及三张主表定义。资产负债表列示期末和年初余额，利润表、现金流量表月报列示本月与本年累计金额，年报列示本年与上年金额。官方附录也给出部分行业增列及分析填列方法。到期重分类和行业增列项目须按实际账簿配置，附注和其他附表由业务另行编制。报表导出采用扩展的行列布局。科目表见附录第 1–3 页，主表和填列说明见第 68–84 页。[财会〔2011〕17 号通知](https://kjs.mof.gov.cn/zhengcefabu/201111/t20111107_605525.htm) · [准则正文](https://kjs.mof.gov.cn/zhengcefabu/201111/P020111118325852319878.pdf) · [科目和报表附录](https://kjs.mof.gov.cn/zhengcefabu/201111/P020111118325852734144.pdf)

在 `templates/` 增加 JSON 文件即可增加模板。公式仅能对本表前序行做加减。报表定义可按科目类别、编码、前缀、范围匹配，并可拆分往来借方和贷方余额。

## GnuCash 导入

以原始请求体上传 XML v2 或 gzip。压缩请求最多 64 MiB，解压后最多 128 MiB。XML 深度上限为 48。

```text
POST /accounting/imports/gnucash?name=示例&base_currency=CURRENCY:CNY
POST /accounting/imports/gnucash/{id}/commit
GET  /accounting/imports/gnucash/{id}
GET  /accounting/imports/gnucash/{id}/source
```

`book_id` 可指定已有账簿。预览返回科目、期间、币种、未导入内容和问题。对需要换算的凭证，在提交 JSON 中传 `{"rates":{"交易GUID":"7.125"}}`。汇率始终表示一单位交易币种对应的本位币金额。新账簿缺少可判断的本位币时，重新上传并指定 `base_currency`。提交在一个事务内完成，重复的原始凭证跳过，发生变化的已记账 GUID 报告冲突。

原始文件默认以资料块保留，导入凭证可以回查原件。上传时传 `retain_source=false` 可在提交后删除该上传文件。发票、计划交易和预算只统计，账务凭证照常导入。作废凭证留痕并排除出账表，模板交易只统计，GnuCash 结账凭证计入资产负债表并排除出利润表。

## REST API

以下均相对于 `/accounting`，使用 `Authorization: Bearer <Peer JWT>`。写接口接受 `Idempotency-Key`。同一路径同一键须复用原请求。校验以 `issues` 返回字段、行和原因。

| 路径 | 用法 |
| --- | --- |
| `/books`、`/books/{book}` | 创建、列出、读取及修改设置 |
| `/books/{book}/accounts`、`/commodities` | 浏览和维护科目与币种。科目默认树形，`tree=false` 返回平铺列表 |
| `/books/{book}/transactions` | 草拟、读取和筛选凭证，`PUT`、`DELETE` 修改或删除草稿 |
| `…/transactions/{tx}/validation`、`/post`、`/reverse` | 校验、记账和红字冲销。冲销请求包含日期与理由 |
| `…/transactions/{tx}/postings/{posting}/reconciliation` | 追加对账状态和对账日期，保留理由与可选原始资料 |
| `…/transactions/{tx}/evidence` | 以 `block_id` 关联已有资料，`DELETE /evidence/{block}` 解除关联 |
| `/books/{book}/settlements` | 指定收款分录、往来分录和金额进行核销，`POST /{id}/revoke` 按理由撤销 |
| `/books/{book}/periods/{YYYY-MM}` | 读期间状态。`POST /profit-transfer` 生成结转草稿，审核后记账。`POST /close`、`/reopen` 结账或按理由反结账 |
| `…/periods/{YYYY-MM}/rebuild-summary` | 从该月已记账凭证重建月度汇总 |
| `/books/{book}/ledgers/{kind}` | `trial-balance`、`general`、`detail`、`journal`、`open-items`。按需指定 `start`、`end`、`account` 和分页 |
| `/books/{book}/report-definitions` | 读取、新建及改版 |
| `/books/{book}/reports/{definition}` | `?period=2026-12&format=json` 预览，期间也可为会计年度 `2026` |
| `…/reports/{definition}/issue`、`…/issued-reports/{id}` | 检查通过后定稿，按原定义版本和数据取回。导出支持 `json`、`csv`、`xlsx` |

草稿请求的 `lines` 至少包含 `account_id`、`side`（`debit` 或 `credit`）、`value`。同币种、同计量单位时其他金额由扩展填充。金额以字符串传递，例如 `"123.45"` 或 `"1/3"`。外币和证券须按校验提供计量数量、本位币转换条件及可选的指定差额行。辅助核算用 `dimensions` 中的角色与块 ID 表示。负金额保留原借贷方向。导出保留精确文本，XLSX 金额单元格类型是文本。

用 `trace=true` 展开报表行的凭证、分录、带符号贡献及原始凭证块 ID。定稿保留主列和比较列的溯源。未归类现金流仍可预览，修正定义、科目默认分类或冲销重记后再定稿。结账会锁定截至该月的账务日期，须从最近的已结期间开始反结账。整月余额和常规现金流预览可使用月度派生汇总，明细追溯直接读取凭证。部分月份以及缺少汇总的历史期间从原始凭证推导。

## 已知限制

Peer 权限覆盖整个部署，账簿之间没有访问隔离。制单、审核和操作人字段由调用方填写，没有可信身份或岗位分离。扩展 API 通过冲销更正已记账凭证，通用资料接口可绕过这些语义。当前实现未做防篡改和电子档案接口，未宣称符合财会〔2024〕12 号。结转有外币计量数量的损益科目时，先手工编制并校验结转凭证。现金与非现金多方向交错的凭证需人工拆分以明确现金流分类。
