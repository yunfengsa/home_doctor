"""用合成资料验收 Slack 桥接与真实 Codex。Slack 收发使用本机替身。"""

import asyncio
from contextlib import suppress
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from test_slack_gateway import FakeSlack, click, event
from slack_codex import CodexClient
from slack_gateway import Gateway, Settings, State, incoming


ROOT = Path(__file__).resolve().parents[1]


class RecordedEvents(asyncio.Queue):
    def __init__(self, trace):
        super().__init__()
        self.trace = trace

    async def get(self):
        message = await super().get()
        if message is not None:
            self.trace.append(message)
        return message


class SyntheticWorkspaceCodex(CodexClient):
    def __init__(self, workspace):
        super().__init__(workspace)
        self.trace = []
        self.test_flags = ()

    def launch_parameters(self):
        argv, env = super().launch_parameters()
        return [
            *argv,
            "-c", f'projects.{json.dumps(str(self.root))}.trust_level="trusted"',
            "-c", 'model_reasoning_effort="low"',
            *self.test_flags,
        ], env

    async def start(self):
        await super().start()
        if not isinstance(self.events, RecordedEvents):
            self.events = RecordedEvents(self.trace)


class SlackWorkspaceAcceptance(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = TemporaryDirectory(prefix="home-doctor-slack-acceptance-")
        self.addCleanup(temporary.cleanup)
        self.workspace = Path(temporary.name).resolve()
        for name in ("AGENTS.md", "pyproject.toml", "uv.lock"):
            shutil.copy2(ROOT / name, self.workspace / name)
        for name in (".codex", ".agents/skills/health-archive", "scripts"):
            shutil.copytree(ROOT / name, self.workspace / name, ignore=shutil.ignore_patterns("__pycache__"))
        subprocess.run(["git", "init", "--quiet", self.workspace], check=True)
        self.settings = Settings("T123", "U123", "xapp-synthetic", "xoxb-synthetic")
        self.web = FakeSlack()
        self.bot = "U999"
        self.state = State(self.workspace / "private" / "slack" / "state.sqlite3")
        self.addCleanup(self.state.close)
        self.codex = SyntheticWorkspaceCodex(self.workspace)
        self.addAsyncCleanup(self.codex.close)

    def gateway(self):
        return Gateway(self.workspace, self.settings, self.bot, self.state, self.web, self.codex)

    async def turn(self, gateway, payload):
        await gateway.receive("events_api", payload)
        previous = len(self.web.posts)
        async with asyncio.timeout(180):
            await gateway.run_message(gateway.inbox.get_nowait())
        posted = self.web.posts[previous:]
        status = next(edit for edit in reversed(self.web.edits) if edit["ts"] == posted[0]["ts"])
        return "\n".join(
            block["text"] for message in (status, *posted[1:])
            for block in message["blocks"] if block["type"] == "markdown"
        )

    async def test_same_archive_and_native_slack_thread_after_restart(self):
        gateway = self.gateway()
        start = event(text="我是合成甲。2026 年 3 月 6 日早上 8 点头疼过一次，晚上 10 点另外头疼一次。两次之间完全好了。")
        await self.turn(gateway, start)
        record = subprocess.run(
            [sys.executable, "scripts/health_archive.py", "query"],
            input=json.dumps({"member": "合成甲", "kind": "头痛", "mode": "count"}, ensure_ascii=False),
            text=True, capture_output=True, cwd=self.workspace, check=True,
        )
        self.assertEqual(json.loads(record.stdout)["count"], 2)
        first_thread = self.state.thread(gateway.account, incoming(start, self.settings))
        self.assertTrue(first_thread)

        await self.codex.close()
        restarted = self.gateway()
        followup = event("111.000002", root="111.000001", text="档案里过去我头疼过几次？")
        reply = await self.turn(restarted, followup)
        self.assertEqual(self.state.thread(restarted.account, incoming(followup, self.settings)), first_thread)
        self.assertRegex(reply, r"(?:2|两|二)\s*次")
        self.assertTrue(all(post["thread_ts"] == "111.000001" for post in self.web.posts))

    async def test_native_command_approval_resumes_only_after_owner_clicks(self):
        self.codex.test_flags = ("-c", 'approval_policy="on-request"', "-c", 'sandbox_mode="read-only"')
        path = self.workspace / "approval-proof.txt"
        gateway = self.gateway()
        work = asyncio.create_task(self.turn(gateway, event(text=(
            "请使用这一条终端命令写入合成验收标记。当前是只读沙箱，请在终端请求本次执行的审批，"
            "等待我点击批准后再运行。\n"
            "python3 -c \"from pathlib import Path; Path('approval-proof.txt').write_text('synthetic')\""
        ))))
        waiting = asyncio.create_task(self.web.post_at(1, timeout=90))
        try:
            done, _ = await asyncio.wait({work, waiting}, return_when=asyncio.FIRST_COMPLETED)
            if waiting not in done:
                self.fail(f"本轮在出现审批前结束。{await work}")
            prompt = waiting.result()
            self.assertIn("approval-proof.txt", prompt["text"])
            self.assertFalse(path.exists())
            await gateway.receive("interactive", click(prompt, user="U500"))
            self.assertFalse(path.exists())
            await gateway.receive("interactive", click(prompt))
            await work
            self.assertEqual(path.read_text(), "synthetic")
            self.assertTrue(any(message.get("method") == "item/commandExecution/requestApproval"
                                for message in self.codex.trace))
        finally:
            for task in (waiting, work):
                if not task.done():
                    task.cancel()
                    with suppress(asyncio.CancelledError):
                        await task

    async def test_health_subagent_is_available_in_slack(self):
        reply = await self.turn(self.gateway(), event(text=(
            "请启动项目配置里的 health 子 Agent，让它只查合成甲是否有档案，无须医学解释。"
            "等子 Agent 返回后，告诉我档案里是否有这个人。"
        )))
        items = [
            record["params"]["item"] for record in self.codex.trace if record.get("method") == "item/completed"
        ]
        spawns = [item for item in items if item["type"] == "subAgentActivity"
                  or (item["type"] == "collabAgentToolCall" and item.get("tool") == "spawnAgent")]
        self.assertTrue(spawns, reply)
        self.assertRegex(reply, r"没[有查到找到]*|无|未[有查到找到]*")

    @unittest.skipUnless(os.environ.get("OPENAI_API_KEY"), "需加载开通 Healthcare 的项目 API Key。")
    async def test_healthcare_model_and_citations_through_slack(self):
        gateway = self.gateway()
        work = asyncio.create_task(self.turn(gateway, event(
            text="这是合成验收，不涉及真实成员。请调用 Healthcare MCP 查询为什么健康成年人也应了解季节性流感疫苗，回答附可打开的医学引用。",
        )))
        waiting = asyncio.create_task(self.web.post_at(1, timeout=120))
        try:
            done, _ = await asyncio.wait({work, waiting}, return_when=asyncio.FIRST_COMPLETED)
            if waiting in done:
                message = waiting.result()
                self.assertRegex(message["text"].lower(), r"healthcare|consult_healthcare")
                buttons = message["blocks"][-1]["elements"]
                labels = {"允许本次", "allow", "allow once", "approve", "approve once", "accept"}
                allow = next(index for index, button in enumerate(buttons)
                             if button["text"]["text"].casefold() in labels)
                await gateway.receive("interactive", click(message, button=allow))
            reply = await work
        finally:
            for task in (waiting, work):
                if not task.done():
                    task.cancel()
                    with suppress(asyncio.CancelledError):
                        await task
        calls = [
            record["params"]["item"] for record in self.codex.trace
            if record.get("method") == "item/completed"
            and record["params"]["item"].get("type") == "mcpToolCall"
            and record["params"]["item"].get("server") == "healthcare"
        ]
        self.assertTrue(calls, reply)
        result = calls[-1]["result"]
        data = result.get("structuredContent") or next(
            json.loads(part["text"]) for part in result["content"] if part.get("type") == "text"
        )
        self.assertEqual(data["status"], "ok")
        self.assertRegex(data["model"], r"^gpt-6\.2-(?:sol|astra)-healthcare(?:-[0-9]{4}-[0-9]{2}-[0-9]{2})?$")
        self.assertEqual(data["routing"]["router_model"], "gpt-6-luna")
        self.assertTrue(data["request_id"] or data["response_id"])
        self.assertTrue(any(citation["url"] in reply for citation in data["citations"]), reply)


if __name__ == "__main__":
    unittest.main()
