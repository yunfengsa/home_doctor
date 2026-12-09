# 家庭健康对话的记忆与上下文

查阅日期为 2026 年 12 月 4 日。每次健康对话围绕一位家庭成员。两位照护者可以用各自的账号延续对同一位孩子的照护记录，各自的原始对话按独立权限查看。

## 会话状态与按需检索

LangGraph 用按 `thread_id` 保存的检查点恢复单个会话。调用模型时可按 token 预算裁剪消息，原消息仍可留在会话状态里。需要保留较早的谈话脉络时，可以用滚动摘要替换输入里的旧消息。跨会话资料放在 `Store`，按命名空间和键组织，支持过滤和语义检索。命名空间可以用家庭成员标识划定检索范围，实际访问由应用鉴权。[LangGraph 会话与记忆](https://docs.langchain.com/oss/python/langgraph/add-memory) · [LangGraph Store](https://docs.langchain.com/oss/python/langgraph/stores)

OpenAI Responses API 可以由应用自行组装输入，也可以用 `previous_response_id` 续接，或用 Conversations 持久化会话。只传上一轮 ID 能缩小请求体，被续接的历史输入 token 仍计入 API 输入用量。[OpenAI 会话状态](https://developers.openai.com/api/docs/guides/conversation-state?api-mode=responses)

Responses 的 `context_management` 可以在达到阈值时自动压缩。独立的 `/responses/compact` 接收仍能放入模型窗口的上下文，返回供后续请求使用的较短窗口。压缩结果包含不可直接解读的加密项，也可能保留部分原消息。压缩副本用于延续对话。原始对话和共享条目各自存档，查询或更正时回到条目及其来源。[OpenAI 上下文压缩](https://developers.openai.com/api/docs/guides/compaction) · [独立压缩接口](https://developers.openai.com/api/reference/resources/responses/methods/compact)

**医疗配置的支持范围。** OpenAI 明确给出了 `gpt-6.2-astra-healthcare` 的 Responses 调用方式和临床索引搜索用法。独立压缩接口也在 `model` 参数中列出了该配置。自动压缩和 Conversations 有通用文档，这两项在该医疗配置上的支持情况尚无逐项说明。本次核对了文档，未进行 API 调用验证。[OpenAI 医疗配置](https://help.openai.com/en/articles/20001656-healthcare-model-configurations-in-the-openai-api) · [独立压缩接口](https://developers.openai.com/api/reference/resources/responses/methods/compact) · [OpenAI 上下文压缩](https://developers.openai.com/api/docs/guides/compaction)

## 健康记录的时间和来源

HL7 FHIR R5 的 `Observation` 用 `subject` 指明观察所涉的人，用 `effective[x]` 表示观察适用的时间或时段，用 `issued` 表示这版结果何时提供给医疗服务方。`performer` 可以指向为观察值负责的人，包括本人或家属。`derivedFrom` 可以指向推导所用的观察、问卷答复或文档等资料。[FHIR Observation](https://hl7.org/fhir/R5/observation-definitions.html)

FHIR 的 `Provenance` 描述一条记录如何产生或修订。`target` 指向受影响的记录，`agent.who` 和 `agent.type` 标明谁参与及如何参与，`entity.what` 指向所用资料。`occurred[x]` 和 `recorded` 分别记录这项活动的发生时间和记录时间。由此可以分别标明谁报告了孩子的情况、谁或什么系统录入，以及录入依据。记录带有来源，照护者的陈述也仍应注明为其报告。[FHIR Provenance](https://hl7.org/fhir/R5/provenance-definitions.html)

## 对家庭健康对话的最小建议

1. 共享的是结构化健康条目。记录当前成员、明确陈述或测量的内容、单位（如有）、发生时间、记录时间、报告者和来源引用。把照护者陈述标作「照护者报告」，把从体检报告或设备读取的值标出出处。模型推断可以留在当次对话里供确认，缺失的值和时间留待核实。来源可追溯到原消息或报告，查看原文仍由原资料权限决定。[FHIR Observation](https://hl7.org/fhir/R5/observation-definitions.html) · [FHIR Provenance](https://hl7.org/fhir/R5/provenance-definitions.html)
2. 每轮先在服务端核验当前账号对当前成员的访问权限，再在可读范围内按问题、类别和时间检索，只把少量相关条目及其时间、来源带给模型。结束对话时卸载其上下文。新对话可以直接从相关条目开始。切换成员或撤回授权后，按当时可见的资料重建上下文，避免旧摘要带回权限范围外的内容。[LangGraph Store](https://docs.langchain.com/oss/python/langgraph/stores) · [OpenAI 会话状态](https://developers.openai.com/api/docs/guides/conversation-state?api-mode=responses)
3. 让用户能查看来源和更正共享条目。已经更正的值在后续检索中使用新版本，旧版本留作溯源。同一件事出现多个相互矛盾的报告时，保留各自来源和时间，标记待核实。更新后用最新记录重建受影响的摘要。[FHIR Observation 状态](https://hl7.org/fhir/R5/valueset-observation-status.html) · [FHIR Provenance](https://hl7.org/fhir/R5/provenance-definitions.html)
4. 用相同的测试对话比较逐轮 `usage.input_tokens`。送入模型的近期消息、摘要和命中条目合计少于全量历史时，后续输入用量才会下降。总费用还要计入摘要或压缩的用量，以及模型的缓存读写价格。提示缓存可以改变重复输入的计费，缓存命中的前缀仍在上下文里。[OpenAI 会话状态](https://developers.openai.com/api/docs/guides/conversation-state?api-mode=responses) · [独立压缩接口用量](https://developers.openai.com/api/reference/resources/responses/methods/compact) · [OpenAI 提示缓存](https://developers.openai.com/api/docs/guides/prompt-caching) · [OpenAI 价格表](https://developers.openai.com/api/docs/pricing)
