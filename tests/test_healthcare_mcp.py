import io
import json
import runpy
import sys
import tempfile
import unittest
from copy import deepcopy
from email.message import Message
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from mcp import Client, StdioServerParameters, stdio_client
from mcp.types import ResourceLink


ROOT = Path(__file__).resolve().parents[1]
SERVER = ROOT / "scripts" / "healthcare_mcp.py"
TEST_KEY = "synthetic-api-key"
QUESTION = "如何理解合成案例甲的头痛记录？"
CONTEXT = "合成档案记录：10 月报告两次头痛。"
ANSWER = "这是合成回复，用于验证医学解释的返回。"
SOURCE_TITLE = "合成医学来源"
SOURCE_URL = "https://example.org/clinical-evidence"
RESPONSE_MODEL = "gpt-6.2-astra-healthcare-2026-12-01"
REQUEST_ID = "req_synthetic"
RESPONSE_ID = "resp_synthetic"
PRIVATE_ERROR = f"private upstream detail: {TEST_KEY}, {QUESTION}, {CONTEXT}"

SUCCESS_RESPONSE = {
    "id": RESPONSE_ID,
    "model": RESPONSE_MODEL,
    "status": "completed",
    "output": [
        {
            "type": "web_search_call",
            "id": "ws_synthetic",
            "status": "completed",
            "action": {"type": "search", "query": CONTEXT},
        },
        {
            "type": "message",
            "role": "assistant",
            "status": "completed",
            "content": [
                {
                    "type": "output_text",
                    "text": ANSWER,
                    "annotations": [
                        {
                            "type": "url_citation",
                            "title": SOURCE_TITLE,
                            "url": SOURCE_URL,
                            "start_index": 0,
                            "end_index": len(ANSWER),
                        },
                    ],
                },
            ],
        },
    ],
}


class HealthcareMcpTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.request_log = directory / "request.json"

    def stub_server(self, case="success", api_key=TEST_KEY):
        return StdioServerParameters(
            command=sys.executable,
            args=[__file__, "--stub-upstream", str(self.request_log), case],
            cwd=ROOT,
            env={"OPENAI_API_KEY": api_key} if api_key is not None else None,
        )

    async def test_consultation_provides_healthcare_answer_and_traceable_sources(self):
        async with Client(self.stub_server(), read_timeout_seconds=10) as client:
            listing = await client.list_tools()
            self.assertEqual([tool.name for tool in listing.tools], ["consult_healthcare"])
            self.assertEqual(listing.tools[0].input_schema["required"], ["question"])
            result = await client.call_tool(
                "consult_healthcare", {"question": QUESTION, "context": CONTEXT}
            )

        request = json.loads(self.request_log.read_text(encoding="utf-8"))
        self.assertEqual(request["url"], "https://api.openai.com/v1/responses")
        self.assertEqual(request["method"], "POST")
        self.assertTrue(request["authorized"])
        payload = request["payload"]
        self.assertEqual(payload["model"], "gpt-6.2-astra-healthcare")
        self.assertEqual(payload["tools"], [{"type": "web_search", "external_web_access": False}])
        self.assertEqual(payload["tool_choice"], "required")
        self.assertIs(payload["store"], False)
        request_input = json.dumps(payload["input"], ensure_ascii=False)
        self.assertIn(QUESTION, request_input)
        self.assertIn(CONTEXT, request_input)

        self.assertFalse(result.is_error)
        data = result.structured_content
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["answer"], ANSWER)
        self.assertEqual(data["citations"], [{"title": SOURCE_TITLE, "url": SOURCE_URL}])
        links = [
            (block.name, block.uri) for block in result.content if isinstance(block, ResourceLink)
        ]
        self.assertEqual(links, [(SOURCE_TITLE, SOURCE_URL)])
        self.assertEqual(data["model"], RESPONSE_MODEL)
        self.assertEqual(data["request_id"], REQUEST_ID)
        self.assertEqual(data["response_id"], RESPONSE_ID)
        self.assertEqual(data["response_status"], "completed")
        self.assertEqual(data["search_calls"], [{"id": "ws_synthetic", "status": "completed"}])
        self.assertNotIn(CONTEXT, result.model_dump_json())

    async def test_missing_api_key_keeps_tool_available_without_contacting_upstream(self):
        server = self.stub_server(api_key=None)
        async with Client(server, mode="legacy", read_timeout_seconds=10) as client:
            result = await client.call_tool("consult_healthcare", {"question": QUESTION})

        self.assertFalse(self.request_log.exists())
        self.assertFalse(result.is_error)
        data = result.structured_content
        self.assertEqual(data["status"], "unavailable")
        self.assertEqual(data["reason"], "missing_api_key")
        self.assertIn("OPENAI_API_KEY", data["message"])
        self.assertIsNone(data["model"])

    async def test_upstream_http_failure_returns_status_and_safe_request_id(self):
        with tempfile.TemporaryFile(mode="w+") as stderr:
            transport = stdio_client(self.stub_server("http_error"), errlog=stderr)
            async with Client(transport, read_timeout_seconds=10) as client:
                result = await client.call_tool(
                    "consult_healthcare", {"question": QUESTION, "context": CONTEXT}
                )
            stderr.seek(0)
            visible = result.model_dump_json() + stderr.read()

        self.assertFalse(result.is_error)
        data = result.structured_content
        self.assertEqual(data["status"], "unavailable")
        self.assertEqual(data["reason"], "upstream_error")
        self.assertEqual(data["request_id"], REQUEST_ID)
        self.assertIsNone(data["answer"])
        for private_value in (TEST_KEY, QUESTION, CONTEXT, "x-private-debug"):
            self.assertNotIn(private_value, visible)

    async def test_no_usable_healthcare_answer_preserves_trace(self):
        async with Client(self.stub_server("no_answer"), read_timeout_seconds=10) as client:
            result = await client.call_tool("consult_healthcare", {"question": QUESTION})

        self.assertFalse(result.is_error)
        data = result.structured_content
        self.assertEqual(data["status"], "unavailable")
        self.assertEqual(data["reason"], "no_answer")
        self.assertIsNone(data["answer"])
        self.assertEqual(data["model"], RESPONSE_MODEL)
        self.assertEqual(data["response_id"], RESPONSE_ID)
        self.assertEqual(data["request_id"], REQUEST_ID)
        self.assertEqual(data["search_calls"], [{"id": "ws_synthetic", "status": "completed"}])
        self.assertNotIn(PRIVATE_ERROR, result.model_dump_json())

    async def test_incomplete_response_returns_status_without_partial_answer(self):
        async with Client(self.stub_server("incomplete"), read_timeout_seconds=10) as client:
            result = await client.call_tool("consult_healthcare", {"question": QUESTION})

        self.assertFalse(result.is_error)
        data = result.structured_content
        self.assertEqual(data["status"], "unavailable")
        self.assertEqual(data["reason"], "response_not_completed")
        self.assertEqual(data["response_status"], "incomplete")
        self.assertEqual(data["response_id"], RESPONSE_ID)
        self.assertIsNone(data["answer"])
        self.assertEqual(data["citations"], [])

    async def test_connection_failure_returns_unavailable_status(self):
        async with Client(self.stub_server("network_error"), read_timeout_seconds=10) as client:
            result = await client.call_tool("consult_healthcare", {"question": QUESTION})

        self.assertFalse(result.is_error)
        data = result.structured_content
        self.assertEqual(data["status"], "unavailable")
        self.assertEqual(data["reason"], "upstream_error")
        self.assertIsNone(data["request_id"])
        self.assertNotIn(PRIVATE_ERROR, result.model_dump_json())

    async def test_invalid_upstream_payload_returns_safe_unavailable_status(self):
        for case in ("invalid_json", "invalid_output"):
            with self.subTest(case=case), tempfile.TemporaryFile(mode="w+") as stderr:
                server = self.stub_server(case)
                transport = stdio_client(server, errlog=stderr)
                async with Client(transport, read_timeout_seconds=10) as client:
                    result = await client.call_tool("consult_healthcare", {"question": QUESTION})
                stderr.seek(0)
                visible = result.model_dump_json() + stderr.read()

                self.assertFalse(result.is_error)
                data = result.structured_content
                self.assertEqual(data["status"], "unavailable")
                self.assertEqual(data["reason"], "invalid_response")
                self.assertEqual(data["request_id"], REQUEST_ID)
                self.assertNotIn(PRIVATE_ERROR, visible)

    async def test_consultation_requires_a_clickable_web_citation(self):
        async with Client(self.stub_server("no_evidence"), read_timeout_seconds=10) as client:
            result = await client.call_tool("consult_healthcare", {"question": QUESTION})

        self.assertFalse(result.is_error)
        data = result.structured_content
        self.assertEqual(data["status"], "unavailable")
        self.assertEqual(data["reason"], "no_evidence")
        self.assertIsNone(data["answer"])
        self.assertEqual(data["citations"], [])
        self.assertFalse(any(isinstance(block, ResourceLink) for block in result.content))

    async def test_consultation_requires_expected_model_receipt_and_completed_search(self):
        for case, reason in (
            ("wrong_model", "invalid_response"),
            ("invalid_receipt", "invalid_response"),
            ("incomplete_search", "no_evidence"),
        ):
            with self.subTest(case=case):
                async with Client(self.stub_server(case), read_timeout_seconds=10) as client:
                    result = await client.call_tool("consult_healthcare", {"question": QUESTION})

                self.assertFalse(result.is_error)
                data = result.structured_content
                self.assertEqual((data["status"], data["reason"]), ("unavailable", reason))
                self.assertIsNone(data["answer"])
                self.assertEqual(data["citations"], [])

    async def test_malformed_unicode_returns_safe_result_and_normalized_links_are_clickable(self):
        for case, reason in (("invalid_answer_text", "no_answer"), ("invalid_title", "no_evidence")):
            with self.subTest(case=case):
                async with Client(self.stub_server(case), read_timeout_seconds=10) as client:
                    result = await client.call_tool("consult_healthcare", {"question": QUESTION})

                self.assertFalse(result.is_error)
                self.assertEqual(result.structured_content["reason"], reason)

        async with Client(self.stub_server("normalized_url"), read_timeout_seconds=10) as client:
            result = await client.call_tool("consult_healthcare", {"question": QUESTION})

        self.assertFalse(result.is_error)
        self.assertEqual(result.structured_content["status"], "ok")
        self.assertIsNone(result.structured_content["request_id"])
        self.assertEqual(result.structured_content["response_id"], RESPONSE_ID)
        self.assertEqual(result.structured_content["citations"], [{"title": SOURCE_TITLE, "url": SOURCE_URL}])
        self.assertEqual([block.uri for block in result.content if isinstance(block, ResourceLink)], [SOURCE_URL])


def run_server_with_stub(request_log: Path, case: str):
    def fake_open(_opener, request, *args, **kwargs):
        request_log.write_text(
            json.dumps(
                {
                    "url": request.full_url,
                    "method": request.get_method(),
                    "authorized": request.get_header("Authorization") == f"Bearer {TEST_KEY}",
                    "payload": json.loads(request.data),
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        if case == "network_error":
            raise TimeoutError(PRIVATE_ERROR)
        if case == "http_error":
            headers = Message()
            headers["x-request-id"] = REQUEST_ID
            headers["x-private-debug"] = PRIVATE_ERROR
            raise HTTPError(
                request.full_url, 403, PRIVATE_ERROR, headers, io.BytesIO(PRIVATE_ERROR.encode())
            )
        payload = SUCCESS_RESPONSE
        if case == "no_answer":
            payload = SUCCESS_RESPONSE | {
                "output": [
                    SUCCESS_RESPONSE["output"][0],
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "refusal", "refusal": PRIVATE_ERROR}],
                    },
                ],
            }
        elif case == "incomplete":
            payload = SUCCESS_RESPONSE | {"status": "incomplete"}
        elif case == "no_evidence":
            payload = deepcopy(SUCCESS_RESPONSE)
            payload["output"][1]["content"][0]["annotations"] = [
                {"type": "url_citation", "title": "无效链接", "url": "file:///tmp/synthetic"},
                {"type": "file_citation", "title": SOURCE_TITLE, "url": SOURCE_URL},
            ]
        elif case == "invalid_output":
            payload = SUCCESS_RESPONSE | {"output": {"escape": PRIVATE_ERROR}}
        elif case == "wrong_model":
            payload = SUCCESS_RESPONSE | {"model": "gpt-6.2-astra"}
        elif case == "invalid_receipt":
            payload = SUCCESS_RESPONSE | {"id": "resp_"}
        elif case == "incomplete_search":
            payload = deepcopy(SUCCESS_RESPONSE)
            payload["output"][0]["status"] = "in_progress"
        elif case in ("invalid_answer_text", "invalid_title", "normalized_url"):
            payload = deepcopy(SUCCESS_RESPONSE)
            content = payload["output"][1]["content"][0]
            if case == "invalid_answer_text":
                content["text"] = "合成回复\ud800"
            elif case == "invalid_title":
                content["annotations"][0]["title"] = "合成出处\ud800"
            else:
                payload["model"] = "gpt-6.2-astra-healthcare"
                content["annotations"][0]["url"] = "  HTTPS://EXAMPLE.ORG/clinical-evidence  "
        body = PRIVATE_ERROR if case == "invalid_json" else json.dumps(payload)
        response = io.BytesIO(body.encode())
        response.headers = Message()
        if case != "normalized_url":
            response.headers["x-request-id"] = "req_" if case == "invalid_receipt" else REQUEST_ID
        return response

    # 只替换 Responses API 的 HTTP 传输，MCP 仍通过进程的 stdin/stdout 通信。
    with patch("urllib.request.OpenerDirector.open", fake_open):
        runpy.run_path(str(SERVER), run_name="__main__")


if __name__ == "__main__":
    if sys.argv[1:2] == ["--stub-upstream"]:
        run_server_with_stub(Path(sys.argv[2]), *sys.argv[3:])
    else:
        unittest.main()
