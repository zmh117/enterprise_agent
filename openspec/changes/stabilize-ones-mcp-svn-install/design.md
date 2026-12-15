# Design

## Context

`knowledge-sync` 与 `knowledge-check` 构建 `ones-mcp`，`knowledge-ops-controller` 继承此阶段。应用源码更新会使安装层失效。

## Goals / Non-Goals

修复共享安装步骤，沿用现有基础镜像、包管理器和 SVN 权限边界。

## Decisions

复用 Python Runtime 的 HTTPS 源和 APT 有限重试方式。通过 BuildKit 锁定的缓存挂载复用 Debian 索引，减少只改业务代码时重复下载大索引。安装后执行本地版本检查。

## Risks / Trade-offs

缓存中可能保留旧目录。每次执行安装层都严格检查索引更新，更新异常即停止构建。
