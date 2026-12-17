# 在受信内网共享知识服务的 HTTP 接口

## Why

其他项目需要直接读写同一套 Qdrant 并调用现有两个 Embedding 实例。当前 Qdrant 默认只发布本机 6333，两个模型实例只有各自容器内的 8096。

## What Changes

- 在主 Compose 增加可选的三个原生 HTTP 入口，宿主监听地址可配，允许任意可达来源，无认证。
- 保留本套部署的原始网络、服务名、端口和内部客户端。记录外部调用、关闭和验证方法。

## Capabilities

### New Capabilities

无。

### Modified Capabilities

- `platform-operations` 增加受信内网显式启用的向量与推理服务共享方式。

## Impact

只改部署配置、操作文档和测试。不修改平台授权、数据库或索引逻辑。启用方负责信任边界，内网可达客户端拥有 Qdrant 原生读写及删除权限，可占用推理资源。
