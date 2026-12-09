# 02 Healthcare 医学咨询 MCP

Status: resolved

从项目启动本地 Healthcare MCP。它用已有项目 API Key 调 Responses API，并带回可核对的解释和引用。

Blocked by: 无

- [x] 通过 MCP 的 stdio 接口列出并调用医学查询工具。
- [x] 使用 GPT Healthcare 和专用医学检索，输出保留医学依据以及请求追踪信息。
- [x] 凭据缺失和上游失败都给出可显示的不可用状态。通过模拟上游验证成功和失败行为。

## Comments

已合并 Healthcare MCP 与证据校验。10 项离线 MCP 测试通过。用项目 API Key 在真实 Codex 中调用 `gpt-6.2-astra-healthcare`，核对了响应标识、完成的医学检索和引用。
