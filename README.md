# 家庭健康助手

从这个仓库启动 Codex，即可为自己或家人咨询、记档和查询历史。首次启动时，在 Codex 的信任提示中确认信任这个仓库，以便加载项目的 Healthcare MCP 和健康子 Agent。

请在 macOS 或 Linux 环境中使用，包括 Windows 上的 WSL。档案脚本使用 POSIX 文件锁。需要已登录的 Codex CLI、uv 和 Python 3.11 或以上版本。在仓库根目录同步依赖并启动。

```sh
uv sync --locked
codex
```

医学咨询需要在启动 Codex 的环境中提供已开通 Healthcare 的项目 `OPENAI_API_KEY`。项目配置已默认允许调用 `consult_healthcare`，无需每次确认。如将密钥保存在 Git 已忽略的 `.env.local` 中，用以下命令加载文件并启动。

```sh
uv run --no-project --env-file .env.local -- codex
```

医学咨询时，Healthcare MCP 会先通过 `gpt-6-luna`（`/v1/decisions`）评估问题的风险与复杂度，再把问题和获授权用于本次咨询的必要档案摘要发送到 OpenAI Responses API：一般医学咨询路由至 `gpt-6.2-sol-healthcare`，高风险/复杂临床推理或路由异常时自动使用 `gpt-6.2-astra-healthcare`。

可以直接说「我是合成甲，2026 年 3 月 6 日早上头疼」「上次那场头疼到第二天才好」「过去我头疼了几次」或「聊聊妈妈」。清楚且可供后续咨询使用的事实会在当轮记入本机的 `private/health-records.md`，该目录已被 Git 忽略。在新会话里说明要查哪位成员，就能接着查看档案。需要委派时，可以说「请让 `health` 子 Agent 查一下合成甲最近一次的头痛记录」。

## 在 Slack 里咨询

工作区成员可以私聊 Slack 应用，或在公开频道、私密频道及多人私聊中 `@应用` 提问、记档、查询历史、上传报告或委派健康子 Agent。在已建立的线程内回复可以续聊，另发一条私聊消息或在频道顶层重新 `@应用` 会开启新的 Codex 会话。Slack 和本地 Codex 使用同一份健康档案，同一套本机 Codex 权限和工具。

1. 在目标工作区用仓库的 Manifest 创建并安装一个 Slack 应用。创建带 `connections:write` 的 App-Level Token（`xapp-`），并从 OAuth & Permissions 取得 Bot User OAuth Token（`xoxb-`）。 [Slack 应用管理](https://api.slack.com/apps) · [应用 Manifest](config/slack-manifest.json)
2. 创建 `~/.config/home-doctor/slack.json`，填入实际工作区 ID、本人 Slack 成员 ID 及令牌。用 `chmod 600 ~/.config/home-doctor/slack.json` 设置文件权限。下列内容仅作格式示例。

   ```json
   {
     "team_id": "T123EXAMPLE",
     "owner_id": "U123EXAMPLE",
     "app_token": "xapp-填入令牌",
     "bot_token": "xoxb-填入令牌"
   }
   ```

3. 在同一台机器、同一个系统账号下完成 Codex 登录及项目的信任确认。使用 Codex CLI 0.174.0 启动 Slack 入口。已有 `OPENAI_API_KEY` 环境变量时可省略 `--env-file .env.local`。

   ```sh
   uv run --locked --extra slack --env-file .env.local python scripts/slack_gateway.py --check
   uv run --locked --extra slack --env-file .env.local python scripts/slack_gateway.py
   ```

4. 保持上面的进程运行。在 Slack 打开应用的「消息」，向它发一条测试消息。Codex 请求审批时，在线程查看操作内容并点击选择。需要补充信息时，在同一线程用文字回答。点击「停止」或在线程回复「停止」可中断本轮。

每轮可上传最多 4 个 PDF、PNG 或 JPEG 附件，每个最多 10 MB，共最多 8 张图片或 PDF 页面。PDF 需本机安装 Poppler（提供 `pdftoppm`），支持扫描件。报告图像会随本轮发送给 Codex。医学解释所用的档案背景仍由项目规则约束。Slack 根据工作区设置保留私聊消息与附件，Codex 根据本机设置保存会话。

Slack 入口按工作区授权，核验非外部共享的私聊及频道（公开、私密与多人私聊）。Codex 使用本机已保存的沙箱和审批配置。例如，本机配置授予无需确认的全盘权限时，Slack 发起的 Codex 会话也使用该权限。涉及命令执行、文件修改或工具权限的审批只可由本人（`owner_id`）在发起轮次的线程内确认。Socket Mode 走出站连接，本机无需开放入站端口。 [laowu 的接入方式](https://github.com/yunfengsa/laowu/blob/6755c75b8ab6eb290c997046363d1f2bb025b5e3/docs/slack.md) · [Codex App Server](https://learn.chatgpt.com/docs/app-server)

`--check` 校验项目配置、工作区、bot 和 App-Level Token。可用 `--check-codex` 单独检查本机 Skill 和 Healthcare MCP。连接器重启后可在线程中继续已登记的对话。离线期间的消息按 Slack 的投递规则处理。中断过的轮次可在核对档案后重新发起。

## 验证

本地测试使用 `uv run --locked python -m unittest discover -s tests`。合成档案的 Codex 会话验收使用 `python3 tests/verify_codex_workspace.py -v`，需要可用的 Codex 登录。验收会将新建的临时 Git 仓库标记为受信任项目。

Slack 桥接可以在本机用合成资料验收。以下命令使用真实的 Codex 和 Healthcare，Slack 侧由本机测试替身收发。

```sh
uv run --locked --extra slack --env-file .env.local python tests/verify_slack_workspace.py -v
```
