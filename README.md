# 家庭健康助手

从这个仓库启动 Codex，即可为自己或家人咨询、记档和查询历史。首次启动时，在 Codex 的信任提示中确认信任这个仓库，以便加载项目的 Healthcare MCP 和健康子 Agent。

请在 macOS 或 Linux 环境中使用，包括 Windows 上的 WSL。档案脚本使用 POSIX 文件锁。需要已登录的 Codex CLI、uv 和 Python 3.11 或以上版本。在仓库根目录同步依赖并启动。

```sh
uv sync --locked
codex
```

医学咨询需要在启动 Codex 的环境中提供已开通 Healthcare 的项目 `OPENAI_API_KEY`。Codex 请求确认 Healthcare 调用时，确认本次调用即可。如将密钥保存在 Git 已忽略的 `.env.local` 中，用以下命令加载文件并启动。

```sh
uv run --no-project --env-file .env.local -- codex
```

医学咨询时，Healthcare MCP 会把问题和获授权用于本次咨询的必要档案摘要发送到 OpenAI Responses API。

可以直接说「我是合成甲，2026 年 3 月 6 日早上头疼」「上次那场头疼到第二天才好」「过去我头疼了几次」或「聊聊妈妈」。清楚且可供后续咨询使用的事实会在当轮记入本机的 `private/health-records.md`，该目录已被 Git 忽略。在新会话里说明要查哪位成员，就能接着查看档案。需要委派时，可以说「请让 `health` 子 Agent 查一下合成甲最近一次的头痛记录」。

本地测试使用 `uv run --locked python -m unittest discover -s tests`。合成档案的 Codex 会话验收使用 `python3 tests/verify_codex_workspace.py -v`，需要可用的 Codex 登录。验收会将新建的临时 Git 仓库标记为受信任项目。
