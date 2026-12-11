# Python 外部信任

先按[部署信任边界](../_shared/20-product-tdd/security-boundary-model.md)判断调用者。Python 宿主承载第三方协议入口，接纳某个入口只授予其显式业务权限。能通过插件调用的模型客户端不自动成为部署 Peer。维护诊断、预览和外部模型接入时，核对凭据与载荷的真实接收方。
