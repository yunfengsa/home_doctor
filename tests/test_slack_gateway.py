"""验证 Slack 入口的授权、原生 Codex 会话与审批边界。"""

import asyncio
import os
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from slack_codex import CodexClient, native_prompt
from slack_gateway import Gateway, Settings, State
from slack_reports import ReportError, download_url, report_images


class ClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_bridge_inherits_codex_config_but_keeps_slack_tokens_local(self):
        token = "xoxb-synthetic-token-for-bridge"
        with patch.dict(os.environ, {"CODEX_HOME": "/codex", "SLACK_BOT_TOKEN": token,
                                     "SLACK_OTHER_INTEGRATION": "existing"}):
            client = CodexClient(Path(__file__).resolve().parent, bridge_tokens=(token,))
            argv, env = client.launch_parameters()
        self.assertEqual(argv, ["codex", "--no-daemon", "app-server", "--stdio"])
        self.assertEqual(env["CODEX_HOME"], "/codex")
        self.assertEqual(env["SLACK_OTHER_INTEGRATION"], "existing")
        self.assertNotIn("SLACK_BOT_TOKEN", env)

    async def test_native_approval_keeps_exact_requested_decision(self):
        prompt = native_prompt("item/commandExecution/requestApproval", {
            "command": "python3 scripts/health_archive.py members",
            "cwd": "/home-doctor",
            "availableDecisions": ["accept", "decline"],
        }, {})
        self.assertIn("health_archive.py members", prompt.text)
        self.assertEqual([value for _, value in prompt.choices], [
            {"decision": "accept"}, {"decision": "decline"},
        ])

    async def test_native_question_returns_structured_answer(self):
        prompt = native_prompt("item/tool/requestUserInput", {
            "questions": [{"id": "member", "question": "你想查哪位成员？", "options": []}],
        }, {})
        self.assertEqual(prompt.parse_answer("合成甲"), {"answers": {"member": {"answers": ["合成甲"]}}})


class FakeCodex:
    def __init__(self):
        self.events = asyncio.Queue()
        self.calls = []
        self.responses = []

    async def start(self):
        pass

    async def request(self, method, params, **kwargs):
        self.calls.append((method, params))
        if method in {"thread/start", "thread/resume"}:
            return {"thread": {"id": params.get("threadId", "codex-thread"), "cwd": params["cwd"]}}
        if method == "turn/start":
            return {"turn": {"id": "codex-turn"}}
        return {}

    async def answer(self, request_id, result):
        self.responses.append((request_id, result))

    async def reject(self, request_id):
        self.responses.append((request_id, None))

    async def close(self):
        pass


class FakeSlack:
    def __init__(self):
        self.posts = []
        self.edits = []
        self.changed = asyncio.Event()

    async def conversations_info(self, *, channel):
        if channel.startswith("C"):
            return {"channel": {"id": channel, "is_channel": True}}
        if channel.startswith("G"):
            return {"channel": {"id": channel, "is_group": True}}
        return {"channel": {"id": channel, "is_im": True, "user": "U123"}}

    async def chat_postMessage(self, **message):
        ts = f"991.{len(self.posts) + 1:06d}"
        self.posts.append(dict(message, ts=ts))
        self.changed.set()
        return {"ts": ts}

    async def chat_update(self, **message):
        self.edits.append(message)

    async def post_at(self, index, timeout=2):
        async with asyncio.timeout(timeout):
            while len(self.posts) <= index:
                self.changed.clear()
                await self.changed.wait()
        return self.posts[index]


def event(ts="111.000001", *, root=None, user="U123", channel="D123", team="T123",
          text="我是合成甲。", event_type="message", channel_type="im"):
    message = {"type": event_type, "channel": channel, "ts": ts, "user": user, "text": text}
    if channel_type is not None:
        message["channel_type"] = channel_type
    if root is not None:
        message["thread_ts"] = root
    return {"team_id": team, "event": message}


def click(post, button=0, user="U123", team="T123"):
    return {
        "type": "block_actions", "team": {"id": team}, "user": {"id": user},
        "channel": {"id": post["channel"]}, "container": {"message_ts": post["ts"]},
        "message": {"thread_ts": post["thread_ts"]}, "actions": [post["blocks"][-1]["elements"][button]],
    }


class GatewayTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.state = State(self.root / "state.sqlite3")
        self.addCleanup(self.state.close)
        self.web = FakeSlack()
        self.codex = FakeCodex()
        self.settings = Settings("T123", "U123", "xapp-synthetic", "xoxb-synthetic")
        self.gateway = Gateway(self.root, self.settings, "U999", self.state, self.web, self.codex)

    def notification(self, method, **params):
        self.codex.events.put_nowait({"method": method, "params": {
            "threadId": "codex-thread", "turnId": "codex-turn", **params,
        }})

    def complete(self, reply):
        self.notification("item/completed", item={"type": "agentMessage", "text": reply})
        self.notification("turn/completed", turn={"id": "codex-turn", "status": "completed"})

    async def test_workspace_dm_and_channel_admission_and_deduplication(self):
        # 跨工作区、bot 自身以及频道中未 @bot 的普通消息都会被忽略
        await self.gateway.receive("events_api", event(team="T500"))
        await self.gateway.receive("events_api", event(user="U999"))
        await self.gateway.receive("events_api", event(channel="C123", channel_type="channel", text="普通聊天"))
        await self.gateway.receive("events_api", event(channel="G123", channel_type="group", text="私密频道闲聊"))
        self.assertTrue(self.gateway.inbox.empty())

        # 本人与工作区内其他成员私聊均可进入队列，重复投递自动去重
        await self.gateway.receive("events_api", event())
        await self.gateway.receive("events_api", event())
        await self.gateway.receive("events_api", event("111.000002", user="U500"))
        self.assertEqual(self.gateway.inbox.qsize(), 2)

    async def test_channel_mentions_deduplicate_with_message_and_resume_in_thread(self):
        # 公开频道 @bot 同时收到 app_mention 和 message 事件时只入队一次，并剥离 <@bot> 标记
        mention = event("222.000001", user="U500", channel="C123", event_type="app_mention",
                        channel_type=None, text="<@U999> 帮合成甲查记录")
        dup_msg = event("222.000001", user="U500", channel="C123", event_type="message",
                        channel_type="channel", text="<@U999> 帮合成甲查记录")
        await self.gateway.receive("events_api", mention)
        await self.gateway.receive("events_api", dup_msg)
        self.assertEqual(self.gateway.inbox.qsize(), 1)
        self.complete("这是合成甲的记录。")
        await self.gateway.run_message(self.gateway.inbox.get_nowait())
        first_turn = next(params for method, params in self.codex.calls if method == "turn/start")
        self.assertEqual(first_turn["input"], [{"type": "text", "text": "帮合成甲查记录"}])

        # 同一频道已绑定会话的线程中，其他成员无需再次 @bot 即可续聊
        await self.gateway.receive("events_api", event(
            "222.000002", root="222.000001", user="U600", channel="C123",
            channel_type="channel", text="上次是什么时候？",
        ))
        self.assertEqual(self.gateway.inbox.qsize(), 1)
        self.complete("上次是 3 月 6 日。")
        await self.gateway.run_message(self.gateway.inbox.get_nowait())
        self.assertIn(("thread/resume", {
            "cwd": str(self.root), "threadId": "codex-thread", "excludeTurns": True,
        }), self.codex.calls)

        # 私密频道 / 多人私聊中 @bot 同样可用
        await self.gateway.receive("events_api", event(
            "333.000001", user="U600", channel="G123", channel_type="mpim", text="<@U999>",
        ))
        self.assertEqual(self.gateway.inbox.qsize(), 1)
        self.complete("你好，有什么可以帮您？")
        await self.gateway.run_message(self.gateway.inbox.get_nowait())
        last_turn = [params for method, params in self.codex.calls if method == "turn/start"][-1]
        self.assertEqual(last_turn["input"], [{"type": "text", "text": "你好"}])

    async def test_resume_after_restart_and_keep_citations_in_origin_thread(self):
        await self.gateway.receive("events_api", event())
        self.complete("[来源](https://example.org/evidence)")
        await self.gateway.run_message(self.gateway.inbox.get_nowait())
        first_turn = next(params for method, params in self.codex.calls if method == "turn/start")
        self.assertEqual(first_turn, {"threadId": "codex-thread", "input": [{"type": "text", "text": "我是合成甲。"}]})
        self.assertIn("https://example.org/evidence", self.web.edits[-1]["blocks"][0]["text"])
        self.assertEqual(self.web.posts[0]["thread_ts"], "111.000001")

        new_state = State(self.root / "state.sqlite3")
        self.addCleanup(new_state.close)
        restarted = Gateway(self.root, self.settings, "U999", new_state, self.web, self.codex)
        await restarted.receive("events_api", event())
        self.assertTrue(restarted.inbox.empty())
        await restarted.receive("events_api", event("111.000002", root="111.000001", text="然后呢？"))
        self.complete("原会话已续聊。")
        await restarted.run_message(restarted.inbox.get_nowait())
        self.assertIn(("thread/resume", {
            "cwd": str(self.root), "threadId": "codex-thread", "excludeTurns": True,
        }), self.codex.calls)

    async def test_approval_requires_matching_owner_thread_message_and_active_turn(self):
        await self.gateway.receive("events_api", event(user="U500", channel="C123", channel_type="channel", text="<@U999> 查一下"))
        self.codex.events.put_nowait({
            "id": "approval-1", "method": "item/commandExecution/requestApproval",
            "params": {"threadId": "codex-thread", "turnId": "codex-turn",
                       "command": "pwd", "availableDecisions": ["accept", "decline"]},
        })
        task = asyncio.create_task(self.gateway.run_message(self.gateway.inbox.get_nowait()))
        self.addAsyncCleanup(self.cancel, task)
        message = await self.web.post_at(1)
        # 主机级命令审批仅允许 owner 本人确认，非 owner、跨工作区和 bot 自身都会被拒绝
        await self.gateway.receive("interactive", click(message, user="U500"))
        await self.gateway.receive("interactive", click(message, user="U123", team="T500"))
        await self.gateway.receive("interactive", click(message, user="U999"))
        self.assertEqual(self.codex.responses, [])
        # 错误线程点击会被拒绝
        action = click(message, user="U123")
        action["message"]["thread_ts"] = "111.000006"
        await self.gateway.receive("interactive", action)
        self.assertEqual(self.codex.responses, [])
        # owner 在正确线程点击生效，重复点击无效
        action["message"]["thread_ts"] = message["thread_ts"]
        await self.gateway.receive("interactive", action)
        await self.gateway.receive("interactive", action)
        self.assertEqual(self.codex.responses, [("approval-1", {"decision": "accept"})])
        self.complete("已完成。")
        await task
        await self.gateway.receive("interactive", action)
        self.assertEqual(len(self.codex.responses), 1)

    async def test_stop_revokes_outstanding_approval(self):
        await self.gateway.receive("events_api", event())
        self.codex.events.put_nowait({
            "id": "approval-2", "method": "item/commandExecution/requestApproval",
            "params": {"threadId": "codex-thread", "turnId": "codex-turn",
                       "command": "pwd", "availableDecisions": ["accept", "decline"]},
        })
        task = asyncio.create_task(self.gateway.run_message(self.gateway.inbox.get_nowait()))
        self.addAsyncCleanup(self.cancel, task)
        approval = await self.web.post_at(1)
        await self.gateway.receive("interactive", click(self.web.posts[0]))
        await self.gateway.receive("interactive", click(approval))
        self.assertIn(("turn/interrupt", {"threadId": "codex-thread", "turnId": "codex-turn"}), self.codex.calls)
        self.assertEqual(self.codex.responses, [])
        self.notification("turn/completed", turn={"id": "codex-turn", "status": "interrupted"})
        await task
        self.assertIn("已停止本轮", self.web.edits[-2]["text"])

    async def test_gateway_keeps_original_healthcare_links_with_reply(self):
        await self.gateway.receive("events_api", event())
        url = "https://example.org/clinical-source?exact=1"
        self.notification("item/completed", item={
            "type": "mcpToolCall", "server": "healthcare", "tool": "consult_healthcare",
            "result": {"content": [{"type": "resource_link", "uri": url, "name": "医学例证"}]},
        })
        self.complete("这是一份合成报告的医学解释。")
        await self.gateway.run_message(self.gateway.inbox.get_nowait())
        reply = self.web.edits[-1]["blocks"][0]["text"]
        self.assertIn("合成报告", reply)
        self.assertIn(f"[医学例证](<{url}>)", reply)

    async def cancel(self, task):
        if not task.done():
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task


class ReportTests(unittest.IsolatedAsyncioTestCase):
    def test_download_never_sends_token_to_unverified_hosts(self):
        url = "https://files.slack.com/files-pri/T123-F123/download/report.pdf"
        self.assertEqual(download_url(url), url)
        for wrong in ("http://files.slack.com/F123", "https://files.slack.com.example.org/F123",
                      "https://files.slack.com@evil.example/F123", "https://files.slack.com:8080/F123"):
            with self.subTest(wrong=wrong), self.assertRaises(ReportError):
                download_url(wrong)

    @unittest.skipUnless(shutil.which("pdftoppm"), "本机需要 Poppler")
    async def test_pdf_renders_image_and_refuses_to_drop_pages(self):
        objects = [
            b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R 4 0 R] /Count 2 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 120 120] >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 120 120] >>",
        ]
        pdf = bytearray(b"%PDF-1.4\n")
        offsets = []
        for index, body in enumerate(objects, 1):
            offsets.append(len(pdf))
            pdf.extend(f"{index} 0 obj\n".encode() + body + b"\nendobj\n")
        crossref = len(pdf)
        pdf.extend(b"xref\n0 5\n0000000000 65535 f \n")
        for position in offsets:
            pdf.extend(f"{position:010d} 00000 n \n".encode())
        pdf.extend(f"trailer\n<< /Root 1 0 R /Size 5 >>\nstartxref\n{crossref}\n%%EOF\n".encode())
        with TemporaryDirectory() as directory:
            path = Path(directory) / "report.upload"
            path.write_bytes(pdf)
            pages = await report_images(path, 2)
            self.assertEqual([page.name for page in pages], ["report-1.png", "report-2.png"])
            self.assertTrue(all(page.read_bytes().startswith(b"\x89PNG") for page in pages))
            with self.assertRaisesRegex(ReportError, "请拆分"):
                await report_images(path, 1)


if __name__ == "__main__":
    unittest.main()
