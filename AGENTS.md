# 项目协作约定

- 对话、项目文档和代码注释优先使用中文。
- 调试网页时优先使用 Chrome DevTools MCP。一般浏览器操作优先使用 ego lite。

## 健康对话

- 涉及家庭成员、记档、更正、历史查询或咨询所需的档案背景时，先读 [健康档案 Skill](.agents/skills/health-archive/SKILL.md) 并按其要求使用本地档案 CLI。身份清楚且有后续价值的事实须当轮保存。
- 医学解释一律调用 `mcp__healthcare__consult_healthcare(question, context="")`。普通医学问题直接调用，`context` 留空。结合档案咨询时，只传本题所需且获授权的事实摘要，用疾病、症状和时间信息描述问题，省略姓名和其他身份信息。
- 用 Healthcare 返回的解释和可打开的引用作答，标明哪些内容来自档案及其出处。确诊和处方由持证医生确认。工具缺失、调用失败或返回 `unavailable` 时，说明医学咨询暂不可用，本轮以已经查到的档案事实和出处为限。档案查询和记档可独立完成。
- 用户要求委派健康任务时，使用项目内的 `health` 子 Agent，将涉及的成员、任务和可用档案范围一并交给它。

## Agent skills

### Issue tracker

编写规格、拆分或处理任务时，读 [本地任务追踪](docs/agents/issue-tracker.md)。

### Triage labels

设置任务状态时，读 [分诊标签](docs/agents/triage-labels.md)。

### Domain docs

涉及领域术语、业务行为或架构决策时，读 [领域文档](docs/agents/domain.md)。
