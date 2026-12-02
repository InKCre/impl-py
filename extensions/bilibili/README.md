# B 站收藏夹读取

`inkcre/bilibili` 的 Python Distribution 解释共享信息库中的 B 站 v1 资料，为 Python Peer 提供读取与现有词法检索所需的文本投影。采集由同一插件的 Web Distribution 借用用户选择的浏览器完成；Python 读取不需要该浏览器在线，也不接触 B 站账号或 cookie。

## 使用

在需要解释或索引 B 站资料的 Python Peer 上安装并启用本 Distribution。Web 采集得到的账号、收藏夹、视频和收藏条目随后可由普通 Resolver 读取。现有 `core.feature_retrieval.lexical.maintain.v1` Job 负责维护索引；本插件只提供标签和文本解释，不另外写一套索引。

视频文本包含已保存的标题与简介，收藏夹文本包含名称与简介。未知标题使用原生身份作为可读回退；缺省字段表示未知。记录的直接关系继续通过普通图接口读取，包含收藏夹归属、成员与 UP 主。

<a id="持久契约"></a>

## 资料范围

账号、收藏夹、视频和收藏条目通过[共享收藏图](../../docs/_shared/20-product-tdd/bilibili-archive-contract.md)关联。Python 分发读取已保存的内容与关联；需要采集、修改源站收藏或从源站补抓时，须另行使用对应能力。

## 兼容与验证

Host SDK 范围见[分发清单](pyproject.toml)，Python App 提供的 Host SDK 版本见 [`app.version.CORE_VERSION`](../../app/version.py)。Python 读取与词法投影实现见[设计](../../docs/30-unit-tdd/bilibili-extension.md)。

```sh
pdm run python -m pytest -q tests/extensions/bilibili
pdm run python -m build --wheel extensions/bilibili
```

单元测试使用与 Web v1 形状一致的虚构资料，并调用现有词法投影入口。跨 Peer 检索还需要 Web 分发先完成浏览器采集。
