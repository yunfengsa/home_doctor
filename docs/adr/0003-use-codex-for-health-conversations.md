# 通过 Codex 运行健康对话

应用使用项目 API Key 运行 Codex App Server，以复用线程续聊、流式事件、Skills、MCP 和上下文压缩。主 Agent 按需委派资料整理和医学咨询，医学咨询 Agent 通过专用 MCP 工具调用 Responses API 的 GPT Healthcare，工具与 Codex App Server 共用服务端配置中的同一个项目 API Key。成员、权限、报告和共享健康记录由应用管理，使页面可直接读取成员列表，家人也能在各自的对话里接续同一份共享资料。 [首版规格与接入验证](../specs/family-health-v1.md#healthcare-接入验证)
