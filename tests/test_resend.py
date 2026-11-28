"""A request that failed on the bot's side is resent to its user once a fix makes it work."""
import asyncio
import glob
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import bot
import downloader
import inbox
import watch
from test_upload_retry import FakeMessage

IG = "https://www.instagram.com/p/DgOGQoJM4t1/"
YT = "https://www.youtube.com/watch?v=abc"


def user_message(chat_id=42, message_id=7):
    """A user's message in their chat with the bot; its bot accepts the owner's reports."""
    sent = []

    async def send_message(*_args, **_kwargs):
        sent.append(SimpleNamespace(chat=SimpleNamespace(id=1), message_id=100 + len(sent),
                                    text="❌ Download failed …"))
        return sent[-1]
    return SimpleNamespace(chat=SimpleNamespace(id=chat_id), message_id=message_id,
                           from_user=SimpleNamespace(id=chat_id, first_name="Ann", username=None),
                           bot=SimpleNamespace(send_message=AsyncMock(side_effect=send_message)))


def queued(cfg, url=IG, ranges=None, **kw):
    asyncio.run(bot._failure(user_message(**kw), cfg, url, "Unexpected error", ranges=ranges))
    return inbox.pending(cfg)[-1]


def test_the_request_names_the_users_message_and_link(config):
    req = queued(config())
    assert req["origin"] == {"chat_id": 42, "message_id": 7, "user_id": 42, "url": IG,
                             "ranges": None}
    assert req["chat_id"] == 1  # the report's chat stays the owner's


def test_a_cut_keeps_its_ranges(config):
    assert queued(config(), YT, ranges=[(0, 5), (10, 15)])["origin"]["ranges"] == \
        [[0, 5], [10, 15]]


def test_the_watch_queue_has_nothing_to_resend(config):
    cfg = config()
    asyncio.run(bot._failure(SimpleNamespace(from_user=watch.CHANNEL, bot=user_message().bot),
                             cfg, IG, "Unexpected error"))
    assert "origin" not in inbox.pending(cfg)[0]


def test_a_failed_clip_queues_only_its_own_range(monkeypatch, config):
    async def download_clips(url, cfg, work_dir, ranges):
        return downloader.ClipsResult(duration=60, clips={
            0: downloader.MediaItem(path="c0.mp4", is_video=True)},
            errors={1: downloader.DownloadError("couldn't cut this piece")})

    seen = []

    async def failure(message, cfg, url, error, cause=None, **kw):
        seen.append(kw.get("ranges"))

    monkeypatch.setattr(downloader, "download_clips", download_clips)
    monkeypatch.setattr(bot, "_failure", failure)
    asyncio.run(bot._handle_cut(FakeMessage(), config(), YT, [(0, 5), (10, 15)]))
    assert seen == [[(10, 15)]]


@pytest.fixture
def telegram(monkeypatch):
    """What resend sends: the note through the bot, the download through _send_media/_send_clip."""
    tg = SimpleNamespace(send_message=AsyncMock(), session=SimpleNamespace(close=AsyncMock()),
                         media=AsyncMock(return_value=["photo"]), clip=AsyncMock())
    monkeypatch.setattr(inbox, "_bot", lambda config, **kw: tg)
    monkeypatch.setattr(bot, "_send_media", tg.media)
    monkeypatch.setattr(bot, "_send_clip", tg.clip)
    return tg


def downloads(monkeypatch, error=None):
    """downloader.download writes a photo into its work dir, or raises error."""
    async def download(url, cfg, work_dir):
        if error:
            raise error
        path = os.path.join(work_dir, "p.jpg")
        open(path, "wb").close()
        return downloader.DownloadResult(items=[downloader.MediaItem(path=path, is_video=False)])
    monkeypatch.setattr(downloader, "download", download)


def work_dirs(cfg):
    return glob.glob(os.path.join(cfg.download_dir, "*_*"))


def test_resend_replies_to_the_user_with_the_download(monkeypatch, config, telegram):
    cfg = config()
    rid = queued(cfg)["id"]
    downloads(monkeypatch)
    assert asyncio.run(inbox.resend(cfg, rid)) == 2
    args, kwargs = telegram.send_message.await_args
    assert args[0] == 42 and IG in args[1] and "bug was fixed" in args[1]
    assert kwargs["reply_parameters"].message_id == 7
    chat, result, url = telegram.media.await_args.args
    assert chat.chat.id == 42 and url == IG and len(result.items) == 1
    assert inbox.load(cfg, rid)["resent_at"]
    assert work_dirs(cfg) == []
    telegram.session.close.assert_awaited_once()


def test_resend_happens_once(monkeypatch, config, telegram):
    cfg = config()
    rid = queued(cfg)["id"]
    downloads(monkeypatch)
    asyncio.run(inbox.resend(cfg, rid))
    with pytest.raises(inbox.CantResend, match=rid):
        asyncio.run(inbox.resend(cfg, rid))
    assert telegram.send_message.await_count == 1


def test_a_second_report_of_the_same_message_is_not_resent_again(monkeypatch, config, telegram):
    cfg = config()
    first = queued(cfg)["id"]
    second = queued(cfg)["id"]  # e.g. the same failure reported twice
    downloads(monkeypatch)
    asyncio.run(inbox.resend(cfg, first))
    inbox.move(cfg, first, "done")
    with pytest.raises(inbox.CantResend, match=first):
        asyncio.run(inbox.resend(cfg, second))
    assert telegram.send_message.await_count == 1


def test_nothing_reaches_the_user_while_it_still_fails(monkeypatch, config, telegram):
    cfg = config()
    rid = queued(cfg)["id"]
    downloads(monkeypatch, downloader.DownloadError("still broken"))
    with pytest.raises(downloader.DownloadError):
        asyncio.run(inbox.resend(cfg, rid))
    telegram.send_message.assert_not_awaited()
    assert "resent_at" not in inbox.load(cfg, rid)
    assert work_dirs(cfg) == []


def test_requests_without_a_user_message_are_refused(config, telegram):
    cfg = config()
    rid = inbox.add(cfg, 1, 5, "❌ Download failed")
    with pytest.raises(inbox.CantResend):
        asyncio.run(inbox.resend(cfg, rid))
    telegram.send_message.assert_not_awaited()


def test_only_supported_links_are_fetched(monkeypatch, config, telegram):
    cfg = config()
    rid = queued(cfg, url="http://192.168.0.1/")["id"]
    downloads(monkeypatch, AssertionError("must not download"))
    with pytest.raises(downloader.DownloadError):
        asyncio.run(inbox.resend(cfg, rid))
    telegram.send_message.assert_not_awaited()


def clips(monkeypatch, result):
    async def download_clips(url, cfg, work_dir, ranges):
        return result
    monkeypatch.setattr(downloader, "download_clips", download_clips)


def test_a_cut_resends_its_clips(monkeypatch, config, telegram):
    cfg = config()
    rid = queued(cfg, YT, ranges=[(10, 15)])["id"]
    clip = downloader.MediaItem(path="c.mp4", is_video=True)
    clips(monkeypatch, downloader.ClipsResult(duration=60, clips={0: clip}))
    assert asyncio.run(inbox.resend(cfg, rid)) == 2
    chat, sent, label = telegram.clip.await_args.args
    assert chat.chat.id == 42 and sent is clip and label == "0:10–0:15"
    telegram.media.assert_not_awaited()


def test_a_cut_is_resent_whole_or_not_at_all(monkeypatch, config, telegram):
    cfg = config()
    rid = queued(cfg, YT, ranges=[(0, 5), (10, 15)])["id"]
    clips(monkeypatch, downloader.ClipsResult(duration=60, clips={
        0: downloader.MediaItem(path="c.mp4", is_video=True)},
        errors={1: downloader.DownloadError("couldn't cut this piece")}))
    with pytest.raises(downloader.DownloadError, match="couldn't cut"):
        asyncio.run(inbox.resend(cfg, rid))
    telegram.send_message.assert_not_awaited()
    assert work_dirs(cfg) == []
