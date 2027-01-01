import { extensionDocs } from '../../../../../docs/_shared/website/extension-docs/preset.mts'

export default extensionDocs({
  name: 'inkcre/webdav', title: 'WebDAV 资料来源', scope: 'global',
  description: '同步已有目录的文件引用，按需读写 WebDAV 原件。',
  sidebar: [{ text: '配置与采集', link: '/' }],
})
