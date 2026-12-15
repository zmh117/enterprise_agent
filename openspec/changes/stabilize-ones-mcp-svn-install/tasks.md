# Tasks

## 1. Subversion 构建依赖

- [x] 1.1 将共享安装阶段切至 HTTPS，启用有限重试和索引缓存，以本机 Compose 实构及 SVN 版本检查验收。
- [x] 1.2 验证复用该阶段的同步、检查和运维镜像，运行相关后端测试及 OpenSpec 严格校验。

## 本机验证（2026-12-15）

- Linux ARM64 原构建在 Debian trixie 主索引下载时多次断连并返回 HTTP 404。改用 HTTPS 后，首次安装层在 135.5 秒内完成。
- `docker compose build` 的 29 个默认构建目标全部通过，另行构建的维护服务 `knowledge-check` 也通过。ONES MCP、知识同步和运维控制器镜像在隔离容器中均返回 SVN 1.14.5。
- 修正知识 MCP 白名单测试遗漏父阶段 COPY 的问题，复用 Runtime 和 Worker 的镜像文件检查逻辑。相关 5 个测试文件共 64 项通过。
