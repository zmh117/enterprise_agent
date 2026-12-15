## ADDED Requirements

### Requirement: 知识同步镜像安装并验证 Subversion 客户端

平台构建知识同步依赖的 `ones-mcp` 镜像时 SHALL 通过 HTTPS 访问 Debian 官方软件源，保留证书、签名和包完整性检查，对索引和包下载的暂时性故障进行有限重试。

#### Scenario: 构建并复用同步镜像

- **WHEN** 通过 Compose 构建 `ones-mcp`、知识同步和知识运维控制器
- **THEN** 共享安装阶段完成后，镜像内的 `svn --version --quiet` 必须成功

#### Scenario: 依赖下载或验证持续失败

- **WHEN** 索引更新、安装或命令验证最终失败
- **THEN** 构建以非零状态退出并保留失败步骤的错误信息
