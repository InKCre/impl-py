import { extensionDocs } from '../../../../../docs/_shared/website/extension-docs/preset.mts'

export default extensionDocs({
  name: 'inkcre/webdav', title: 'WebDAV 资料来源', scope: 'global',
  description: '从已有的 WebDAV 目录采集资料原件。',
  sidebar: [{ text: '配置与采集', link: '/' }],
})
