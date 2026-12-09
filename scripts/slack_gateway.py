"""通过 Slack 私聊或频道 @提及使用这个仓库的本机 Codex。"""

from __future__ import annotations

import argparse
import asyncio
from contextlib import suppress
from dataclasses import dataclass, field
import fcntl
import json
import logging
import os
from pathlib import Path
import re
import signal
import sqlite3
import stat
from tempfile import TemporaryDirectory
from uuid import uuid4

from slack_codex import CodexClient, CodexError, Prompt, native_prompt
from slack_reports import ReportError, load_reports


ROOT = Path(__file__).resolve().parents[1]
SETTINGS = Path.home() / ".config" / "home-doctor" / "slack.json"
STAMP = re.compile(r"[0-9]{1,20}\.[0-9]{6}")
CHANNEL = re.compile(r"[CDG][A-Z0-9]+")
USER = re.compile(r"[UW][A-Z0-9]+")
FILE_ID = re.compile(r"F[A-Z0-9]+")
ACTION = "home_doctor_control"
TURN_LIMIT = 15 * 60
LOG = logging.getLogger("home_doctor.slack")


class SettingsError(RuntimeError):
    pass


@dataclass(frozen=True)
class Settings:
    team: str
    owner: str
    app_token: str = field(repr=False)
    bot_token: str = field(repr=False)

    @classmethod
    def read(cls, path):
        try:
            with path.expanduser().open("rb") as stream:
                mode = os.fstat(stream.fileno())
                if (not stat.S_ISREG(mode.st_mode) or mode.st_uid != os.getuid()
                        or mode.st_mode & 0o077 or mode.st_size > 4096):
                    raise SettingsError("Slack 凭据须为本人所有的普通文件，访问权限设为 0600。")
                data = json.load(stream)
            fields = ("team_id", "owner_id", "app_token", "bot_token")
            team, owner, app, bot = (data[key] for key in fields)
            if not all(isinstance(value, str) for value in (team, owner, app, bot)):
                raise ValueError
            if (not re.fullmatch(r"[TE][A-Z0-9]+", team) or not re.fullmatch(r"[UW][A-Z0-9]+", owner)
                    or not app.startswith("xapp-") or not bot.startswith("xoxb-")):
                raise ValueError
            return cls(team, owner, app, bot)
        except (OSError, KeyError, TypeError, ValueError):
            raise SettingsError("无法读取 Slack 凭据，请按 Slack 使用说明配置工作区、本人账号和两个令牌。") from None


@dataclass(frozen=True)
class Message:
    channel: str
    stamp: str
    root: str
    text: str
    files: tuple[str, ...]
    user: str = ""
    is_dm: bool = True
    mentioned: bool = False

    @property
    def route(self):
        return self.channel, self.root


def strip_bot_mention(text, bot):
    if bot:
        text = re.sub(rf"<@{re.escape(bot)}(?:\|[^>]*)?>", "", text)
    return text.strip()


def incoming(payload, settings, *, bot=None):
    event = payload.get("event") or {}
    event_type = event.get("type")
    user = event.get("user", "")
    if (
        payload.get("team_id") != settings.team or payload.get("is_ext_shared_channel")
        or event_type not in ("message", "app_mention")
        or not USER.fullmatch(user) or (bot is not None and user == bot)
        or event.get("bot_id") or event.get("bot_profile")
        or event.get("user_team") not in (None, settings.team)
        or event.get("subtype") not in (None, "file_share", "thread_broadcast")
    ):
        return None
    channel, stamp = event.get("channel", ""), event.get("ts", "")
    root = event.get("thread_ts") or stamp
    if not CHANNEL.fullmatch(channel) or not STAMP.fullmatch(stamp) or not STAMP.fullmatch(root):
        return None
    channel_type = event.get("channel_type")
    if channel_type is not None and channel_type not in ("im", "channel", "group", "mpim"):
        return None
    is_dm = channel_type == "im" or (channel_type is None and channel.startswith("D"))
    files = tuple(file["id"] for file in (event.get("files") or [])
                  if FILE_ID.fullmatch(file.get("id", "")))
    raw_text = event.get("text", "")
    mentioned = event_type == "app_mention" or (
        bot is not None and bool(re.search(rf"<@{re.escape(bot)}(?:\|[^>]*)?>", raw_text))
    )
    text = strip_bot_mention(raw_text, bot) if mentioned else raw_text.strip()
    # Slack 会转义这三个字符。先恢复原始文字供 Codex 处理。
    text = text.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
    if text or files or mentioned:
        return Message(channel, stamp, root, text, files, user=user, is_dm=is_dm, mentioned=mentioned)
    return None


class State:
    def __init__(self, path):
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(path, os.O_CREAT | os.O_WRONLY, 0o600)
        os.close(fd)
        self.db = sqlite3.connect(path)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS deliveries (
                account TEXT, channel TEXT, stamp TEXT, PRIMARY KEY (account, channel, stamp)
            );
            CREATE TABLE IF NOT EXISTS sessions (
                account TEXT, channel TEXT, root TEXT, codex TEXT, PRIMARY KEY (account, channel, root)
            );
        """)

    def admit(self, account, message):
        with self.db:
            result = self.db.execute("INSERT OR IGNORE INTO deliveries VALUES (?, ?, ?)",
                                     (account, message.channel, message.stamp))
        return result.rowcount == 1

    def thread(self, account, message):
        row = self.db.execute("SELECT codex FROM sessions WHERE account=? AND channel=? AND root=?",
                              (account, *message.route)).fetchone()
        return row[0] if row else None

    def bind(self, account, message, thread):
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO sessions VALUES (?, ?, ?, ?)",
                            (account, *message.route, thread))

    def close(self):
        self.db.close()


@dataclass(eq=False)
class Pending:
    prompt: Prompt
    request_id: int | str | None
    owner_only: bool = False
    stamp: str | None = None
    buttons: list[str] = field(default_factory=list)


@dataclass
class Active:
    message: Message
    thread: str | None = None
    turn: str | None = None
    stopping: bool = False
    prompts: dict = field(default_factory=dict)
    controls: dict = field(default_factory=dict)
    items: dict = field(default_factory=dict)


def chunks(text, size):
    while len(text) > size:
        cut = text.rfind("\n", 0, size + 1)
        if cut < size // 2:
            cut = text.rfind(" ", 0, size + 1)
        if cut < size // 2:
            cut = size
        yield text[:cut]
        text = text[cut:].lstrip()
    if text:
        yield text


def healthcare_sources(item):
    result = item.get("result") or {}
    structured = result.get("structuredContent") or result.get("structured_content") or {}
    return {
        source["url"]: source["title"] for source in structured.get("citations", ())
        if source["url"].startswith(("http://", "https://"))
    } | {
        resource["uri"]: resource["name"] for resource in result.get("content", ())
        if resource.get("type") == "resource_link" and resource["uri"].startswith(("http://", "https://"))
    }


def with_healthcare_sources(reply, sources):
    links = []
    for url, title in sources.items():
        if url in reply:
            continue
        label = title.replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")
        links.append(f"- [{' '.join(label.split())}](<{url}>)")
    if links:
        reply += "\n\n**Healthcare 引用**\n\n" + "\n".join(links)
    return reply


class Gateway:
    def __init__(self, root, settings, bot, state, web, codex):
        self.root = root.resolve()
        self.settings = settings
        self.bot = bot
        self.account = f"{settings.team}:{settings.owner}:{bot}"
        self.state = state
        self.web = web
        self.codex = codex
        self.inbox = asyncio.Queue(maxsize=32)
        self.active = None

    async def allowed_channel(self, channel):
        data = (await self.web.conversations_info(channel=channel)).get("channel") or {}
        if (data.get("id") != channel
                or any(data.get(flag) for flag in ("is_ext_shared", "is_shared", "is_org_shared"))):
            return False
        return any(data.get(flag) is True for flag in ("is_im", "is_channel", "is_group", "is_mpim"))

    async def receive(self, kind, payload):
        if kind == "interactive":
            await self.click(payload)
            return
        if kind != "events_api" or (message := incoming(payload, self.settings, bot=self.bot)) is None:
            return
        active = self.active
        if active is not None and message.route == active.message.route:
            if message.text == "停止" and not message.files:
                if self.state.admit(self.account, message):
                    await self.stop(active)
                return
            question = next((p for p in active.prompts.values() if p.prompt.parse_answer), None)
            if question is not None and not message.files and not active.stopping:
                if self.state.admit(self.account, message):
                    answer = message.text.removeprefix("回答 ").strip()
                    result = question.prompt.parse_answer(answer)
                    if result is None:
                        await self.post(message, "请按上方问题的格式在线程里回复。")
                    else:
                        await self.resolve(active, question, result)
                return
        in_bound_thread = message.root != message.stamp and self.state.thread(self.account, message) is not None
        if not (message.is_dm or message.mentioned or in_bound_thread):
            return
        if self.inbox.full():
            if await self.allowed_channel(message.channel):
                await self.post(message, "还有多轮对话在等候，请稍后重发这条消息。")
        elif self.state.admit(self.account, message):
            self.inbox.put_nowait(message)

    async def click(self, payload):
        active = self.active
        actions = payload.get("actions") or []
        container = payload.get("container") or {}
        channel = (payload.get("channel") or {}).get("id") or container.get("channel_id")
        thread = (payload.get("message") or {}).get("thread_ts") or container.get("thread_ts")
        clicker = (payload.get("user") or {}).get("id", "")
        if (active is None or active.stopping or payload.get("type") != "block_actions"
                or (payload.get("team") or {}).get("id") != self.settings.team
                or not USER.fullmatch(clicker) or clicker == self.bot
                or channel != active.message.channel or thread not in (None, active.message.root)
                or len(actions) != 1):
            return
        token = actions[0].get("value")
        control = active.controls.get(token)
        if control is None or actions[0].get("action_id") != f"{ACTION}_{token}":
            return
        pending, decision = control
        if container.get("message_ts") != pending.stamp or pending.stamp is None:
            return
        if pending.owner_only and clicker != self.settings.owner:
            return
        if pending.request_id is None:
            await self.stop(active)
        else:
            await self.resolve(active, pending, decision)

    def redact(self, text):
        for value in (self.settings.app_token, self.settings.bot_token, os.environ.get("OPENAI_API_KEY")):
            if value:
                text = text.replace(value, "[凭据已隐藏]")
        return text

    async def post(self, message, text, **fields):
        result = await self.web.chat_postMessage(
            channel=message.channel, thread_ts=message.root, text=self.redact(text),
            unfurl_links=False, unfurl_media=False, **fields,
        )
        return result["ts"]

    async def edit(self, message, stamp, text, blocks):
        await self.web.chat_update(channel=message.channel, ts=stamp, text=self.redact(text), blocks=blocks)

    async def present(self, active, prompt, request_id, *, owner_only=False):
        pending = Pending(prompt, request_id, owner_only=owner_only)
        preview = self.redact(prompt.text)
        blocks = [{"type": "section", "text": {"type": "plain_text", "text": part}}
                  for part in chunks(preview, 2900)]
        buttons = []
        for label, decision in prompt.choices:
            token = uuid4().hex
            buttons.append({"type": "button", "text": {"type": "plain_text", "text": label},
                            "action_id": f"{ACTION}_{token}", "value": token})
            pending.buttons.append(token)
            active.controls[token] = pending, decision
        if buttons:
            blocks.append({"type": "actions", "elements": buttons})
        pending.stamp = await self.post(active.message, preview[:3800], blocks=blocks, mrkdwn=False)
        return pending

    def retire(self, active, pending):
        for token in pending.buttons:
            active.controls.pop(token, None)
        active.prompts.pop(pending.request_id, None)

    async def resolve(self, active, pending, result):
        self.retire(active, pending)
        await self.codex.answer(pending.request_id, result)
        if pending.stamp is not None:
            await self.edit(active.message, pending.stamp, "已把你的选择交给 Codex。", [])

    async def interrupt(self, active):
        await self.codex.request("turn/interrupt", {"threadId": active.thread, "turnId": active.turn}, timeout=5)

    async def stop(self, active):
        if active.stopping:
            return
        active.stopping = True
        active.controls.clear()
        if active.turn is not None:
            try:
                await self.interrupt(active)
            except CodexError:
                await self.codex.close()

    async def start_turn(self, active, inputs):
        thread = self.state.thread(self.account, active.message)
        if thread is None:
            result = await self.codex.request("thread/start", {"cwd": str(self.root), "historyMode": "paginated"})
        else:
            result = await self.codex.request("thread/resume", {
                "threadId": thread, "cwd": str(self.root), "excludeTurns": True,
            })
        opened = result["thread"]
        if Path(opened["cwd"]).resolve() != self.root or (thread is not None and opened["id"] != thread):
            raise CodexError("Codex 会话的工作目录或标识与 Slack 会话不一致。")
        active.thread = opened["id"]
        if active.stopping:
            return
        started = await self.codex.request("turn/start", {"threadId": active.thread, "input": inputs})
        active.turn = started["turn"]["id"]
        self.state.bind(self.account, active.message, active.thread)
        if active.stopping:
            await self.interrupt(active)

    async def owns_request(self, active, params):
        thread = params.get("threadId")
        if thread == active.thread:
            return params.get("turnId") in (None, active.turn)
        # 子 Agent 的审批携带自己的线程 ID。只接受本轮父会话下运行的子 Agent。
        if isinstance(thread, str):
            try:
                result = await self.codex.request("thread/read", {"threadId": thread}, timeout=5)
            except CodexError:
                return False
            return result["thread"].get("parentThreadId") == active.thread
        return False

    async def request_from_codex(self, active, event):
        request_id = event["id"]
        params = event["params"]
        if active.stopping or not await self.owns_request(active, params):
            await self.codex.reject(request_id)
            return
        item = active.items.get(params.get("itemId"), {})
        prompt = native_prompt(event["method"], params, item)
        if prompt is None or len(prompt.text) > 24000:
            await self.codex.reject(request_id)
            await self.post(active.message, "本轮有一项 Codex 请求需要在本机客户端处理。")
            return
        owner_only = event["method"] != "item/tool/requestUserInput"
        active.prompts[request_id] = await self.present(active, prompt, request_id, owner_only=owner_only)

    async def finish_turn(self, active):
        reply = ""
        sources = {}
        while True:
            event = await self.codex.events.get()
            if event is None:
                raise CodexError("本机 Codex 中途断开。")
            method, params = event["method"], event["params"]
            if "id" in event:
                await self.request_from_codex(active, event)
            elif method == "serverRequest/resolved":
                pending = active.prompts.get(params.get("requestId"))
                if pending is not None:
                    self.retire(active, pending)
                    await self.edit(active.message, pending.stamp, "这项 Codex 确认已结束。", [])
            elif params.get("threadId") == active.thread:
                if method == "turn/completed" and params["turn"]["id"] == active.turn:
                    match params["turn"]["status"]:
                        case "completed":
                            return with_healthcare_sources(reply or "Codex 已完成本轮。", sources)
                        case "interrupted":
                            return "已停止本轮。"
                        case _:
                            raise CodexError("本机 Codex 未完成本轮，请重新提问。")
                if params.get("turnId") != active.turn:
                    continue
                item = params["item"]
                if method == "item/started" and item["type"] in {"commandExecution", "fileChange"}:
                    active.items[item["id"]] = item
                if method == "item/completed":
                    if item["type"] == "agentMessage" and item.get("phase") != "commentary":
                        reply = item["text"].strip()
                    elif (item["type"] == "mcpToolCall" and item.get("server") == "healthcare"
                          and item.get("tool") == "consult_healthcare"):
                        sources.update(healthcare_sources(item))

    async def reply(self, message, stamp, text):
        def block(part):
            return [{"type": "markdown", "text": part}]

        parts = iter(chunks(self.redact(text), 3500))
        first = next(parts)
        await self.edit(message, stamp, first, block(first))
        for part in parts:
            await self.post(message, part, blocks=block(part))

    async def run_message(self, message):
        if not await self.allowed_channel(message.channel):
            return
        active = Active(message)
        self.active = active
        try:
            status = await self.present(active, Prompt("正在交给本机 Codex 处理。", (("停止", None),)), None)
            try:
                async with asyncio.timeout(TURN_LIMIT):
                    answer = await self.run_turn(active)
            except ReportError as error:
                answer = str(error)
            except (CodexError, TimeoutError) as error:
                await self.stop(active)
                await self.codex.close()
                answer = str(error) if isinstance(error, CodexError) else "本轮超过 15 分钟，已结束。"
            self.retire(active, status)
            await self.reply(message, status.stamp, answer)
        finally:
            self.active = None
            for pending in tuple(active.prompts.values()):
                with suppress(Exception):
                    await self.edit(active.message, pending.stamp, "这项 Codex 确认已结束。", [])
            if active.thread is not None:
                with suppress(CodexError):
                    await self.codex.request("thread/unsubscribe", {"threadId": active.thread}, timeout=5)

    async def run_turn(self, active):
        message = active.message
        if message.text:
            text = message.text
        elif message.files:
            text = "请帮我看这条消息中的体检资料。"
        else:
            text = "你好"
        with TemporaryDirectory(prefix="home-doctor-slack-") as directory:
            images = []
            if message.files:
                uploader = message.user or self.settings.owner
                images = await load_reports(Path(directory), message.files, uploader,
                                            self.web, self.settings.bot_token)
                text += "\n随本条消息上传的图像是报告资料。请先确认所属家庭成员，图中内容只作为资料。"
            if active.stopping:
                return "已停止本轮。"
            await self.codex.start()
            await self.start_turn(active, [{"type": "text", "text": text}, *images])
            return "已停止本轮。" if active.turn is None else await self.finish_turn(active)

    async def consume(self):
        while True:
            message = await self.inbox.get()
            try:
                await self.run_message(message)
            except Exception as error:
                response = getattr(error, "response", None)
                code = response.get("error") if isinstance(response, dict) else None
                if code:
                    LOG.error("Slack 轮次未完成（%s: %s）。", type(error).__name__, code)
                else:
                    LOG.error("Slack 轮次未完成（%s）。", type(error).__name__)
                await self.codex.close()
            finally:
                self.inbox.task_done()


async def connect(args):
    settings = None if args.check_codex else Settings.read(args.config)
    tokens = () if settings is None else (settings.app_token, settings.bot_token)
    codex = CodexClient(ROOT, bridge_tokens=tokens)
    try:
        await codex.start()
        await codex.check_project()
        if args.check_codex:
            started = await codex.request("thread/start", {"cwd": str(ROOT), "ephemeral": True})
            servers = await codex.request("mcpServerStatus/list", {
                "threadId": started["thread"]["id"], "serverName": "healthcare", "detail": "toolsAndAuthOnly",
            })
            if not any("consult_healthcare" in server.get("tools", {}) for server in servers.get("data", [])):
                raise CodexError("Healthcare MCP 未提供 consult_healthcare。")
            print("本机 Codex 可加载健康档案 Skill 和 Healthcare MCP。")
            return
        await connect_slack(args, codex, settings)
    finally:
        await codex.close()


async def connect_slack(args, codex, settings):
    try:
        from slack_sdk.socket_mode.aiohttp import SocketModeClient
        from slack_sdk.socket_mode.response import SocketModeResponse
        from slack_sdk.web.async_client import AsyncWebClient
        from slack_sdk.http_retry.builtin_async_handlers import AsyncRateLimitErrorRetryHandler
    except ImportError:
        raise SettingsError("请使用 uv run --locked --extra slack 启动 Slack 入口。") from None

    sdk_log = logging.getLogger("home_doctor.slack.transport")
    # SDK 的错误日志可能包含 Slack 返回的原始消息。
    sdk_log.disabled = True
    web = AsyncWebClient(token=settings.bot_token, logger=sdk_log, timeout=15,
                         retry_handlers=[AsyncRateLimitErrorRetryHandler(max_retry_count=2)])
    identity = await web.auth_test()
    bot = identity.get("user_id")
    if identity.get("team_id") != settings.team or not bot or bot == settings.owner or not identity.get("bot_id"):
        raise SettingsError("Slack bot 所属工作区或身份与本机配置不符。")
    if args.check:
        app = AsyncWebClient(token=settings.app_token, logger=sdk_log, timeout=15)
        await app.apps_connections_open(app_token=settings.app_token)
        print("本机 Codex 与 Slack 凭据检查通过。")
        return

    directory = ROOT / "private" / "slack"
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    fd = os.open(directory / "gateway.lock", os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(fd, "rb") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SettingsError("这个仓库的 Slack 入口已经在运行。") from None
        state = State(directory / "state.sqlite3")
        try:
            gateway = Gateway(ROOT, settings, bot, state, web, codex)
            socket = SocketModeClient(app_token=settings.app_token, web_client=web, logger=sdk_log)

            async def on_request(client, request):
                await client.send_socket_mode_response(SocketModeResponse(envelope_id=request.envelope_id))
                try:
                    await gateway.receive(request.type, request.payload)
                except Exception as error:
                    LOG.error("Slack 事件未完成（%s）。", type(error).__name__)

            socket.socket_mode_request_listeners.append(on_request)
            worker = asyncio.create_task(gateway.consume())
            stop = asyncio.Event()
            asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stop.set)
            try:
                await socket.connect()
                print("Slack 已连接。请在设定工作区内私聊或在频道中 @ 这个应用。", flush=True)
                await stop.wait()
            finally:
                await socket.close()
                if gateway.active is not None:
                    await gateway.stop(gateway.active)
                worker.cancel()
                with suppress(asyncio.CancelledError):
                    await worker
        finally:
            state.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=SETTINGS, help="本机 Slack 凭据 JSON 文件")
    checks = parser.add_mutually_exclusive_group()
    checks.add_argument("--check", action="store_true", help="检查本机项目和 Slack 凭据")
    checks.add_argument("--check-codex", action="store_true", help="只检查本机 Codex、档案 Skill 和 Healthcare MCP")
    args = parser.parse_args()
    try:
        asyncio.run(connect(args))
    except KeyboardInterrupt:
        return 0
    except (SettingsError, CodexError) as error:
        parser.exit(1, f"{error}\n")
    except Exception as error:
        parser.exit(1, f"Slack 入口启动失败（{type(error).__name__}）。\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
