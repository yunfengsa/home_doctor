---
name: health-archive
description: 在家庭健康对话中识别和切换当前成员，自动保存有后续价值的事实，补充或更正原事件，按人和时间统计或查找记录，并为医学咨询提取必要背景。
---

# 健康档案

## 确认成员

- 以用户明确指明的人作为当前成员。「聊聊妈妈」切换当前成员；「我」指提问者本人，即使当前成员是其他人。新会话从这次对话确认身份。
- 沿用已知成员名。需要核对时运行 `python3 scripts/health_archive.py members` 查看名称。明确是新成员时用稳定的称呼建档。一个称呼可能对应多位成员时，先问清所指再读写。

## 当轮记档

用户提供身份清楚、有后续价值的事实时，同一轮调用 `remember` 保存，即使没有说「记一下」。可记录过敏、用药变化、持续或反复的症状、有日期的检查结果和医生已给出的诊断。遵从用户明确提出的记档范围。只存已提供的事实，保留自述、家人代述或报告等实际来源。

- 首次写入时提供 `member`、`kind`、`fact`、`source`。沿用既有类型，统一用「头痛」归档头痛和头疼。发生日期可确认时传 `date`，格式为 `YYYY-MM-DD`。确认开始时刻时再传本地 `time`，格式为 `HH:MM`。只知道「早上」等时段时，将原话记入事实。
- 补述同一次发作时带上原 `event_id`。可用前次写入返回的编号，或按成员、类型和日期查找。持续到次日仍是原发作。用补述当天的 `date` 保存次日发生的情况，发作沿用原开始日期。
- 同一天明确发生了另一次独立发作时，传 `distinct: true`，并为这次写入生成一个 `write_id`。可用 `python3 -c 'import uuid; print(uuid.uuid4().hex)'` 生成。重试沿用原编号及写入内容。已成功记档的同一次发作有补述时，使用原 `event_id`。
- 用户明确更正时，传原 `event_id`、`replace: true` 和 `previous_fact`。将查询返回的待更正事实对象原样填入 `previous_fact`，包括 `fact`、`source` 和 `date`，另传更正后的 `fact` 和新出处 `source`。其他现行事实保留各自的出处和日期。明确更正发作的开始日期或时刻时才传新的 `date` 或 `time`。
- 用户确认某条待核对记录属于已经确认的同一次发作时，调用 `merge`，传同一成员的 `member`、`kind`、已确认的 `event_id` 和待核对的 `merge_event_id`。归并后沿用已确认事件的编号，原有事实的出处和日期随记录保留。
- 归属不明、有冲突的描述或更正目标有多种可能时，先确认具体成员、事实或事件。仅无法区分是否属于独立发作时，用 `pending: true` 记录待核对描述，按待核对项汇报。
- 根据 CLI 成功返回的成员、事件和操作，简述本轮保存或更正了什么。遇到 CLI 错误时说明当前状态，定位后再写。

```sh
python3 scripts/health_archive.py remember <<'JSON'
{"member":"合成甲","kind":"头痛","fact":"早上 8 点开始头痛","source":"本人自述","date":"2026-03-06","time":"08:00"}
JSON
```

## 按需查询

档案只通过 CLI 读写。查询前确定所涉成员、类型和日期范围，使用 `query` 的 JSON 结果作答。普通医学知识题直接咨询 Healthcare。

- 次数用 `mode: "count"`，回答返回的 `count`、覆盖范围、相关出处与 `pending_count`。`start` 和 `end` 是含边界的发生日期；省略时覆盖该成员该类型的所有已记事件，`data_range` 表示可确认日期的范围。有时间限制且 `undated_count` 非零时，说明这些日期不详的记录无法归入所问区间。待核对项单列。
- 最近一次用 `mode: "latest"`，按发生日期和已知开始时刻查找日期明确且已确认的记录。同日时序有歧义时，`record` 为空，可查看 `candidates` 和候选总数 `candidate_count`，如实说明范围和不确定性。
- 查历史细节或定位补述与更正，用 `mode: "list"` 并按需设置日期、`keyword` 和小的 `limit`。在新会话中不知道记录类型时，省略 `kind` 并提供相关 `keyword`，在当前成员内最多返回十条匹配记录。
- 日常答复和咨询使用现行 `facts`。需要查看更正或归并出处时，在指定 `kind` 的 `list` 或 `latest` 查询中传 `include_history: true`。成员找不到时先核对称呼。

```sh
python3 scripts/health_archive.py query <<'JSON'
{"member":"合成甲","kind":"头痛","mode":"count"}
JSON
```
