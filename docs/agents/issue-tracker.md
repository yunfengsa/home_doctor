# 本地任务追踪

每项功能的任务放在 `.scratch/<feature>/`。发布新规格时使用 `.scratch/<feature>/spec.md`。已有规格可以直接引用。 [家庭健康助手首版规格](../specs/family-health-v1.md)

## 任务文件

- 每张任务使用一个 `.scratch/<feature>/issues/<NN>-<slug>.md` 文件，从 `01` 开始按依赖顺序编号。
- 用 `Blocked by:` 记录依赖，用 `Status:` 记录状态。 [分诊标签](triage-labels.md)
- 读取任务时按引用的路径定位。只有编号时，在当前功能的任务目录内查找。
- 把后续讨论追加到 `## Comments`。

## Wayfinder

- 决策图存为 `.scratch/<effort>/map.md`。决策任务逐项存入 `issues/`，用 `Type:` 标明 `research`、`prototype`、`grilling` 或 `task`。
- 按编号选择首个尚未领取且依赖均已 `resolved` 的决策任务，开始前保存 `Status: claimed`。
- 完成后把结论追加到 `## Answer`，保存 `Status: resolved`，并在决策图的 `## Decisions so far` 添加摘要和链接。
