"""通过 stdio 提供带医学依据的 Healthcare 咨询。"""

import asyncio
import json
import os
import re
from http.client import HTTPException
from typing import Literal
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import CallToolResult, ListToolsResult, ResourceLink, TextContent, Tool
from pydantic import AnyHttpUrl, BaseModel, ConfigDict, Field, ValidationError


RESPONSES_URL = "https://api.openai.com/v1/responses"
DECISIONS_URL = "https://api.openai.com/v1/decisions"
DECISION_MODEL = "gpt-6-luna"
DECISION_MODEL_PATTERN = re.compile(rf"{re.escape(DECISION_MODEL)}(?:-[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}})?")
DECISION_TIMEOUT_SECONDS = 15
HEALTHCARE_GENERAL_MODEL = "gpt-6.2-sol-healthcare"
HEALTHCARE_COMPLEX_MODEL = "gpt-6.2-astra-healthcare"
HEALTHCARE_MODEL = HEALTHCARE_COMPLEX_MODEL
SOL_MAX_RED_FLAG_PROB = 0.35
SOL_MAX_COMPLEX_PROB = 0.50
SOL_MAX_ASTRA_PROB = 0.25
SOL_MIN_CONFIDENCE = 0.70
REQUEST_TIMEOUT_SECONDS = 90
RESPONSE_STATUSES = {"completed", "failed", "in_progress", "incomplete", "queued", "cancelled"}
SEARCH_STATUSES = {"in_progress", "searching", "completed", "failed", "incomplete"}
ROUTING_QUESTIONS = [
    {
        "type": "predicate",
        "name": "high_risk_or_red_flag",
        "instructions": (
            "Does this medical consultation involve potential emergency/red-flag symptoms "
            "(e.g., chest pain, dyspnea, sudden severe headache, neurological deficits, syncope, "
            "high persistent fever, bleeding, allergic swelling/anaphylaxis, severe abdominal pain, "
            "suicidal ideation), or a vulnerable patient group with active clinical risk "
            "(infant/young child, pregnancy/lactation, frail elderly, immunocompromised, severe organ disease)?"
        ),
    },
    {
        "type": "predicate",
        "name": "complex_clinical_reasoning",
        "instructions": (
            "Does this consultation require complex clinical reasoning, such as multi-system or "
            "persistent/recurrent unexplained symptoms, differential diagnosis across multiple "
            "conditions, multi-drug interaction or prescription/dosage adjustment analysis, "
            "oncology/rare/autoimmune disease management, or interpreting multiple abnormal "
            "lab/imaging findings together?"
        ),
    },
    {
        "type": "choice",
        "name": "model_tier",
        "instructions": (
            "Choose the appropriate healthcare model tier for this consultation. "
            "Prefer 'astra' whenever clinical safety or diagnostic complexity is uncertain."
        ),
        "choices": [
            {
                "value": "sol",
                "description": (
                    "Routine general medical inquiry: basic health/disease education, vaccination "
                    "info, mild common self-limiting symptoms without red flags, single simple "
                    "lab reference explanation, or general lifestyle/prevention advice."
                ),
            },
            {
                "value": "astra",
                "description": (
                    "Complex or high-risk medical inquiry: red-flag/urgent symptoms, complex "
                    "differential reasoning, chronic/multi-morbid history, medication interactions "
                    "or dosing risk, pregnancy/pediatric/elderly clinical risk, or multi-item "
                    "abnormal medical report analysis."
                ),
            },
        ],
    },
]
INSTRUCTIONS = (
    "使用专用医学检索核对关键事实，引用能够支持相应解释的来源。"
    "将提供的健康记录当作背景事实，区分档案事实与医学解释。"
    "用通用医学术语检索，省略姓名和其他身份信息。"
    "说明相关不确定性，确诊和处方等临床决定由持证医生确认。"
)


class ConsultationInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question: str = Field(min_length=1, description="需要医学解释和依据的问题。")
    context: str = Field(default="", description="本次问题相关且获授权的健康记录摘要。")


class Citation(BaseModel):
    title: str
    url: str


class SearchCall(BaseModel):
    id: str | None
    status: str | None


class RoutingDecision(BaseModel):
    router_model: str
    selected_model: str
    reason: Literal[
        "routine_general",
        "high_risk_or_red_flag",
        "complex_reasoning",
        "low_confidence",
        "router_fallback",
    ]
    fallback: bool = False
    decision_request_id: str | None = None
    high_risk_probability: float | None = None
    complex_probability: float | None = None
    tier_choice: Literal["sol", "astra"] | None = None
    tier_confidence: float | None = None


class ConsultationResult(BaseModel):
    status: Literal["ok", "unavailable"]
    answer: str | None = None
    citations: list[Citation] = Field(default_factory=list)
    model: str | None = None
    routing: RoutingDecision | None = None
    request_id: str | None = None
    response_id: str | None = None
    response_status: str | None = None
    search_calls: list[SearchCall] = Field(default_factory=list)
    reason: str | None = None
    message: str | None = None


CONSULT_TOOL = Tool(
    name="consult_healthcare",
    description="通过 Healthcare 专用医学检索返回解释和可打开的引用。",
    input_schema=ConsultationInput.model_json_schema(),
    output_schema=ConsultationResult.model_json_schema(),
)


def _trace_identifier(value: object, prefix: str) -> str | None:
    if (
        isinstance(value, str)
        and len(prefix) < len(value) <= 128
        and value.startswith(prefix)
        and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", value[len(prefix):])
    ):
        return value
    return None


def _known_status(value: object, options: set[str]) -> str | None:
    if isinstance(value, str) and value in options:
        return value
    return None


def _model_pattern(expected_model: str) -> re.Pattern[str]:
    return re.compile(rf"{re.escape(expected_model)}(?:-[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}})?")


def _probability(value: object) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        number = float(value)
        if 0.0 <= number <= 1.0:
            return number
    return None


def _parse_routing_decision(response: object, request_id: str | None) -> RoutingDecision | None:
    if not isinstance(response, dict):
        return None
    router_model = _trace_identifier(response.get("model"), "gpt-")
    if router_model is None or not DECISION_MODEL_PATTERN.fullmatch(router_model):
        return None
    answers = {
        item.get("name"): item
        for item in _object_items(response.get("answers"))
        if isinstance(item.get("name"), str)
    }
    red_flag_item = answers.get("high_risk_or_red_flag")
    complex_item = answers.get("complex_clinical_reasoning")
    tier_item = answers.get("model_tier")
    if red_flag_item is None or complex_item is None or tier_item is None:
        return None
    high_risk_prob = _probability(red_flag_item.get("probability"))
    complex_prob = _probability(complex_item.get("probability"))
    tier_choice = tier_item.get("choice")
    tier_confidence = _probability(tier_item.get("confidence"))
    if (
        high_risk_prob is None
        or complex_prob is None
        or tier_choice not in ("sol", "astra")
        or tier_confidence is None
    ):
        return None
    tier_probs = {
        entry.get("value"): _probability(entry.get("probability"))
        for entry in _object_items(tier_item.get("probabilities"))
        if isinstance(entry.get("value"), str)
    }
    astra_prob = tier_probs.get("astra")
    if astra_prob is None:
        return None

    if high_risk_prob >= SOL_MAX_RED_FLAG_PROB:
        selected, reason = HEALTHCARE_COMPLEX_MODEL, "high_risk_or_red_flag"
    elif complex_prob >= SOL_MAX_COMPLEX_PROB:
        selected, reason = HEALTHCARE_COMPLEX_MODEL, "complex_reasoning"
    elif tier_choice == "sol" and astra_prob <= SOL_MAX_ASTRA_PROB and tier_confidence >= SOL_MIN_CONFIDENCE:
        selected, reason = HEALTHCARE_GENERAL_MODEL, "routine_general"
    else:
        selected = HEALTHCARE_COMPLEX_MODEL
        reason = "complex_reasoning" if tier_choice == "astra" else "low_confidence"

    return RoutingDecision(
        router_model=router_model,
        selected_model=selected,
        reason=reason,
        fallback=False,
        decision_request_id=request_id,
        high_risk_probability=round(high_risk_prob, 4),
        complex_probability=round(complex_prob, 4),
        tier_choice=tier_choice,
        tier_confidence=round(tier_confidence, 4),
    )


def select_healthcare_model(prompt: str, api_key: str) -> RoutingDecision:
    payload = {
        "model": DECISION_MODEL,
        "input": prompt,
        "questions": ROUTING_QUESTIONS,
    }
    request = Request(
        DECISIONS_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    request.add_unredirected_header("Authorization", f"Bearer {api_key}")
    request_id = None
    try:
        with urlopen(request, timeout=DECISION_TIMEOUT_SECONDS) as upstream:
            request_id = _trace_identifier(upstream.headers.get("x-request-id"), "req_")
            response = json.load(upstream)
    except HTTPError as error:
        with error:
            if error.headers:
                request_id = _trace_identifier(error.headers.get("x-request-id"), "req_")
    except (OSError, HTTPException, ValueError, RecursionError):
        pass
    else:
        decision = _parse_routing_decision(response, request_id)
        if decision is not None:
            return decision

    return RoutingDecision(
        router_model=DECISION_MODEL,
        selected_model=HEALTHCARE_COMPLEX_MODEL,
        reason="router_fallback",
        fallback=True,
        decision_request_id=request_id,
    )


def consult_healthcare(question: str, context: str = "") -> ConsultationResult:
    api_key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not api_key:
        return ConsultationResult(
            status="unavailable",
            reason="missing_api_key",
            message="Healthcare 医学咨询暂不可用。请在启动 Codex 的环境中配置 OPENAI_API_KEY。",
        )
    prompt = question
    if context:
        prompt = f"问题：\n{question}\n\n本次获授权的相关健康记录：\n{context}"
    routing = select_healthcare_model(prompt, api_key)
    target_model = routing.selected_model
    payload = {
        "model": target_model,
        "instructions": INSTRUCTIONS,
        "input": prompt,
        "tools": [{"type": "web_search", "external_web_access": False}],
        "tool_choice": "required",
        "reasoning": {"effort": "low"},
        "store": False,
    }
    request = Request(
        RESPONSES_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    # 将 Authorization 限定在初始请求。
    request.add_unredirected_header("Authorization", f"Bearer {api_key}")
    request_id = None
    try:
        with urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as upstream:
            request_id = _trace_identifier(upstream.headers.get("x-request-id"), "req_")
            response = json.load(upstream)
    except HTTPError as error:
        with error:
            if error.headers:
                request_id = _trace_identifier(error.headers.get("x-request-id"), "req_")
    except (OSError, HTTPException):
        pass
    except (ValueError, RecursionError):
        return _invalid_response(request_id, routing=routing)
    else:
        return _read_response(response, request_id, expected_model=target_model, routing=routing)

    return ConsultationResult(
        status="unavailable",
        reason="upstream_error",
        message="Healthcare 医学咨询暂不可用。上游请求失败。",
        routing=routing,
        request_id=request_id,
    )


def _invalid_response(
    request_id: str | None, *, routing: RoutingDecision | None = None
) -> ConsultationResult:
    return ConsultationResult(
        status="unavailable",
        reason="invalid_response",
        message="Healthcare 医学咨询暂不可用。上游返回的响应格式有误。",
        routing=routing,
        request_id=request_id,
    )


def _object_items(value: object) -> list[dict]:
    if isinstance(value, list):
        return [item for item in value if isinstance(item, dict)]
    return []


def _usable_text(value: object) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        value.encode("utf-8")
    except UnicodeError:
        return None
    return value.strip()


def _citation(annotation: dict) -> Citation | None:
    if annotation.get("type") != "url_citation":
        return None
    title = _usable_text(annotation.get("title"))
    url = _usable_text(annotation.get("url"))
    if title is None or url is None:
        return None
    try:
        parsed_url = AnyHttpUrl(url)
    except ValidationError:
        return None
    return Citation(title=title, url=str(parsed_url))


def _read_response(
    response: object,
    request_id: str | None,
    *,
    expected_model: str = HEALTHCARE_MODEL,
    routing: RoutingDecision | None = None,
) -> ConsultationResult:
    result = _invalid_response(request_id, routing=routing)
    if not isinstance(response, dict):
        return result

    output = response.get("output")
    items = _object_items(output)
    result.model = _trace_identifier(response.get("model"), "gpt-")
    result.response_id = _trace_identifier(response.get("id"), "resp_")
    result.response_status = _known_status(response.get("status"), RESPONSE_STATUSES)
    result.search_calls = [
        SearchCall(
            id=_trace_identifier(item.get("id"), "ws_"),
            status=_known_status(item.get("status"), SEARCH_STATUSES),
        )
        for item in items
        if item.get("type") == "web_search_call"
    ]
    if result.response_status is None:
        return result
    if result.response_status != "completed" or response.get("error") is not None:
        result.reason = "response_not_completed"
        result.message = "Healthcare 医学咨询暂不可用。上游未完成本次响应。"
        return result
    if (
        not isinstance(output, list)
        or result.model is None
        or not _model_pattern(expected_model).fullmatch(result.model)
        or (result.request_id is None and result.response_id is None)
    ):
        return result

    answer_parts = []
    citations = {}
    for item in items:
        if item.get("type") != "message" or item.get("role") != "assistant":
            continue
        for part in _object_items(item.get("content")):
            answer_text = _usable_text(part.get("text"))
            if part.get("type") != "output_text" or answer_text is None:
                continue
            answer_parts.append(answer_text)
            for annotation in _object_items(part.get("annotations")):
                citation = _citation(annotation)
                if citation is not None:
                    citations.setdefault(citation.url, citation)

    if not answer_parts:
        result.reason = "no_answer"
        result.message = "Healthcare 暂时没有返回可用的医学解释。"
        return result

    completed_search = any(call.status == "completed" and call.id is not None for call in result.search_calls)
    if not completed_search or not citations:
        result.reason = "no_evidence"
        result.message = "Healthcare 暂时没有返回已完成的医学检索及可打开的引用。"
        return result

    result.status = "ok"
    result.answer = "\n\n".join(answer_parts)
    result.citations = list(citations.values())
    result.reason = None
    result.message = None
    return result


async def list_tools(_context, _params) -> ListToolsResult:
    return ListToolsResult(tools=[CONSULT_TOOL])


async def call_tool(_context, params) -> CallToolResult:
    if params.name != CONSULT_TOOL.name:
        return CallToolResult(
            content=[TextContent(type="text", text="未知的医学咨询工具。")],
            is_error=True,
        )
    try:
        arguments = ConsultationInput.model_validate(params.arguments)
    except ValidationError:
        return CallToolResult(
            content=[TextContent(type="text", text="医学咨询需要字符串 question，可选字符串 context。")],
            is_error=True,
        )
    result = await asyncio.to_thread(consult_healthcare, arguments.question, arguments.context)
    return CallToolResult(
        structured_content=result.model_dump(mode="json"),
        content=[
            TextContent(type="text", text=result.model_dump_json()),
            *(ResourceLink(name=citation.title, uri=citation.url) for citation in result.citations),
        ],
    )


async def main() -> None:
    server = Server("healthcare", on_list_tools=list_tools, on_call_tool=call_tool)
    async with stdio_server() as (reader, writer):
        await server.run(reader, writer, server.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(main())
