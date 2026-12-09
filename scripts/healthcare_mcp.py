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
HEALTHCARE_MODEL = "gpt-6.2-astra-healthcare"
HEALTHCARE_MODEL_PATTERN = re.compile(rf"{re.escape(HEALTHCARE_MODEL)}(?:-[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}})?")
REQUEST_TIMEOUT_SECONDS = 90
RESPONSE_STATUSES = {"completed", "failed", "in_progress", "incomplete", "queued", "cancelled"}
SEARCH_STATUSES = {"in_progress", "searching", "completed", "failed", "incomplete"}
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


class ConsultationResult(BaseModel):
    status: Literal["ok", "unavailable"]
    answer: str | None = None
    citations: list[Citation] = Field(default_factory=list)
    model: str | None = None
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
    payload = {
        "model": HEALTHCARE_MODEL,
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
        return _invalid_response(request_id)
    else:
        return _read_response(response, request_id)

    return ConsultationResult(
        status="unavailable",
        reason="upstream_error",
        message="Healthcare 医学咨询暂不可用。上游请求失败。",
        request_id=request_id,
    )


def _invalid_response(request_id: str | None) -> ConsultationResult:
    return ConsultationResult(
        status="unavailable",
        reason="invalid_response",
        message="Healthcare 医学咨询暂不可用。上游返回的响应格式有误。",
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


def _read_response(response: object, request_id: str | None) -> ConsultationResult:
    result = _invalid_response(request_id)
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
        or not HEALTHCARE_MODEL_PATTERN.fullmatch(result.model)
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
