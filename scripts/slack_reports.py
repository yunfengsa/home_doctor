"""从已校验的私聊消息读取报告，准备 Codex 原生图像输入。"""

import asyncio
from pathlib import Path
from urllib.parse import urlsplit


MAX_FILES = 4
MAX_BYTES = 10 * 1024 * 1024
MAX_IMAGES = 8


class ReportError(RuntimeError):
    pass


def download_url(url):
    try:
        parsed = urlsplit(url)
    except (TypeError, ValueError):
        parsed = None
    if (not parsed or parsed.scheme != "https" or parsed.netloc != "files.slack.com"
            or not parsed.path.startswith("/") or parsed.fragment):
        raise ReportError("附件下载地址未通过 Slack 来源校验。")
    return url


async def download(session, url, token, destination):
    async with session.get(
        download_url(url), headers={"Authorization": f"Bearer {token}"}, allow_redirects=False,
    ) as response:
        if response.status != 200:
            raise ReportError("Slack 附件读取失败，请检查应用的 files:read 权限后重试。")
        if response.content_length and response.content_length > MAX_BYTES:
            raise ReportError("单个附件须在 10 MB 以内。")
        with destination.open("xb") as stream:
            size = 0
            async for chunk in response.content.iter_chunked(64 * 1024):
                size += len(chunk)
                if size > MAX_BYTES:
                    raise ReportError("单个附件须在 10 MB 以内。")
                stream.write(chunk)


async def report_images(path, remaining):
    with path.open("rb") as stream:
        header = stream.read(24)
    if remaining <= 0:
        raise ReportError("每轮最多读取 8 张报告图像或 PDF 页面，请拆分后重发。")
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        kind = ".png"
    elif header.startswith(b"\xff\xd8\xff"):
        kind = ".jpg"
    elif not header.startswith(b"%PDF-"):
        raise ReportError("请上传 PDF、PNG 或 JPEG 格式的报告。")
    else:
        return await render_pdf(path, remaining)
    image = path.with_suffix(kind)
    path.rename(image)
    return [image]


async def render_pdf(path, remaining):
    prefix = path.with_suffix("")
    try:
        process = await asyncio.create_subprocess_exec(
            "pdftoppm", "-png", "-scale-to", "2000", "-l", str(remaining + 1), str(path), str(prefix),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
    except FileNotFoundError:
        raise ReportError("本机缺少 Poppler 的 pdftoppm。请安装后重发 PDF，或上传报告图片。") from None
    try:
        status = await asyncio.wait_for(process.wait(), 25)
    except (TimeoutError, asyncio.CancelledError) as error:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.wait()
        if isinstance(error, asyncio.CancelledError):
            raise
        raise ReportError("PDF 转换超时，请将报告拆分为较短的 PDF。") from None
    pages = sorted(prefix.parent.glob(f"{prefix.name}-*.png"))
    if len(pages) > remaining:
        raise ReportError("每轮最多读取 8 张报告图像或 PDF 页面，请拆分后重发。")
    if status or not pages:
        raise ReportError("PDF 无法读取，请检查加密状态或上传对应页面的图片。")
    return pages


async def load_reports(directory: Path, file_ids, owner, web, token):
    from aiohttp import ClientError, ClientSession, ClientTimeout
    from slack_sdk.errors import SlackApiError

    if len(file_ids) > MAX_FILES:
        raise ReportError("每轮最多上传 4 个附件。")
    paths = []
    try:
        async with ClientSession(timeout=ClientTimeout(total=20), trust_env=False) as session:
            for index, file_id in enumerate(file_ids, 1):
                file = (await web.files_info(file=file_id)).get("file") or {}
                if file.get("id") != file_id or file.get("user") != owner or file.get("is_external"):
                    raise ReportError("请在当前对话中直接上传报告文件后重试。")
                location = file.get("url_private_download") or file.get("url_private")
                destination = directory / f"report-{index}.upload"
                await download(session, location, token, destination)
                paths.extend(await report_images(destination, MAX_IMAGES - len(paths)))
    except (ClientError, SlackApiError, TimeoutError):
        raise ReportError("Slack 附件暂时无法读取，请重发报告。") from None
    return [{"type": "localImage", "path": str(path)} for path in paths]
