# Proposal

## Why

本地 ARM64 构建在下载 Debian trixie 主索引时通过 HTTP 多次断连，最终返回 404。安装 Subversion 前，`ones-mcp` 和复用该阶段的知识同步、运维镜像均会中断。

## What Changes

- 通过 Debian 官方 HTTPS 源更新索引并安装 Subversion，对临时网络故障进行有限重试。
- 在构建时检查 SVN 命令可用性，下载或校验失败时保留明确错误。

## Capabilities

### Modified Capabilities

- `platform-operations` 约束知识同步所用 Subversion 的镜像安装和验证。

## Impact

修改 `backend/Dockerfile` 的 `ones-mcp` 阶段。通过现有 Compose 入口重新构建。
