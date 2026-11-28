"""The owner's "Send to Claude" queue for failure reports.

The button under a failure report writes it to <inbox>/<id>.json. A Claude Code
session watches that dir, takes a request, fixes what it can and answers under
the report in Telegram:

    python inbox.py list
    python inbox.py take <id>
    echo "text" | python inbox.py reply <id>
    python inbox.py resend <id>
    python inbox.py done <id>

resend downloads the failed link again and, if it works now, sends it to the
user who saw the failure; at most once per request.
"""
from __future__ import annotations

import asyncio
import glob
import json
import os
import shutil
import sys
import time

from config import Config, load_config

STATES = ("", "taken", "done")  # "" = pending, in the inbox dir itself


def inbox_dir(config: Config) -> str:
    """Next to the downloads dir: on the data volume, so it outlives the container."""
    return os.path.join(os.path.dirname(os.path.abspath(config.download_dir)), "claude-inbox")


def _write(path: str, req: dict) -> None:
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(req, f, ensure_ascii=False, indent=1)
    os.replace(path + ".tmp", path)  # watchers only ever see complete *.json files


def add(config: Config, chat_id: int, message_id: int, report: str,
        origin: dict | None = None) -> str:
    """Queues a report; returns its id.

    chat_id/message_id are the report's; origin is the failed request for resend()
    (bot._origin), None when it can't be resent.
    """
    root = inbox_dir(config)
    os.makedirs(root, exist_ok=True)
    rid = f"{time.strftime('%Y%m%d-%H%M%S')}-{message_id}"
    req = {"id": rid, "chat_id": chat_id, "message_id": message_id,
           "sent_at": time.strftime("%Y-%m-%d %H:%M:%S %z"), "report": report}
    if origin:
        req["origin"] = origin
    _write(os.path.join(root, rid + ".json"), req)
    return rid


def _path(config: Config, rid: str) -> str:
    for state in STATES:
        path = os.path.join(inbox_dir(config), state, rid + ".json")
        if os.path.isfile(path):
            return path
    raise FileNotFoundError(f"no request {rid}")


def load(config: Config, rid: str) -> dict:
    with open(_path(config, rid), encoding="utf-8") as f:
        return json.load(f)


def pending(config: Config) -> list[dict]:
    reqs = []
    for path in sorted(glob.glob(os.path.join(inbox_dir(config), "*.json"))):
        with open(path, encoding="utf-8") as f:
            reqs.append(json.load(f))
    return reqs


def move(config: Config, rid: str, state: str) -> None:
    """Moves a request to "taken" or "done"."""
    target = os.path.join(inbox_dir(config), state)
    os.makedirs(target, exist_ok=True)
    os.replace(_path(config, rid), os.path.join(target, rid + ".json"))


def _bot(config: Config, **kwargs):
    from aiogram import Bot
    from aiogram.client.session.aiohttp import AiohttpSession
    from aiogram.client.telegram import TelegramAPIServer

    session = None
    if config.telegram_api_base:  # never the cloud API: the bot is logged out of it
        server = TelegramAPIServer.from_base(config.telegram_api_base, is_local=True)
        session = AiohttpSession(api=server)
    return Bot(config.bot_token, session=session, **kwargs)


async def reply(config: Config, rid: str, text: str) -> None:
    """Answers under the report in Telegram (plain text)."""
    req = load(config, rid)
    bot = _bot(config)
    try:
        await bot.send_message(req["chat_id"], text, reply_to_message_id=req["message_id"])
    finally:
        await bot.session.close()


class CantResend(Exception):
    """resend() won't send this request; the message says why."""


def _same_request(a: dict, b: dict) -> bool:
    return all(a.get(k) == b.get(k) for k in ("chat_id", "message_id", "url", "ranges"))


def _resent_already(config: Config, origin: dict) -> str | None:
    """The id of a request for the same user message that was already resent."""
    for state in STATES:
        for path in glob.glob(os.path.join(inbox_dir(config), state, "*.json")):
            with open(path, encoding="utf-8") as f:
                req = json.load(f)
            if req.get("resent_at") and _same_request(req.get("origin") or {}, origin):
                return req["id"]
    return None


async def resend(config: Config, rid: str) -> int:
    """Downloads a request's failed link again and sends it to the user who saw it
    fail; returns the number of messages sent.

    Only to the chat and only the link the bot stored with the request, at most
    once per user message. Nothing reaches the user if the download still fails
    (DownloadError) or the request can't be resent (CantResend).
    """
    import bot as botmod  # bot.py imports this module
    from aiogram.client.default import DefaultBotProperties
    from aiogram.enums import ParseMode

    req = load(config, rid)
    origin = req.get("origin")
    if not origin:
        raise CantResend("the request doesn't say which user message failed (the watch "
                         "queue, the Send to Claude button or a request from before resend)")
    if twin := _resent_already(config, origin):
        raise CantResend(f"already resent with request {twin}")
    work_dir, result = await botmod.refetch(config, origin)
    try:
        # Marked before sending: a failure halfway must not lead to a second copy.
        _write(_path(config, rid), {**load(config, rid),
                                    "resent_at": time.strftime("%Y-%m-%d %H:%M:%S %z")})
        bot = _bot(config, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
        try:
            return await botmod.resend(bot, origin, result)
        finally:
            await bot.session.close()
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def main(argv: list[str]) -> int:
    config = load_config()
    cmd, args = (argv[0], argv[1:]) if argv else ("list", [])
    if cmd == "list":
        for req in pending(config):
            print(json.dumps(req, ensure_ascii=False, indent=1))
    elif cmd in ("take", "done") and len(args) == 1:
        move(config, args[0], "taken" if cmd == "take" else "done")
    elif cmd == "reply" and len(args) == 1:
        asyncio.run(reply(config, args[0], sys.stdin.read().strip()))
    elif cmd == "resend" and len(args) == 1:
        import downloader
        req = load(config, args[0])
        try:
            sent = asyncio.run(resend(config, args[0]))
        except CantResend as e:
            print(f"not resent: {e}", file=sys.stderr)
            return 3
        except downloader.DownloadError as e:
            print(f"not resent, the download still fails: {e}", file=sys.stderr)
            return 1
        print(f"resent to chat {req['origin']['chat_id']}: {sent} message(s)")
    else:
        print(__doc__, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
