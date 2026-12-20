媒体解读 Job 支持通过 `after_block` 和 `next_after_block` 逐批处理积压，即使前一批全部失败也能继续。远端 HTTP 失败诊断会区分 403 和 404，失败原因只记录状态码。
