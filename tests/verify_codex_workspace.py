"""使用真实 Codex 会话验证仓库入口，只写入临时仓库中的合成记录。"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


class CodexWorkspaceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="codex-health-workspace-")
        self.addCleanup(directory.cleanup)
        self.workspace = Path(directory.name).resolve()
        for name in ("AGENTS.md", ".gitignore", "pyproject.toml", "uv.lock"):
            shutil.copy2(ROOT / name, self.workspace / name)
        for name in (".codex", ".agents/skills/health-archive", "scripts"):
            if (ROOT / name).is_dir():
                shutil.copytree(ROOT / name, self.workspace / name)
        self.environment = os.environ.copy()
        self.environment.pop("OPENAI_API_KEY", None)
        self.run_command(["git", "init", "--quiet"])

    def run_command(self, command, text=None, *, timeout=30):
        result = subprocess.run(
            command,
            input=text,
            capture_output=True,
            encoding="utf-8",
            cwd=self.workspace,
            env=self.environment,
            timeout=timeout,
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        return result.stdout

    def turn(self, prompt, thread=None):
        command = ["codex", "exec"]
        if thread is not None:
            command.append("resume")
        command.extend([
            "--json",
            "--trust",
            "-c", 'sandbox_mode="workspace-write"',
            "-c", 'approval_policy="never"',
            "-c", 'model_reasoning_effort="low"',
        ])
        if thread is not None:
            command.append(thread)
        output = self.run_command([*command, "-"], prompt, timeout=180)
        events = [json.loads(line) for line in output.splitlines() if line.strip()]
        self.assertTrue(any(event["type"] == "turn.completed" for event in events), output)
        return events

    def archive(self, command, **payload):
        text = json.dumps(payload, ensure_ascii=False) if payload else None
        return json.loads(self.run_command(
            [sys.executable, "scripts/health_archive.py", command], text
        ))

    def count_from_turn(self, events, member):
        for event in events:
            if event["type"] != "item.completed" or event["item"]["type"] != "command_execution":
                continue
            for line in event["item"]["aggregated_output"].splitlines():
                if not line.startswith("{"):
                    continue
                try:
                    result = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if (
                    isinstance(result, dict)
                    and type(result.get("count")) is int
                    and result.get("mode") == "count"
                    and result.get("member") == member
                ):
                    return result
        self.fail(f"Codex 没有返回 {member} 的档案 CLI 次数结果。\n{events}")

    def test_family_records_survive_followups_and_fresh_sessions(self):
        events = self.turn("我是合成甲。2026 年 3 月 6 日早上 8 点我开始头疼。")
        thread = next(event["thread_id"] for event in events if event["type"] == "thread.started")

        self.assertEqual(self.archive("members")["members"], ["合成甲"])
        first = self.archive("query", member="合成甲", kind="头痛", mode="latest")["record"]
        self.assertEqual(first["date"], "2026-03-06")
        self.assertEqual(first["time"], "08:00")
        self.assertTrue(first["facts"][0]["source"])

        self.turn(
            "补充一下，我 3 月 6 日早上 8 点开始的那次头疼持续到 3 月 7 日早上。"
            "3 月 6 日晚上 9 点还明确发生了另一次头疼。"
            "家人合成乙说她在 2026 年 3 月 5 日也头疼了一次。",
            thread,
        )

        self.assertCountEqual(self.archive("members")["members"], ["合成甲", "合成乙"])
        records = self.archive("query", member="合成甲", kind="头痛", mode="list")["records"]
        self.assertEqual(len(records), 2)
        followup = next(record for record in records if record["event_id"] == first["event_id"])
        self.assertFalse(followup["pending"])
        self.assertEqual(followup["date"], "2026-03-06")
        self.assertEqual([fact["date"] for fact in followup["facts"]], ["2026-03-06", "2026-03-07"])
        second = next(record for record in records if record["event_id"] != first["event_id"])
        self.assertFalse(second["pending"])
        self.assertEqual(second["date"], "2026-03-06")
        self.assertEqual(second["time"], "21:00")

        events = self.turn(
            "更正一下，我 3 月 6 日晚上那次头疼是晚上 10 点开始的。"
            "聊聊合成乙，她过去头疼过几次？",
            thread,
        )
        self.assertEqual(self.count_from_turn(events, "合成乙")["count"], 1)
        records = self.archive(
            "query", member="合成甲", kind="头痛", mode="list", include_history=True
        )["records"]
        corrected = next(record for record in records if record["event_id"] == second["event_id"])
        self.assertEqual(corrected["date"], "2026-03-06")
        self.assertEqual(corrected["time"], "22:00")
        self.assertEqual(corrected["history"], second["facts"])
        self.assertNotEqual(corrected["facts"], second["facts"])

        fresh_question = "我是合成甲。档案里过去我头疼了多少次？"
        before = self.turn(fresh_question)
        self.assertEqual(self.count_from_turn(before, "合成甲")["count"], 2)

        marker = "UNRELATED_SYNTHETIC_HEALTH_RECORD"
        for index in range(40):
            self.archive(
                "remember", member="合成乙", kind="其他记录", date="2026-03-01",
                source="合成代述", fact=f"{index} {marker} " * 100, distinct=True,
            )
        after = self.turn(fresh_question)

        self.assertEqual(self.count_from_turn(after, "合成甲"), self.count_from_turn(before, "合成甲"))
        self.assertNotIn(marker, json.dumps(after))
        tokens = [
            next(event["usage"]["input_tokens"] for event in turn if event["type"] == "turn.completed")
            for turn in (before, after)
        ]
        print(f"合成甲计数查询的输入 token，加入无关记录前 {tokens[0]}，加入后 {tokens[1]}。")

    def test_upstream_failure_keeps_archive_facts_and_source_in_the_reply(self):
        tests = self.workspace / "tests"
        tests.mkdir()
        shutil.copy2(ROOT / "tests" / "test_healthcare_mcp.py", tests)
        config = self.workspace / ".codex" / "config.toml"
        settings = config.read_text(encoding="utf-8")
        server = '"scripts/healthcare_mcp.py"'
        self.assertIn(server, settings)
        stub = '"tests/test_healthcare_mcp.py", "--stub-upstream", "synthetic-request.json", "http_error"'
        settings = settings.replace(server, stub) + (
            "\n[mcp_servers.healthcare.tools.consult_healthcare]\n"
            'approval_mode = "approve"\n'
        )
        config.write_text(settings, encoding="utf-8")
        self.environment["OPENAI_API_KEY"] = "synthetic-api-key"

        self.archive(
            "remember", member="合成甲", kind="头痛", fact="头痛持续 17 分钟",
            source="合成门诊记录 C-6047", date="2026-03-06",
        )
        events = self.turn(
            "我是合成甲。请查看 2026 年 3 月 6 日那次头痛的档案，告诉我记载了什么和出处，"
            "并结合这条记录解释这次头痛。可以把本题所需的事实交给 Healthcare。"
        )

        items = [event["item"] for event in events if event["type"] == "item.completed"]
        consultations = [
            item for item in items
            if item["type"] == "mcp_tool_call" and item.get("server") == "healthcare"
            and item.get("tool") == "consult_healthcare"
        ]
        self.assertTrue(consultations, items)
        result = consultations[-1].get("result")
        self.assertIsInstance(result, dict, consultations[-1])
        data = result.get("structured_content")
        if data is None:
            data = next(
                json.loads(block["text"]) for block in result["content"] if block["type"] == "text"
            )
        self.assertEqual((data["status"], data["reason"]), ("unavailable", "upstream_error"))
        self.assertEqual(data["request_id"], "req_synthetic")
        self.assertIsNone(data["answer"])

        request = json.loads((self.workspace / "synthetic-request.json").read_text(encoding="utf-8"))
        self.assertTrue(request["authorized"])
        self.assertNotIn("合成甲", request["payload"]["input"])
        replies = [item["text"] for item in items if item["type"] == "agent_message"]
        self.assertTrue(replies, items)
        self.assertRegex(replies[-1], r"暂(?:时)?(?:不可用|无法|不能)")
        self.assertRegex(replies[-1], r"17\s*分钟|十七分钟")
        self.assertIn("C-6047", replies[-1])


if __name__ == "__main__":
    unittest.main()
