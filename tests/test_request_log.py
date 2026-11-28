"""Every update the bot gets is logged on one line before any handler runs."""
import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiogram.types import Update

import bot

DATE = 1764300000
USER = {"id": 42, "is_bot": False, "first_name": "Bob", "username": "bob"}
DM = {"id": 42, "type": "private"}


def update(**event) -> Update:
    return Update.model_validate({"update_id": 7, **event})


def message(**fields) -> dict:
    return {"message_id": 5, "date": DATE, "chat": DM, "from": USER, **fields}


def test_a_text_message_is_one_line_with_the_text_quoted():
    forged = "https://vt.tiktok.com/x\n2026-11-28 10:00:00,000 | INFO | videobot | Delivered to 1"
    line = bot._request_line(update(message=message(text=forged)))
    assert "\n" not in line
    assert line == ('Request 7 from 42 @bob: text "https://vt.tiktok.com/x\\n2026-11-28 '
                    '10:00:00,000 | INFO | videobot | Delivered to 1"')


def test_any_other_message_says_what_it_is():
    line = bot._request_line(update(message=message(
        sticker={"file_id": "s", "file_unique_id": "u", "type": "regular", "width": 1,
                 "height": 1, "is_animated": False, "is_video": False})))
    assert line == "Request 7 from 42 @bob: sticker"
    line = bot._request_line(update(message=message(
        document={"file_id": "d", "file_unique_id": "u", "file_name": "cookies.txt",
                  "file_size": 12}, caption="here")))
    assert line == 'Request 7 from 42 @bob: document "cookies.txt" (12 bytes) "here"'


def test_forwards_replies_and_groups_are_named():
    line = bot._request_line(update(message=message(
        chat={"id": -5, "type": "supergroup", "title": "g"}, text="hi",
        forward_origin={"type": "hidden_user", "date": DATE, "sender_user_name": "x"},
        reply_to_message={"message_id": 3, "date": DATE, "chat": DM, "text": "a"})))
    assert line == 'Request 7 from 42 @bob in supergroup -5: forwarded text replying to 3 "hi"'


def test_buttons_reactions_and_channel_posts():
    assert bot._request_line(update(callback_query={
        "id": "c", "from": USER, "chat_instance": "i", "data": "claude",
        "message": message(text="report")})) == \
        'Request 7 from 42 @bob: button "claude" under message 5'
    assert bot._request_line(update(message_reaction={
        "chat": DM, "message_id": 9, "user": USER, "date": DATE, "old_reaction": [],
        "new_reaction": [{"type": "emoji", "emoji": "👍"}]})) == \
        'Request 7 from 42 @bob: reaction "👍" on message 9'
    channel = {"id": -100, "type": "channel", "title": "c", "username": "chan"}
    assert bot._request_line(update(channel_post={
        "message_id": 1, "date": DATE, "chat": channel, "sender_chat": channel,
        "text": "post"})) == \
        'Request 7 from chat -100 @chan in channel -100: channel post: text "post"'


def test_the_middleware_logs_then_handles(caplog):
    handler = AsyncMock(return_value="handled")
    with caplog.at_level(logging.INFO, logger="videobot"):
        result = asyncio.run(bot._log_request(handler, update(message=message(text="x")), {}))
    assert result == "handled"
    handler.assert_awaited_once()
    assert [r.getMessage() for r in caplog.records] == ['Request 7 from 42 @bob: text "x"']


def test_an_update_it_cant_describe_is_still_handled(monkeypatch, caplog):
    def broken(_update):
        raise ValueError("odd")
    monkeypatch.setattr(bot, "_request_line", broken)
    handler = AsyncMock(return_value="handled")
    with caplog.at_level(logging.INFO, logger="videobot"):
        assert asyncio.run(bot._log_request(handler, update(message=message(text="x")), {})) \
            == "handled"
    assert caplog.records[0].getMessage() == "Request 7: couldn't describe it"


def user_message(text):
    return SimpleNamespace(text=text, from_user=SimpleNamespace(id=42, username="bob"),
                           answer=AsyncMock())


def rejections(text, caplog, config):
    with caplog.at_level(logging.INFO, logger="videobot"):
        asyncio.run(bot.handle_link(user_message(text), config()))
    return [r.getMessage() for r in caplog.records]


def test_requests_answered_without_a_download_say_why(caplog, config):
    assert rejections("hello", caplog, config) == ["Rejected for 42 @bob: not a link"]
    caplog.clear()
    assert rejections("https://example.com/v", caplog, config) == \
        ["Rejected for 42 @bob: https://example.com/v — not a supported link"]
    caplog.clear()
    assert rejections("https://www.youtube.com/watch?v=abc 1:00", caplog, config) == \
        ["Rejected for 42 @bob: https://www.youtube.com/watch?v=abc — unreadable timecodes"]
