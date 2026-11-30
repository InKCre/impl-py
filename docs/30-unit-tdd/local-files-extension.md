# 本地文件读取分发

`extensions/local_files` 交付 `inkcre/local-files` 的 Python 读取能力，解释 `extensions.local_files.file.v1`／`file.v2` 与 `body` 关系。源合同在 Hub 的[本地文件合同](../_shared/20-product-tdd/local-files-contract.md)。目录监视、文件提取及共享写入由具备文件权限的执行分发完成；Python 分发通过 [分发入口](../../extensions/local_files/__init__.py) 提供精确 Resolver。

`LocalFileResolver` 保持 v1 的唯一 inline `core.text.v1` 正文合同；`LocalFileV2Resolver` 按正文实际采用的 text、HTML 或 Markdown resolver 生成文字投影，允许首次失败时尚无正文。原件失效或当前提取失败仍返回最后成功正文，同时保留状态和提取范围。位置只作为文字解释，不访问本机路径，不尝试远端取文件，也不物化其他副本。此功能复用已有 Source／Job／图模型，没有新增迁移。
