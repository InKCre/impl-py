# 开发和验证 CLI

在仓库根目录使用 Python 3.12 和 PDM 2.28.0。CLI 有自己的锁文件和虚拟环境，下面的命令不需要数据库、运行中的 Core 或个人连接。

```bash
bash scripts/automation/repository_check.sh prepare cli
pdm run -p cli inkcre-cli --help
pdm run -p cli inkcre-cli connection set demo --schema --json
pdm run -p cli test -k upload
pdm run check:cli
```

`connection set demo --schema` 只显示本地输入合同，不写连接文件。省略 `-k upload` 运行全部 CLI 测试。最后一条命令还检查锁文件、格式、静态类型和打包，生成 `cli/dist/` 下的源码包和 wheel。切换分支后缺少模块时，重新运行第一条命令。

## 验证输入和输出

- 改远端命令时，用 [invoke 或 exchange](../tests/cli_harness.py) 走真实的 Click 入口和 HTTP 请求构造，传输层用假响应。对照[实际发布的 HTTP 合同](../../contracts/http/openapi.json)核对方法、路径和参数，见[翻页和部分失败](../tests/test_recall.py)。远端命令的 `--schema` 可能请求所选 Core 或扩展，不能用离线帮助代替这一步。
- 需要手动写入时，使用隔离部署，显式指定测试用 `--connections-file` 和 `--connection`。敏感 JSON 用 `--input -` 从标准输入读取，避免留在命令历史。它和 `--input-json` 互斥。
- 脚本消费 `--json` 时分别检查标准输出、标准错误和退出码。逐项失败仍可能返回成功项。错误对象含 `detail`，收到 HTTP 错误时还含 `http_status`。不要把连接详情或响应正文原样贴进日志。
- 用 `--json --output-dir <临时目录>` 测试导出。按返回的 `file` 打开入口文件，JSON 中附件的相对路径从入口目录解析。检查文件字节和原字段，示例见[附件导出测试](../tests/test_export.py)。

交付前把新 wheel 装到干净的虚拟环境，在仓库外运行安装后的 `inkcre-cli --help` 和受影响的命令。行为变化按[独立发行约定](../../CONTRIBUTING.md#release-intent)记录到 `cli/.changes/`。
