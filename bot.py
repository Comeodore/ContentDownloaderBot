"""Telegram bot: send a link, get the video back.

With the local Bot API server it runs in path mode: files land in a directory
shared with the server, which gets a path instead of bytes (up to 2 GB).
"""
from __future__ import annotations

import asyncio
import contextlib
import functools
import glob
import json
import logging
import os
import random
import re
import shutil
import signal
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from aiogram import Bot, Dispatcher, F, html
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import CommandStart
from aiogram.types import (
    CallbackQuery,
    Chat,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    InputMediaVideo,
    LinkPreviewOptions,
    Message,
    ReplyParameters,
    Update,
)

import downloader
import inbox
import watch
from config import Config, load_config
from heartbeat import beat

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("videobot")

HEARTBEAT_FILE = "/tmp/heartbeat"

dp = Dispatcher()
# First, so the owner's replies to watch videos don't reach the link handler.
watch.register(dp)

WELCOME = (
    "👋 Hi! Send me a link and I'll send back the video or photos:\n\n"
    "• TikTok — videos without watermark, photo slideshows as a video with their music\n"
    "• Instagram — public Reels, posts, carousels\n"
    "• YouTube — Shorts, videos and clips\n"
    "• Threads — public videos, photos, carousels\n"
    "• X (Twitter) — public posts: videos, photos, GIFs, Spaces\n\n"
    "✂️ To cut clips, add timecodes after the link:\n"
    "<code>&lt;link&gt; 1:00-1:10, 2:10-2:55</code>\n"
    # "30 min" is MAX_CUT_SECONDS.
    "Each range comes back as a separate video (up to 30 min in total)."
)

# The bot's Telegram profile, synced on start by _sync_profile.
BOT_NAME = "Content Downloader"
BOT_SHORT_DESCRIPTION = (
    "Send a link — get the video, photos or slideshow from TikTok, Instagram, "
    "YouTube, Threads and X. No watermark."
)
BOT_DESCRIPTION = (
    "Downloads videos and posts from TikTok, Instagram, YouTube, Threads and X — "
    "just send a link.\n\n"
    "• TikTok — videos without watermark, photo slideshows as a video with their music\n"
    "• Instagram — public Reels, posts, carousels\n"
    "• YouTube — Shorts, videos and clips\n"
    "• Threads — public videos, photos, carousels\n"
    "• X (Twitter) — public posts: videos, photos, GIFs, Spaces\n\n"
    "✂️ Cut clips: add timecodes after the link, e.g. 1:00-1:10, 2:10-2:55"
)

@dp.message(CommandStart())
async def cmd_start(message: Message) -> None:
    await message.answer(WELCOME)


@dp.message(F.document)
async def handle_cookies_upload(message: Message, config: Config) -> None:
    """The owner sends cookies.txt as a document; it's merged in live."""
    if not config.owner_id or not message.from_user or message.from_user.id != config.owner_id:
        logger.info("Ignored for %s: a document, only the owner's cookies are taken", _who(message))
        return
    doc = message.document
    name = (doc.file_name or "").lower()
    if not (name.endswith(".txt") or "cookie" in name):
        await message.answer("That doesn't look like cookies.txt — send a .txt cookies file.")
        return
    if not config.cookies_file:
        await message.answer("COOKIES_FILE isn't set in .env — nowhere to save it.")
        return
    if (doc.file_size or 0) > 1_000_000:
        await message.answer("That file is too big for a cookies.txt (limit 1 MB).")
        return
    upload = config.cookies_file + ".upload"
    try:
        await message.bot.download(doc, destination=upload)
        os.chmod(upload, 0o600)
        domains = downloader.merge_cookies_file(upload, config.cookies_file)
        if not domains:
            await message.answer(
                "No cookie lines found in that file — nothing changed. "
                "Export in <b>Netscape</b> (cookies.txt) format, not JSON."
            )
            return
        os.chmod(config.cookies_file, 0o600)
        text = "✅ Cookies updated for: " + html.quote(", ".join(domains))
        if unused := downloader.unused_cookie_sites(domains):
            text += ("\n⚠️ Not used: " + html.quote(", ".join(unused))
                     + " — the bot downloads Instagram, Threads and X without an account.")
        await message.answer(text)
        logger.info("Cookies updated by owner %s: %s", _who(message), ", ".join(domains))
    except Exception:  # noqa: BLE001
        logger.exception("Couldn't save cookies")
        await message.answer("❌ Couldn't save the cookies — check the bot logs.")
    finally:
        try:
            os.remove(upload)
        except OSError:
            pass


# Timecode ranges: "1:00-1:10", "1:02:03-1:02:30", "5-30". The edge guards keep
# "2024-2025" from reading as a 0:24–3:22 clip.
_RANGE_RE = re.compile(
    r"(?<![\d:])(\d{1,3}(?::\d{2}){0,2})\s*[-–—]\s*(\d{1,3}(?::\d{2}){0,2})(?![\d:])")
MAX_CLIPS = 20
# Clip seconds per message: pieces are encoded on the mini-PC's CPU, and the bot
# is public.
MAX_CUT_SECONDS = 30 * 60


def _ts_to_sec(ts: str) -> int:
    sec = 0
    for part in ts.split(":"):
        sec = sec * 60 + int(part)
    return sec


def _fmt_ts(sec: int) -> str:
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _parse_ranges(text: str, url: str) -> tuple[list[tuple[int, int]], list[str]]:
    """(valid ranges, rejected strings with start >= end)."""
    # Without the URL, so digits in it (a dash in a YouTube ID) aren't ranges.
    cleaned = (text or "").replace(url, " ") if url else (text or "")
    ranges, rejected = [], []
    for m in _RANGE_RE.finditer(cleaned):
        start, end = _ts_to_sec(m.group(1)), _ts_to_sec(m.group(2))
        if end > start:
            ranges.append((start, end))
        else:
            rejected.append(m.group(0).strip())
    return ranges, rejected


def _looks_like_timecodes(text: str) -> bool:
    """Whether the text has mm:ss, i.e. the user meant timecodes."""
    return bool(re.search(r"\d{1,2}:\d{2}", text or ""))


@dp.message(F.text)
async def handle_link(message: Message, config: Config) -> None:
    url = downloader.extract_url(message.text)
    if not url:
        logger.info("Rejected for %s: not a link", _who(message))
        await message.answer("That doesn't look like a link 🤔 Send me a video link.")
        return

    if not downloader.is_supported(url):
        logger.info("Rejected for %s: %s — not a supported link", _who(message), url)
        await message.answer(
            "This link isn't supported. Send a link to a single video or post "
            "from TikTok, YouTube, Instagram, Threads or X."
        )
        return

    ranges, rejected = _parse_ranges(message.text, url)
    cleaned = (message.text or "").replace(url, " ")
    if ranges:
        await _handle_cut(message, config, url, ranges, rejected)
    elif rejected or _looks_like_timecodes(cleaned):
        # Timecodes were meant but none parsed: don't download the whole video.
        logger.info("Rejected for %s: %s — unreadable timecodes", _who(message), url)
        await message.answer(
            "⚠️ I couldn't read those timecodes. Use e.g. "
            "<code>1:00-1:10, 2:10-2:55</code> — format mm:ss, start before end."
        )
    else:
        await _handle_full(message, config, url)


# Request directories left behind by a killed process (restart, OOM) are swept
# on start: they can hold gigabytes.
STALE_WORK_DIR_AGE = 6 * 3600


def _sweep_stale_work_dirs(config: Config) -> None:
    now = time.time()
    removed = 0
    for prefix in ("vdl_", "cut_", "watch_"):
        for path in glob.glob(os.path.join(config.download_dir, prefix + "*")):
            if not os.path.isdir(path):
                continue
            try:
                # Fresh ones may belong to a second running instance.
                if now - os.path.getmtime(path) < STALE_WORK_DIR_AGE:
                    continue
            except OSError:
                continue
            shutil.rmtree(path, ignore_errors=True)
            removed += 1
    if removed:
        logger.info("Removed stale download dirs: %d", removed)


# Concurrent requests: encoding loads the mini-PC's 4 cores; the rest queue.
MAX_PARALLEL_JOBS = 3
_job_slots = asyncio.Semaphore(MAX_PARALLEL_JOBS)
# Requests in progress or queued; the scheduled restart waits for zero.
_jobs_in_flight = 0


# Animated custom emoji at the end of a status; they work while the bot's owner
# has Telegram Premium. They must come from the bot's pack
# contentdl_loading_by_comeodore_download_bot, which has needs_repainting:
# non-repainted white dots (5981246029926764162) vanish in the light theme.
# The pack also holds an arc spinner (5424626441687968723).
_SPINNER_IDS = (
    "5438353462108662341",  # dots
)


def _spinner() -> str:
    # ⏳ shows in notifications and the chat list.
    return f'<tg-emoji emoji-id="{random.choice(_SPINNER_IDS)}">⏳</tg-emoji>'


async def _send_status(message: Message, text: str) -> Message:
    """Sends a status, without custom emoji if Telegram rejects them (no Premium)."""
    try:
        return await message.answer(text)
    except TelegramBadRequest:
        logger.warning("Telegram rejected the status's custom emoji, sending without")
        return await message.answer(re.sub(r"<tg-emoji[^>]*>(.*?)</tg-emoji>", r"\1", text))


@contextlib.asynccontextmanager
async def _job(status: Message, working_text: str):
    """A request slot; the status says so while waiting."""
    global _jobs_in_flight
    _jobs_in_flight += 1
    try:
        queued = _job_slots.locked()
        if queued:
            await _safe_edit(status, f"Waiting in line — other downloads are running {_spinner()}")
        async with _job_slots:
            if queued:
                await _safe_edit(status, working_text)
            yield
    finally:
        _jobs_in_flight -= 1


@contextlib.asynccontextmanager
async def _background_slot():
    """A request slot for downloads nobody is waiting on (the watch queue's)."""
    global _jobs_in_flight
    _jobs_in_flight += 1
    try:
        async with _job_slots:
            yield
    finally:
        _jobs_in_flight -= 1


def _who(message: Message) -> str:
    """The user's id and @username for the logs: "42 @bob", or "42" without a username."""
    user = message.from_user
    if not user:
        return "?"
    username = getattr(user, "username", None)
    return f"{user.id} @{username}" if username else str(user.id)


# ── Request log: one line for every update the bot gets, before any handler ──


def _quote(text: str) -> str:
    """Users' text for a log line: JSON-quoted, so a newline in it can't start a
    line that looks like the bot's own (the Grafana dashboard parses those)."""
    return json.dumps(text, ensure_ascii=False)


def _sender(event) -> str:
    user = getattr(event, "from_user", None) or getattr(event, "user", None)
    if user:
        return f"{user.id} @{user.username}" if user.username else str(user.id)
    chat = getattr(event, "sender_chat", None) or getattr(event, "actor_chat", None)
    if chat:
        return f"chat {chat.id}" + (f" @{chat.username}" if chat.username else "")
    return "?"


def _describe_message(message: Message) -> str:
    what = [getattr(message.content_type, "value", str(message.content_type))]
    if message.forward_origin:
        what.insert(0, "forwarded")
    if message.reply_to_message:
        what.append(f"replying to {message.reply_to_message.message_id}")
    if doc := message.document:
        what.append(f"{_quote(doc.file_name or '')} ({doc.file_size or 0} bytes)")
    if text := message.text or message.caption:
        what.append(_quote(text))
    return " ".join(what)


def _request_line(update: Update) -> str:
    """'Request <update id> from <id @username>[ in <chat type> <chat id>]: <what>'."""
    kind = update.event_type
    event = update.event
    line = f"Request {update.update_id} from {_sender(event)}"
    chat = getattr(event, "chat", None) or getattr(getattr(event, "message", None), "chat", None)
    if chat and chat.type != "private":
        line += f" in {chat.type} {chat.id}"
    if isinstance(event, Message):
        what = _describe_message(event)
        if kind != "message":
            what = f"{kind.replace('_', ' ')}: {what}"
    elif kind == "callback_query":
        what = f"button {_quote(event.data or '')}"
        if isinstance(event.message, Message):
            what += f" under message {event.message.message_id}"
    elif kind == "message_reaction":
        emoji = [getattr(r, "emoji", None) or getattr(r, "custom_emoji_id", None) or r.type
                 for r in event.new_reaction]
        what = f"reaction {_quote(' '.join(emoji))} on message {event.message_id}"
    else:
        what = kind.replace("_", " ")
    return f"{line}: {what}"


@dp.update.outer_middleware()
async def _log_request(handler, update: Update, data: dict):
    try:
        logger.info("%s", _request_line(update))
    except Exception:  # noqa: BLE001  (an odd update must still be handled)
        logger.warning("Request %s: couldn't describe it", update.update_id, exc_info=True)
    return await handler(update, data)


# For failures the developer has to fix: every failure is reported to the owner.
_NOTIFIED = "The developer has already been notified."
_STANDARD_ERROR = "Couldn't download this — something went wrong on my side. " + _NOTIFIED


def _user_text(e: downloader.DownloadError) -> str:
    """The reason if it's the user's to deal with, else the standard reply."""
    return str(e) if e.user_side else _STANDARD_ERROR


# Telegram sometimes fails an upload on its own side ("Bad Request: internal
# Server Error during file upload", 2026-11-11); the same file went through 8 s
# later. Such a send is retried after these pauses, in seconds.
UPLOAD_RETRY_DELAYS = (3, 10, 30)
_TELEGRAM_SLOW = "Telegram is having issues — the upload will take a bit longer"
_TELEGRAM_DOWN = ("Telegram isn't accepting the file — the problem is on Telegram's side. "
                  "Try again in a few minutes.")


def _is_telegram_glitch(e: BaseException) -> bool:
    """A send Telegram failed on its own side, worth repeating."""
    return isinstance(e, TelegramAPIError) and "internal server error" in str(e).lower()


async def _upload(send, on_glitch=None):
    """Awaits send(), calling it again after Telegram's own failures.

    send makes a new request each call; it's repeated alone, so the messages
    already sent for a post aren't sent twice. on_glitch() runs before each retry.
    """
    for delay in (*UPLOAD_RETRY_DELAYS, None):
        try:
            return await send()
        except TelegramAPIError as e:
            if delay is None or not _is_telegram_glitch(e):
                raise
            logger.warning("Telegram failed the upload on its side, retrying in %d s: %s",
                           delay, e)
            if on_glitch:
                await on_glitch()
            await asyncio.sleep(delay)


def _slow_upload_notice(status: Message):
    """An on_glitch for _upload that tells the user once, in the status."""
    shown = False

    async def notice() -> None:
        nonlocal shown
        if not shown:
            shown = True
            await _safe_edit(status, f"{_TELEGRAM_SLOW} {_spinner()}")
    return notice


def _log_failure(message: Message, url: str, error: str, cause: str | None = None,
                 exc_info: bool = False) -> None:
    """One line per failure the user saw; the Grafana dashboard parses it.

    Format: "Download failed for <id> [@username]: <url> — <error> | cause: <cause>",
    where error is the bot's diagnosis and cause the raw yt-dlp text or exception.
    """
    line = f"Download failed for {_who(message)}: {url} — {error}"
    if cause and cause not in error:
        line += " | cause: " + " ".join(cause.split())
    logger.log(logging.ERROR if exc_info else logging.INFO, line, exc_info=exc_info)


def _log_delivery(message: Message, url: str, queue: float, fetch: float, convert: float,
                  upload: float, total: float) -> None:
    """Where a delivered download's time went, in seconds; the Grafana dashboard parses it.

    Format: "Delivered to <id> [@username]: <url> — queue Q s, fetch F s, convert C s,
    upload U s, total T s". queue is the status message and the wait for a free
    slot, fetch extraction and download, convert the re-encoding for Telegram.
    """
    logger.info("Delivered to %s: %s — queue %.1f s, fetch %.1f s, convert %.1f s, "
                "upload %.1f s, total %.1f s",
                _who(message), url, queue, fetch, convert, upload, total)


# callback_data of the fallback button under a report that couldn't be queued.
_CLAUDE_BUTTON = "claude"


def _user_ref(user) -> str:
    """The user as a clickable name, @username and id."""
    if not user:
        return "?"
    name = " ".join(filter(None, (getattr(user, "first_name", None),
                                  getattr(user, "last_name", None)))) or str(user.id)
    ref = html.quote(name)
    if isinstance(user.id, int):
        ref = f'<a href="tg://user?id={user.id}">{ref}</a>'
    if getattr(user, "username", None):
        ref += f" @{html.quote(user.username)}"
    return f"{ref} ({html.quote(str(user.id))})"


def _failure_report(message: Message, url: str, error: str, cause: str | None) -> str:
    lines = ["❌ <b>Download failed</b>",
             f"<b>User:</b> {_user_ref(message.from_user)}",
             f"<b>Link:</b> {html.quote(url)}",
             f"<b>Error:</b> {html.quote(error)}"]
    if cause and cause not in error:
        lines.append(f"<b>Cause:</b> <code>{html.quote(' '.join(cause.split())[:1500])}</code>")
    return "\n".join(lines)


def _origin(message: Message, url: str,
            ranges: list[tuple[int, int]] | None) -> dict | None:
    """What resend() needs to deliver a failed request once it's fixed: the user's
    chat and message, the link and the clip ranges that failed. None for the watch
    queue, which retries on its own."""
    chat_id = getattr(getattr(message, "chat", None), "id", None)
    message_id = getattr(message, "message_id", None)
    if not (isinstance(chat_id, int) and isinstance(message_id, int)):
        return None
    user_id = getattr(message.from_user, "id", None)
    return {"chat_id": chat_id, "message_id": message_id,
            "user_id": user_id if isinstance(user_id, int) else None,
            "url": url, "ranges": [list(r) for r in ranges] if ranges else None}


async def _failure(message: Message, config: Config, url: str, error: str,
                   cause: str | None = None, exc_info: bool = False,
                   user_side: bool = False, report: bool = True,
                   ranges: list[tuple[int, int]] | None = None) -> None:
    """Logs a failure the user saw, reports it to the owner and queues it for Claude.

    Claude's worker answers under the report when it's done and, once a fix makes
    the link work, resends it to the user (ranges: the clips that failed).
    report=False only logs it: a post closed to guests (DownloadError.guest_wall).
    """
    _log_failure(message, url, error, cause, exc_info=exc_info)
    if not report or not config.owner_id:
        return
    text = _failure_report(message, url, error, cause)
    text += "\n\n🤖 <i>Sent to Claude automatically</i>"
    if user_side:
        text += "<i>; looks like the user's side</i>"
    try:
        sent = await message.bot.send_message(
            config.owner_id, text, link_preview_options=LinkPreviewOptions(is_disabled=True))
    except Exception:  # noqa: BLE001
        logger.exception("Couldn't send the failure report")
        return
    try:
        logger.info("Report queued for Claude: %s",
                    inbox.add(config, sent.chat.id, sent.message_id, sent.text or text,
                              origin=_origin(message, url, ranges)))
    except OSError:
        logger.exception("Couldn't queue the report for Claude")
        with contextlib.suppress(Exception):
            await sent.edit_reply_markup(reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="🛠 Send to Claude", callback_data=_CLAUDE_BUTTON)]]))


@dp.callback_query(F.data == _CLAUDE_BUTTON)
async def handle_send_to_claude(callback: CallbackQuery, config: Config) -> None:
    """The owner queues a failure report for Claude; the button works only for them."""
    msg = callback.message
    if (not config.owner_id or callback.from_user.id != config.owner_id
            or not isinstance(msg, Message) or not msg.text):
        await callback.answer()
        return
    try:
        rid = inbox.add(config, msg.chat.id, msg.message_id, msg.text)
    except OSError:
        logger.exception("Couldn't queue the report for Claude")
        await callback.answer("Couldn't queue it, see the bot logs.", show_alert=True)
        return
    logger.info("Report queued for Claude: %s", rid)
    await msg.edit_text(msg.html_text + "\n\n📨 <i>Sent to Claude</i>",
                        link_preview_options=LinkPreviewOptions(is_disabled=True))
    await callback.answer("Sent to Claude")


async def _report_download_error(
    message: Message, status: Message, config: Config, url: str,
    e: downloader.DownloadError, ranges: list[tuple[int, int]] | None = None,
) -> None:
    """Logs a download error, reports it to the owner and shows it to the user."""
    await _failure(message, config, url, str(e), downloader.error_detail(e),
                   user_side=e.user_side, report=not e.guest_wall, ranges=ranges)
    await status.edit_text(f"❌ {html.quote(_user_text(e))}")


async def _handle_full(message: Message, config: Config, url: str) -> None:
    # One status for download and upload, no percentages: small files finished
    # before the second edit, and in path mode the upload isn't visible to the bot.
    started = time.monotonic()
    working_text = f"Downloading {_spinner()}"
    status = await _send_status(message, working_text)

    async with _job(status, working_text):
        slot = time.monotonic()
        os.makedirs(config.download_dir, exist_ok=True)
        work_dir = tempfile.mkdtemp(prefix="vdl_", dir=config.download_dir)
        try:
            try:
                result = await downloader.download(url, config, work_dir)
            except downloader.DownloadError as e:
                await _report_download_error(message, status, config, url, e)
                return
            except Exception as e:  # noqa: BLE001
                await _failure(message, config, url, "Unexpected error",
                               downloader.error_detail(e), exc_info=True)
                await status.edit_text("❌ " + _STANDARD_ERROR)
                return
            fetched = time.monotonic()
            logger.info("Downloaded for %s: %s — %d file(s), %.1f MB", _who(message), url,
                        len(result.items), result.total_size / 1024 / 1024)

            try:
                await _send_media(message, result, url, on_glitch=_slow_upload_notice(status))
                await status.delete()
            except Exception as e:  # noqa: BLE001
                await _failure(message, config, url, "Telegram didn't accept the file",
                               downloader.error_detail(e), exc_info=True)
                await status.edit_text(
                    "❌ " + (_TELEGRAM_DOWN if _is_telegram_glitch(e) else _STANDARD_ERROR))
                return
            done = time.monotonic()
            _log_delivery(message, url, queue=slot - started,
                          fetch=fetched - slot - result.convert_seconds,
                          convert=result.convert_seconds, upload=done - fetched,
                          total=done - started)
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)


async def _handle_cut(
    message: Message, config: Config, url: str,
    ranges: list[tuple[int, int]], rejected: list[str] | None = None,
) -> None:
    ranges = ranges[:MAX_CLIPS]
    if rejected:
        await message.answer(
            "⚠️ Skipped these — the start isn't before the end: " + ", ".join(rejected)
        )
    total = sum(end - start for start, end in ranges)
    if total > MAX_CUT_SECONDS:
        logger.info("Rejected for %s: %s — %s of clips, over the %s limit", _who(message), url,
                    _fmt_ts(total), _fmt_ts(MAX_CUT_SECONDS))
        await message.answer(
            f"⚠️ That's {_fmt_ts(total)} of clips in total — I cut up to "
            f"{_fmt_ts(MAX_CUT_SECONDS)} per message."
        )
        return
    working_text = f"Cutting {len(ranges)} clip(s) {_spinner()}"
    status = await _send_status(message, working_text)

    async with _job(status, working_text):
        os.makedirs(config.download_dir, exist_ok=True)
        work_dir = tempfile.mkdtemp(prefix="cut_", dir=config.download_dir)
        try:
            try:
                result = await downloader.download_clips(url, config, work_dir, ranges)
            except downloader.DownloadError as e:
                await _report_download_error(message, status, config, url, e, ranges)
                return
            except Exception as e:  # noqa: BLE001
                await _failure(message, config, url, "Unexpected error",
                               downloader.error_detail(e), exc_info=True, ranges=ranges)
                await status.edit_text("❌ " + _STANDARD_ERROR)
                return
            logger.info("Cut for %s: %s — %d of %d clip(s)", _who(message), url,
                        len(result.clips), len(ranges))

            vdur = result.duration
            sent = 0
            on_glitch = _slow_upload_notice(status)
            for i, (start, end) in enumerate(ranges):  # sent in order
                label = f"{_fmt_ts(start)}–{_fmt_ts(end)}"
                if vdur and start >= vdur:
                    await message.answer(
                        f"⏭ {label}: skipped, the video is only {_fmt_ts(vdur)} long"
                    )
                    continue
                clip = result.clips.get(i)
                if clip is None:
                    error = (result.errors.get(i)
                             or downloader.DownloadError("couldn't process this piece"))
                    await _failure(message, config, url, f"{label}: {error}",
                                   user_side=error.user_side, report=not error.guest_wall,
                                   ranges=[(start, end)])
                    text = str(error) if error.user_side else f"{error}. {_NOTIFIED}"
                    await message.answer(f"❌ {label}: {html.quote(text)}")
                    continue
                try:
                    await _send_clip(message, clip, label, on_glitch)
                    sent += 1
                except Exception as e:  # noqa: BLE001
                    await _failure(message, config, url,
                                   f"{label}: Telegram didn't accept this clip",
                                   downloader.error_detail(e), exc_info=True,
                                   ranges=[(start, end)])
                    reason = (_TELEGRAM_DOWN if _is_telegram_glitch(e)
                              else f"Telegram didn't accept this clip. {_NOTIFIED}")
                    await message.answer(f"❌ {label}: {reason}")

            if sent:
                await status.delete()
            else:
                await _safe_edit(status, "❌ Couldn't produce any clips.")
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)


async def _send_clip(message: Message, clip: downloader.MediaItem, label: str,
                     on_glitch=None) -> Message:
    return await _upload(functools.partial(
        message.answer_video,
        video=FSInputFile(clip.path, filename="clip.mp4"),
        caption=label,
        duration=clip.duration,
        width=clip.width,
        height=clip.height,
        supports_streaming=True,
    ), on_glitch)


# Resending a request that failed on the bot's side, once a fix makes it work
# (the Claude worker runs `inbox.py resend <id>`).
_FIXED_NOTE = ("Earlier you ran into a download error with this link — {url}\n"
               "✅ The bug was fixed automatically by a Claude agent. Your download is below.")


def _origin_ranges(origin: dict) -> list[tuple[int, int]]:
    return [(int(start), int(end)) for start, end in origin.get("ranges") or []]


async def refetch(config: Config, origin: dict):
    """Downloads a failed request's link again; nothing reaches the user yet.

    Returns (work_dir, result) for resend(); the caller removes work_dir. Raises
    DownloadError if it still fails, a cut included: all its clips or nothing.
    """
    url, ranges = origin["url"], _origin_ranges(origin)
    if not downloader.is_supported(url):
        raise downloader.DownloadError("not a link the bot supports")
    os.makedirs(config.download_dir, exist_ok=True)
    work_dir = tempfile.mkdtemp(prefix="cut_" if ranges else "vdl_", dir=config.download_dir)
    try:
        if not ranges:
            return work_dir, await downloader.download(url, config, work_dir)
        result = await downloader.download_clips(url, config, work_dir, ranges)
        for i, (start, end) in enumerate(ranges):
            if i not in result.clips and not (result.duration and start >= result.duration):
                raise result.errors.get(i) or downloader.DownloadError(
                    f"{_fmt_ts(start)}–{_fmt_ts(end)}: couldn't cut this piece")
        return work_dir, result
    except BaseException:
        shutil.rmtree(work_dir, ignore_errors=True)
        raise


async def resend(tg: Bot, origin: dict, result) -> int:
    """Sends refetch()'s result to the user who saw the request fail, under a note
    replying to their message. Returns the number of messages sent."""
    chat_id, url = origin["chat_id"], origin["url"]
    reply = None
    if origin.get("message_id"):
        reply = ReplyParameters(message_id=origin["message_id"], allow_sending_without_reply=True)
    await tg.send_message(chat_id, _FIXED_NOTE.format(url=html.quote(url)),
                          reply_parameters=reply,
                          link_preview_options=LinkPreviewOptions(is_disabled=True))
    # _send_media and _send_clip answer into a message's chat.
    chat = Message(message_id=origin.get("message_id") or 0, date=datetime.now(timezone.utc),
                   chat=Chat(id=chat_id, type="private")).as_(tg)
    ranges = _origin_ranges(origin)
    if not ranges:
        return len(await _send_media(chat, result, url)) + 1
    sent = 1
    for i, (start, end) in enumerate(ranges):
        if clip := result.clips.get(i):
            await _send_clip(chat, clip, f"{_fmt_ts(start)}–{_fmt_ts(end)}")
            sent += 1
    return sent


def _chunks(items: list, n: int):
    for i in range(0, len(items), n):
        yield items[i : i + n]


# Telegram counts the caption limit in UTF-16 code units, not characters.
CAPTION_LIMIT = 1024


def _truncate_utf16(text: str, limit: int = CAPTION_LIMIT) -> str:
    units = 0
    for i, ch in enumerate(text):
        units += 2 if ord(ch) > 0xFFFF else 1
        if units > limit - 1:  # room for "…"
            return text[:i] + "…"
    return text


def _caption_for(result: downloader.DownloadResult, use_title: bool = True) -> str | None:
    """The post text for the caption: description, else (use_title) title."""
    text = (result.description or "").strip() or (use_title and (result.title or "").strip())
    if not text or text == "video":
        return None
    return html.quote(_truncate_utf16(text))


async def _send_media(message: Message, result: downloader.DownloadResult, url: str,
                      caption: str | None = None,
                      disable_notification: bool | None = None,
                      on_glitch=None) -> list[Message]:
    """Sends the result into the message's chat; returns the messages sent.

    Each send is retried after Telegram's own failures (see _upload)."""
    quiet = {"disable_notification": disable_notification}
    # Without a caption given, only Threads and X get the post text: elsewhere
    # descriptions are mostly hashtags. An X post without text gets none (its
    # title is just the author's name).
    site = downloader.site_of(url)
    if caption is None and site in ("threads", "twitter"):
        caption = _caption_for(result, use_title=site == "threads")
    visual = [it for it in result.items if not it.is_audio]
    sent: list[Message] = []

    # Albums of up to 10; the caption on the first item shows under the album.
    for chunk in _chunks(visual, 10):
        if len(chunk) == 1:
            sent.append(await _upload(functools.partial(
                _send_single, message, chunk[0], caption, disable_notification), on_glitch))
            caption = None
            continue
        media = []
        for it in chunk:
            f = FSInputFile(it.path)
            media.append(
                InputMediaVideo(media=f, caption=caption, supports_streaming=True)
                if it.is_video
                else InputMediaPhoto(media=f, caption=caption)
            )
            caption = None
        sent.extend(await _upload(functools.partial(
            message.answer_media_group, media=media, **quiet), on_glitch))

    # TikTok slideshow music, when the slideshow video couldn't be made: audio
    # can't join a photo album, so it follows alone.
    for it in result.items:
        if it.is_audio:
            sent.append(await _upload(functools.partial(
                message.answer_audio,
                audio=FSInputFile(it.path, filename="music" + os.path.splitext(it.path)[1]),
                caption=caption,
                title=it.title,
                performer=it.performer,
                duration=it.duration,
                **quiet,
            ), on_glitch))
            caption = None
    return sent


async def _send_single(
    message: Message, it: downloader.MediaItem, caption: str | None = None,
    disable_notification: bool | None = None,
) -> Message:
    if it.is_animation:
        return await message.answer_animation(
            animation=FSInputFile(it.path, filename="animation.mp4"),
            caption=caption,
            duration=it.duration,
            width=it.width,
            height=it.height,
            disable_notification=disable_notification,
        )
    if it.is_video:
        return await message.answer_video(
            video=FSInputFile(it.path, filename="video.mp4"),
            caption=caption,
            duration=it.duration,
            width=it.width,
            height=it.height,
            supports_streaming=True,
            disable_notification=disable_notification,
        )
    return await message.answer_photo(photo=FSInputFile(it.path), caption=caption,
                                      disable_notification=disable_notification)


async def _safe_edit(status: Message, text: str) -> None:
    try:
        await status.edit_text(text)
    except Exception:  # noqa: BLE001  (not modified / rate limit)
        pass


# Set by _heartbeat each turn, checked by the watchdog thread.
_loop_tick = {"t": time.monotonic()}
# Seconds without a tick that mean the loop hung (heartbeat runs every 30 s).
LOOP_STALL_LIMIT = 180
# Own thread for monitor pushes: the default pool is busy with downloads.
_beat_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="heartbeat")


async def _heartbeat() -> None:
    """Every 30 s: watchdog tick, HEALTHCHECK file, monitor push.

    All from the event loop, so a hung loop stops them all.
    """
    loop = asyncio.get_running_loop()
    while True:
        _loop_tick["t"] = time.monotonic()
        try:
            with open(HEARTBEAT_FILE, "w") as f:
                f.write(str(int(time.time())))
        except OSError:
            pass
        # Not awaited: a slow monitor mustn't stall the loop; beat() swallows errors.
        loop.run_in_executor(_beat_pool, lambda: beat("polling alive", service_id="contentdl-bot"))
        await asyncio.sleep(30)


def _start_watchdog() -> None:
    """Exits the process if the event loop hangs.

    Docker doesn't restart unhealthy containers, only exited ones.
    """
    def check() -> None:
        while True:
            time.sleep(30)
            stalled = time.monotonic() - _loop_tick["t"]
            if stalled > LOOP_STALL_LIMIT:
                logger.critical("Event loop stalled for %.0f s, restarting the process", stalled)
                os._exit(1)

    threading.Thread(target=check, name="watchdog", daemon=True).start()


async def _sync_profile(bot: Bot) -> None:
    """Syncs the bot's name and descriptions with BOT_NAME/BOT_*DESCRIPTION.

    Only what differs is set: setMyName is tightly rate-limited and the bot
    restarts daily. Failures don't stop the start.
    """
    try:
        if (await bot.get_my_name()).name != BOT_NAME:
            await bot.set_my_name(name=BOT_NAME)
            logger.info("Bot name updated: %s", BOT_NAME)
        if (await bot.get_my_description()).description != BOT_DESCRIPTION:
            await bot.set_my_description(description=BOT_DESCRIPTION)
            logger.info("Bot description updated")
        if (await bot.get_my_short_description()).short_description != BOT_SHORT_DESCRIPTION:
            await bot.set_my_short_description(short_description=BOT_SHORT_DESCRIPTION)
            logger.info("Bot short description updated")
    except Exception:  # noqa: BLE001
        logger.warning("Couldn't update the bot profile", exc_info=True)


# How long the scheduled restart waits for idle before restarting anyway.
RESTART_IDLE_WAIT = 3600


async def _scheduled_restart(hours: int) -> None:
    """Every `hours` hours, SIGTERMs the process once idle, so the entrypoint
    updates yt-dlp on restart. A restart mid-download would leave the user with
    an endless "Downloading", hence the wait (up to RESTART_IDLE_WAIT).
    """
    if hours <= 0:
        return
    await asyncio.sleep(hours * 3600)
    deadline = time.monotonic() + RESTART_IDLE_WAIT
    while _jobs_in_flight and time.monotonic() < deadline:
        await asyncio.sleep(10)
    if _jobs_in_flight:
        logger.warning("Scheduled restart: never idle, interrupting %d request(s)",
                       _jobs_in_flight)
    logger.info("Scheduled restart (%d h) to update yt-dlp, sending SIGTERM", hours)
    os.kill(os.getpid(), signal.SIGTERM)


async def main() -> None:
    config = load_config()

    session = None
    if config.is_local_server:
        # is_local: aiogram sends the server a file path instead of uploading.
        api_server = TelegramAPIServer.from_base(config.telegram_api_base, is_local=True)
        session = AiohttpSession(api=api_server)
        logger.info("Local Bot API server (path mode): %s", config.telegram_api_base)

    bot = Bot(
        token=config.bot_token,
        session=session,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )

    dp["config"] = config

    os.makedirs(config.download_dir, exist_ok=True)
    _sweep_stale_work_dirs(config)

    logger.info("Bot started. Downloads: %s | owner: %s", config.download_dir, config.owner_id)

    bg = [
        asyncio.create_task(_heartbeat()),
        asyncio.create_task(_scheduled_restart(config.auto_update_hours)),
    ]
    _start_watchdog()
    watch.setup(bot, config, failure=_failure, send_media=_send_media, slot=_background_slot)
    # Keep updates sent while the bot was down (restart, deploy).
    await bot.delete_webhook(drop_pending_updates=False)
    await _sync_profile(bot)
    try:
        await dp.start_polling(bot)
    finally:
        for t in bg:
            t.cancel()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logger.info("Stopped.")
