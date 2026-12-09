"""Slack 入口与本机 Codex App Server 的协议适配。"""

import asyncio
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
import json
import os
from pathlib import Path


class CodexError(RuntimeError):
    pass


class CodexClient:
    EVENTS = {"item/started", "item/completed", "turn/completed", "serverRequest/resolved"}

    def __init__(self, root: Path, *, bridge_tokens=()):
        self.root = root
        self.bridge_tokens = bridge_tokens
        self.events = asyncio.Queue()
        self.pending = {}
        self.sequence = 0
        self.process = None
        self.reader = None

    def launch_parameters(self):
        env = {name: value for name, value in os.environ.items()
               if not any(token in value for token in self.bridge_tokens)}
        return ["codex", "--no-daemon", "app-server", "--stdio"], env

    async def start(self):
        if self.reader is not None and not self.reader.done():
            return
        await self.close()
        self.events = asyncio.Queue()
        argv, env = self.launch_parameters()
        try:
            self.process = await asyncio.create_subprocess_exec(
                *argv, cwd=self.root, env=env, stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                limit=16 * 1024 * 1024,
            )
        except OSError:
            raise CodexError("无法启动本机 Codex CLI。") from None
        self.reader = asyncio.create_task(self.read_messages())
        try:
            await self.request("initialize", {
                "clientInfo": {"name": "home_doctor_slack", "version": "0.1.0"},
                "capabilities": {"experimentalApi": True},
            })
            await self.send({"method": "initialized"})
        except (CodexError, asyncio.CancelledError):
            await self.close()
            raise

    async def check_project(self):
        config = await self.request("config/read", {"cwd": str(self.root), "includeLayers": True})
        healthcare = (config["config"].get("mcp_servers") or {}).get("healthcare", {})
        if not healthcare or healthcare.get("enabled") is False:
            raise CodexError("本机 Codex 未加载 Healthcare MCP。请在仓库根目录启动 Codex 并完成信任步骤。")
        skills = await self.request("skills/list", {"cwds": [str(self.root)]})
        if not any(skill.get("name") == "health-archive" and skill.get("enabled", True)
                   for workspace in skills["data"] for skill in workspace["skills"]):
            raise CodexError("本机 Codex 未加载健康档案 Skill。请检查项目配置。")

    async def send(self, message):
        if self.process is None or self.process.returncode is not None:
            raise CodexError("本机 Codex 已断开。")
        data = (json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8")
        try:
            self.process.stdin.write(data)
            await self.process.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            raise CodexError("本机 Codex 已断开。") from None

    async def request(self, method, params, *, timeout=30):
        self.sequence += 1
        request_id = self.sequence
        future = asyncio.get_running_loop().create_future()
        self.pending[request_id] = future
        try:
            async with asyncio.timeout(timeout):
                await self.send({"id": request_id, "method": method, "params": params})
                return await future
        except TimeoutError:
            raise CodexError(f"本机 Codex 的 {method} 请求超时。") from None
        finally:
            self.pending.pop(request_id, None)
            if future.done() and not future.cancelled():
                future.exception()

    async def answer(self, request_id, result):
        await self.send({"id": request_id, "result": result})

    async def reject(self, request_id):
        await self.send({
            "id": request_id,
            "error": {"code": -32000, "message": "此请求无法从当前 Slack 对话确认。"},
        })

    async def read_messages(self):
        try:
            while line := await self.process.stdout.readline():
                message = json.loads(line)
                method = message.get("method")
                if method:
                    if "id" in message or method in self.EVENTS:
                        self.events.put_nowait(message)
                    continue
                future = self.pending.get(message.get("id"))
                if future is not None and not future.done():
                    if "error" in message:
                        future.set_exception(CodexError("本机 Codex 拒绝或未完成请求。"))
                    else:
                        future.set_result(message["result"])
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass
        finally:
            self.events.put_nowait(None)
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(CodexError("本机 Codex 已断开。"))

    async def close(self):
        if self.process is None:
            return
        process, reader = self.process, self.reader
        process.stdin.close()
        try:
            await asyncio.wait_for(process.wait(), 3)
        except TimeoutError:
            with suppress(ProcessLookupError):
                process.terminate()
            try:
                await asyncio.wait_for(process.wait(), 3)
            except TimeoutError:
                with suppress(ProcessLookupError):
                    process.kill()
                await process.wait()
        if reader is not None:
            reader.cancel()
            with suppress(asyncio.CancelledError):
                await reader
        self.process = self.reader = None


@dataclass
class Prompt:
    text: str
    choices: tuple[tuple[str, dict], ...] = ()
    parse_answer: Callable[[str], dict | None] | None = None


DECISIONS = {
    "accept": "允许本次", "acceptForSession": "本会话允许",
    "decline": "拒绝", "cancel": "取消本轮",
}
AMENDMENTS = {
    "acceptWithExecpolicyAmendment": "写入命令规则并允许",
    "applyNetworkPolicyAmendment": "写入网络规则",
}


def details(data, fields):
    return "\n".join(
        f"{label} {value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)}"
        for label, key in fields if (value := data.get(key))
    )


def execution_prompt(method, params, item):
    options = ("accept", "acceptForSession", "decline", "cancel")
    if method == "item/commandExecution/requestApproval":
        options = params.get("availableDecisions")
        if options is None:
            options = ("accept", "decline", "cancel")
        title = "Codex 请求执行命令"
        fields = (("命令", "command"), ("目录", "cwd"), ("网络", "networkApprovalContext"),
                  ("额外权限", "additionalPermissions"), ("原因", "reason"))
        body = details({**item, **params}, fields)
    else:
        title = "Codex 请求修改文件"
        body = details({**item, **params}, (("改动", "changes"), ("目录", "grantRoot"), ("原因", "reason")))
    choices = []
    for option in options:
        if isinstance(option, str) and option in DECISIONS:
            choices.append((DECISIONS[option], {"decision": option}))
        elif isinstance(option, dict) and len(option) == 1:
            amendment, rule = next(iter(option.items()))
            if amendment in AMENDMENTS:
                label = AMENDMENTS[amendment]
                body += f"\n{label} {json.dumps(rule, ensure_ascii=False)}"
                choices.append((label, {"decision": option}))
    if not choices or not body:
        return None
    return Prompt(f"{title}\n{body}", tuple(choices))


def question_prompt(params):
    questions = params["questions"]
    if not questions or any(question.get("isSecret") for question in questions):
        return None
    lines = []
    for index, question in enumerate(questions, 1):
        lines.append(f"{index}. {question['question']}")
        lines.extend(f"   {option['label']}  {option['description']}" for option in (question.get("options") or []))
    if len(questions) > 1:
        lines.append("请按问题顺序在一条消息中逐行回答。")

    def parse(text):
        answers = [text.strip()] if len(questions) == 1 else text.strip().splitlines()
        if len(answers) != len(questions) or not all(answer.strip() for answer in answers):
            return None
        return {"answers": {
            question["id"]: {"answers": [answer.strip()]}
            for question, answer in zip(questions, answers, strict=True)
        }}

    choices = ()
    if len(questions) == 1:
        options = questions[0].get("options") or []
        if len(options) <= 25:
            choices = tuple((option["label"], parse(option["label"]))
                            for option in options if 0 < len(option["label"]) <= 75)
    return Prompt("Codex 需要你补充信息\n" + "\n".join(lines), choices, parse)


def elicitation_prompt(params):
    action = {"action": "decline", "content": None}
    choices = (("拒绝", action), ("取消本轮", {"action": "cancel", "content": None}))
    title = f"Codex 的 {params['serverName']} 工具需要确认\n{params.get('message', '')}"
    if params.get("mode") == "url":
        return Prompt(
            f"{title}\n{params['url']}\n完成链接里的步骤后点击确认。",
            (("确认已完成", {"action": "accept", "content": None}), *choices),
        )
    schema = params.get("requestedSchema") or {}
    if not schema.get("properties"):
        return Prompt(title, (("允许本次", {"action": "accept", "content": {}}), *choices))

    def parse(text):
        try:
            data = json.loads(text)
        except ValueError:
            return None
        if not isinstance(data, dict) or not set(schema.get("required", ())) <= data.keys():
            return None
        return {"action": "accept", "content": data}

    return Prompt(f"{title}\n请在此线程按字段回复 JSON。\n{json.dumps(schema, ensure_ascii=False)}", choices, parse)


def native_prompt(method, params, item):
    if method in {"item/commandExecution/requestApproval", "item/fileChange/requestApproval"}:
        return execution_prompt(method, params, item)
    if method == "item/permissions/requestApproval":
        permissions = params["permissions"]
        return Prompt(
            f"Codex 请求额外权限\n{details(params, (('目录', 'cwd'), ('权限', 'permissions'), ('原因', 'reason')))}",
            (("本轮允许", {"permissions": permissions, "scope": "turn"}),
             ("本会话允许", {"permissions": permissions, "scope": "session"}),
             ("拒绝", {"permissions": {}, "scope": "turn"})),
        )
    if method == "item/tool/requestUserInput":
        return question_prompt(params)
    if method == "mcpServer/elicitation/request" and params.get("mode") in {"form", "url"}:
        return elicitation_prompt(params)
    return None
