# 03 Codex 项目入口与合成验收

Status: resolved

从仓库启动 Codex 主会话或项目内健康子 Agent，完成对话记档、按人查询以及医学咨询。

Blocked by: 01、02

- [x] 项目指引、档案 Skill、子 Agent 和 Healthcare MCP 在同一项目入口衔接。
- [x] 使用两位合成成员检验自动保存、补充和更正、按人计数、新会话读取与有界上下文。
- [x] 真实 Codex 会话能调用 MCP。目标项目 API Key 可用时，核对 Healthcare 实际响应和医学引用。

## Comments

已合并项目入口、档案 Skill、健康子 Agent 和验收脚本。真实 Codex 合成会话自动建立两个档案，查询分别得到 2 次和 1 次。跨会话统计加入 40 条无关记录前为 85,788 个输入 token，加入后为 85,816 个，两次统计结果一致。另核对了 `health` 角色派发、Healthcare 真实成功调用，以及模拟 HTTP 故障时保留档案事实和出处。评审修复后的离线套件通过 26 项，真实合成故障用例在 `5da0311` 通过。
