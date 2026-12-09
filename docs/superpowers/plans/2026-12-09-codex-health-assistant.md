# Codex 健康助手实现计划

> 本计划按 implement-spec 的本地任务和工作树执行。每张任务按 TDD 验证后提交。

**目标** 在 Codex 会话里维护多人档案，提供本地统计和有依据的医学查询。

**架构** 项目指引加载档案 Skill。Python 脚本在本机读写一份 Git 忽略的 Markdown，Healthcare MCP 独立调用 Responses API。Codex 负责会话与按需加载。

**技术栈** Python、uv、MCP Python SDK、OpenAI API、unittest、Codex CLI。

**规格** [轻量首版规格](../../../.scratch/codex-health-assistant/spec.md)

## 全局约束

- 本地验证只用合成健康资料。项目密钥从运行环境读取。
- 从同一 Codex 入口使用两位合成成员验收。查询脚本和 MCP 作为用户可见工具边界分别验证。
- 以一份 Markdown 保存健康记录。按成员、来源和可区分发作维护记录。
- 医学解释经过专用 Healthcare MCP，并带回可核对的来源。

## 01 本地档案和查询

- 新建 `scripts/health_archive.py` 与 `tests/test_health_archive.py`。运行只依赖 Python 标准库。默认档案位于仓库的 `private/health-records.md`。
- CLI 接受全局 `--archive` 测试路径。子命令 `members` 输出成员目录。`remember` 从标准输入接收对象，核心字段为 `member`、`kind`、`fact`、`source`、可选 `date`、`event_id`、`pending`、`replace`、`distinct`。`query` 从标准输入接收 `member`、`kind`、`mode`，可选 `start`、`end`、`limit` 与 `keyword`。`mode` 支持 `count`、`latest`、`list`。输出采用 JSON。
- [x] 先写 CLI 黑盒测试，用同一成员同一天的两次发作和一次补充验证 count 为 2。

```python
self.assertEqual(self.query(member="合成甲", kind="头痛", mode="count")["count"], 2)
```

- [x] 运行 `python3 -m unittest discover -s tests -p test_health_archive.py` 确认测试在缺少 CLI 时失败。
- [x] 实现成员解析、事件编号和日期筛选。写入阶段用同目录临时文件替换，并序列化并发修改。
- [x] 验证显式更正、重复归并、待核对计数及不同成员隔离。用实际 CLI 输出验证统计返回有界。
- [x] 通过测试后提交档案实现。

## 02 Healthcare MCP

- 新建 `scripts/healthcare_mcp.py`、`pyproject.toml`、依赖锁和 `tests/test_healthcare_mcp.py`。用项目 `.codex/config.toml` 配置 `healthcare` MCP 的 stdio 启动。
- MCP 暴露一个 `consult_healthcare` 工具。参数为 `question` 与可选 `context`，返回 `status`、解释、引用、模型、响应及请求标识和检索状态。
- [x] 先写通过 MCP 调工具的测试，测试上游用替代传输。明确检查送往 Responses 的固定 Healthcare 模型与专用检索选项。

```python
self.assertEqual(result.structuredContent["model"], "gpt-6.2-astra-healthcare")
self.assertEqual(result.structuredContent["citations"][0]["url"], expected_url)
```

- [x] 运行 `uv run python -m unittest discover -s tests -p test_healthcare_mcp.py` 观察失败。
- [x] 用官方 MCP SDK 实现 stdio 工具，并发起模型指定的 Responses 请求。提取引用与检索证据，保持 stdout 仅用于协议。
- [x] 验证缺密钥、上游失败以及缺少可用解释时的工具返回。为将来实测保留安全的请求标识。
- [x] 通过测试后提交 MCP 实现、配置和锁文件。

## 03 Codex 会话入口

- 修改根 `AGENTS.md` 的健康入口指引。建立项目档案 Skill、项目健康子 Agent 和使用说明。验收资产集中在 `tests/`。
- [x] 先用真实 Codex 会话准备一条合成档案验收对话。目标是同时记录两人、归并补述，并让新的对话统计合成甲的两次头痛。
- [x] 在入口指引和 Skill 中写入确认过的自动记档、按需查询、Healthcare 路由和医学回复规则。
- [x] 验证项目 Skill 与 MCP 能加载。在认可的独立临时仓库使用 Codex 执行合成查询，对比加入无关档案前后的工具输出及 token。
- [x] 配置目标项目 API Key 后，在同一入口发出一条合成医学问题，核对 MCP 的真实模型、响应 ID 与引用。
- [x] 提交入口、使用说明和验收结果。将需外部凭据的证据与离线证据分别记录。
