## ADDED Requirements

### Requirement: 按需物化结果向模型交付准确的沙盒路径
Runtime MUST 在文件桥完成受控物化后，将实际 `runtime_file_bridge.relative_path` 随原有公开文件元数据一起交给模型。结构化结果与单一 JSON 文本块 MUST 一致，且不得包含文件正文、绝对路径或传输控制信息。

#### Scenario: 目录候选物化后从模型可见结果直接读取
- **WHEN** 初始清单为空，Agent 从冻结目录选中一个可读版本，文件桥成功物化，SDK 优先使用结构化结果
- **THEN** 模型从该结果取得带实际后缀的 `inputs/` 相对路径，可以直接用 Read 读取本次授权内容
- **AND** 重复物化同一版本返回相同路径和句柄，不重复占用输入名额

#### Scenario: 未完成安全物化
- **WHEN** 远端拒绝请求或传输完整性校验失败
- **THEN** 工具返回安全错误，不得提供物化成功标识或可读路径
