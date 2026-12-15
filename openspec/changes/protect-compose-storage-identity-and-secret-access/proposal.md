## Why

Ubuntu 重建时，文件桶初始化会用当前目录的访问标识覆盖共享卷中的身份摘要，即使平台仍使用旧身份。Linux 上文件型 Secret 还可能因仅所有者可读而阻断 tool-mcp，改为全员可读又扩大了权限。

## What Changes

- 主 Compose 在迁移成功后初始化文件桶。重复启动保护已登记的身份，缺失摘要时区分新桶和已有桶，保留明确的维护入口。
- Linux 部署预检核对实际录制令牌文件的权限，防止重复初始化破坏已配置的 ACL，提供不轮换密钥的修复步骤。

## Capabilities

### New Capabilities

无。

### Modified Capabilities

- `platform-operations` 增加文件桶身份登记和录制工具令牌的部署保护。

## Impact

涉及主 Compose、MinIO 初始化、凭据准备、部署检查、运维手册与回归测试。保持 file-service 只读摘要和原就绪校验，不改变平台密钥、接口或数据库结构。
