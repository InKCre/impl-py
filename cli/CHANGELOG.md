# inkcre-cli Changelog

<!-- towncrier release notes start -->

## 0.4.0 - 2026-12-05

### Added

- Use `extension select --source-repository` to select an exact Extension version from GitHub.
  Omit the option to keep the current source or pass `--registry` to use the configured Registry. (#github-extension-source)

### Changed

- 连接示例补齐本机输入格式，扩展管理指南明确所选版本、启用意图与实际运行状态的读法。 (#documentation-entry)

### Fixed

- 提高 CA 证书包版本下限，避免独立安装 CLI 时使用包含受影响 emSign 根证书的旧信任库。 (#ca-bundle)


## 0.3.0 - 2026-10-27

### Removed

- Replace `extension install/uninstall` with `extension select --distribution python|module_federation --version VERSION` and `extension unselect`, fixing requests that return 405 against current Core. Selection and unselection accept `--peer`; unselection preserves shared configuration and collected information. Add `extension status` and discover configuration schemas from the connected Peer's status rather than removed shared-identity fields. These commands require Core's Extension management v2 API and do not support the old management interface. (#selection-v2)


## 0.2.1 - 2026-10-21

### Changed

- Rename the package Repository URL from `InKCre/core-py` to `InKCre/impl-py`. (#rename-repository-impl-py)


## 0.2.0 - 2026-09-20

### Added

- Add Sink lifecycle management and asynchronous Agent Query commands.


## 0.1.0 - 2026-09-14

### Added

- 提供独立的 inkcre-cli：经 Core REST 检索与读取信息、动态发现 Resolver 方法和输入 schema、管理 Source/Agent/config/Extension/Cron，并支持 Job 有界观察、停止请求及完整二进制文件交付。
