移除块与 HTTP 接口顶层的 file_metadata 字段。Core Host 0.3.16 将原件的存储指针与文件属性合存于 content，读写层兼容原有指针。迁移会转存已有文件属性并移除独立列和来源索引。
