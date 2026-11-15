"""X (Twitter): the yt-dlp override, error wording, captions and GIFs."""
import asyncio
import json
import re

import pytest
import yt_dlp
from yt_dlp.utils import ExtractorError

import bot
import downloader as d
import yt_dlp_plugins.extractor.twitter_extras as tw

POST = "https://x.com/someone/status/100"


def photo(n, url=None, **kw):
    return {"type": "photo", "id_str": f"p{n}", "url": f"https://t.co/p{n}",
            "media_url_https": url or f"https://pbs.twimg.com/media/Abc{n}.jpg", **kw}


def video(n, kind="video", **kw):
    return {"type": kind, "id_str": f"v{n}", "url": f"https://t.co/v{n}",
            "media_url_https": f"https://pbs.twimg.com/thumb/{n}.jpg",
            "video_info": {"duration_millis": 1500, "variants": [
                {"content_type": "video/mp4", "bitrate": 832000,
                 "url": f"https://video.twimg.com/vid/480x360/{n}.mp4"}]}, **kw}


def status(media=(), text="hello https://t.co/p1", **kw):
    return {"full_text": text, "user": {"name": "Some One", "screen_name": "someone"},
            "extended_entities": {"media": list(media)}, **kw}


@pytest.fixture
def ie(monkeypatch):
    """The override with _extract_status answering the given status."""
    def make(st):
        extractor = tw._TwitterIE(yt_dlp.YoutubeDL({"quiet": True}))
        monkeypatch.setattr(extractor, "_extract_status", lambda twid: st)
        return extractor
    return make


# ── the override ────────────────────────────────────────────────────────────

def test_override_is_allowed_and_generic_is_not():
    names = [tw._TwitterIE.IE_NAME, "twitter:spaces", "twitter:broadcast"]
    for name in names:
        assert any(re.fullmatch(p, name, re.IGNORECASE) for p in d._ALLOWED_EXTRACTORS), name
    for name in ("twitter:shortener", "twitter:card", "twitter:amplify"):
        assert not any(re.fullmatch(p, name, re.IGNORECASE) for p in d._ALLOWED_EXTRACTORS)


def test_photo_url_asks_for_the_largest_jpeg():
    assert tw._photo_url({"media_url_https": "https://pbs.twimg.com/media/FIgET-Wa_U.png"}) \
        == "https://pbs.twimg.com/media/FIgET-Wa_U?format=jpg&name=4096x4096"
    assert tw._photo_url({"media_url_https": "https://evil.example/media/x.jpg"}) is None
    assert tw._photo_url({}) is None


def test_mixed_post_keeps_the_order_and_flags_the_gif(ie):
    st = status([photo(1), video(2), video(3, "animated_gif")])
    info = ie(st)._real_extract(POST)
    assert info["_type"] == "playlist"
    entries = info["entries"]
    assert [e["id"] for e in entries] == ["p1", "v2", "v3"]
    assert entries[0]["formats"] == [{
        "format_id": "photo", "ext": "jpg",
        "url": "https://pbs.twimg.com/media/Abc1?format=jpg&name=4096x4096"}]
    assert entries[1]["formats"][0]["url"].endswith("/2.mp4")
    assert entries[1]["duration"] == 1.5
    assert "videobot_animation" not in entries[1]
    assert entries[2]["videobot_animation"] is True
    assert info["description"] == "hello"


def test_single_media_is_not_a_playlist(ie):
    info = ie(status([photo(1)]))._real_extract(POST)
    assert info["id"] == "p1" and info["display_id"] == "100"
    assert info["title"] == "Some One - hello"


def test_quoted_and_card_media_follow_the_posts_own(ie):
    card = {"type": "image_carousel_website",
            "media_entities": {"c1": photo("c1"), "c2": photo("c2")},
            "component_objects": {"details_1": {"data": {}},
                                  "swipeable_media_1": {"data": {"media_list": [
                                      {"id": "c2"}, {"id": "c1"}]}}}}
    st = status([photo(1)], quoted_status={"extended_entities": {"media": [video(2)]}},
                card={"name": "unified_card", "binding_values": {
                    "unified_card": {"type": "STRING", "string_value": json.dumps(card)}}})
    entries = ie(st)._real_extract(POST)["entries"]
    assert [e["id"] for e in entries] == ["p1", "v2", "pc2", "pc1"]


def test_text_only_post(ie):
    with pytest.raises(ExtractorError, match="has no photo or video"):
        ie(status([], text="just words https://t.co/x",
                  entities={"urls": [{"url": "https://t.co/x",
                                      "expanded_url": "https://www.youtube.com/@channel"}]}
                  ))._real_extract(POST)


def test_space_card_is_followed_other_links_are_not(ie):
    space = {"name": "3691233323:audiospace", "binding_values": {
        "id": {"type": "STRING", "string_value": "1OwxWwQOPlNxQ"}}}
    result = ie(status([], card=space))._real_extract(POST)
    assert result["_type"] == "url" and result["url"] == "https://x.com/i/spaces/1OwxWwQOPlNxQ"
    assert result["ie_key"] == "TwitterSpaces"
    player = {"name": "player", "binding_values": {
        "player_url": {"type": "STRING", "string_value": "https://www.youtube.com/embed/x"}}}
    with pytest.raises(ExtractorError, match="has no photo or video"):
        ie(status([], card=player))._real_extract(POST)


def test_geo_blocked_media(ie):
    blocked = video(1, ext_media_availability={"status": "Unavailable", "reason": "Geoblocked"})
    with pytest.raises(ExtractorError, match="not available in your country"):
        ie(status([blocked]))._real_extract(POST)
    gone = photo(1, ext_media_availability={"status": "Unavailable", "reason": "Copyright"})
    with pytest.raises(ExtractorError, match="no longer available"):
        ie(status([gone]))._real_extract(POST)
    # The rest of the post still comes.
    entries = ie(status([blocked, photo(2)]))._real_extract(POST)
    assert entries["id"] == "p2"


@pytest.mark.parametrize("st, text", [
    # Escaped, reply mentions cut, links expanded, media links dropped.
    ({"full_text": "@a @b Tom &amp; Jerry https://t.co/l https://t.co/p1",
      "display_text_range": [6, 40],
      "entities": {"urls": [{"url": "https://t.co/l", "expanded_url": "https://ex.com/a"}]}},
     "Tom & Jerry https://ex.com/a"),
    # A long post: the note's text, not the 280-character cut, and not unescaped.
    ({"full_text": "Texas A&amp;M short… https://t.co/n",
      "videobot_note": {"text": "Texas A&M full &amp; long https://t.co/z",
                        "entity_set": {"urls": [{"url": "https://t.co/z",
                                                 "expanded_url": "https://ex.com/z"}]}}},
     "Texas A&M full &amp; long https://ex.com/z"),
    # Syndication answers carry "text".
    ({"text": "plain"}, "plain"),
    ({}, ""),
])
def test_post_text(st, text):
    assert tw._post_text(st, [photo(1)]) == text


def _graphql(result):
    return {"tweetResult": {"result": result} if result is not None else {}}


@pytest.mark.parametrize("result, match", [
    (None, "does not exist"),                                   # deleted or made up
    ({"__typename": "TweetTombstone"}, "hidden from logged-out"),  # age-restricted
    ({"__typename": "TweetUnavailable", "reason": "Suspended"}, "no longer available"),
])
def test_graphql_refusals(result, match):
    extractor = tw._TwitterIE(yt_dlp.YoutubeDL({"quiet": True}))
    with pytest.raises(ExtractorError, match=match):
        extractor._graphql_to_legacy(_graphql(result), "100")


def test_graphql_keeps_the_note_of_the_post_and_its_retweet():
    def note(text):
        return {"note_tweet_results": {"result": {"text": text}}}
    result = {"__typename": "TweetWithVisibilityResults", "tweet": {
        "note_tweet": note("long one"),
        "legacy": {"full_text": "short", "retweeted_status_result": {"result": {
            "__typename": "Tweet", "legacy": {"full_text": "rt short"},
            "note_tweet": note("rt long")}}}}}
    extractor = tw._TwitterIE(yt_dlp.YoutubeDL({"quiet": True}))
    st = extractor._graphql_to_legacy(_graphql(result), "100")
    assert st["videobot_note"]["text"] == "long one"
    assert st["retweeted_status"]["videobot_note"]["text"] == "rt long"


# ── what the user sees ──────────────────────────────────────────────────────

NSFW = ("ERROR: [twitter+videobot] 100: NSFW tweet requires authentication. Use "
        "--cookies-from-browser or --cookies for the authentication. See  https://github.com/yt-dlp")
PROTECTED = ("ERROR: [twitter+videobot] 100: You are not authorized to view this protected tweet. "
             "Use --cookies-from-browser or --cookies for the authentication.")
TOMBSTONE = ("ERROR: [twitter+videobot] 100: This post is hidden from logged-out visitors. "
             "Use --cookies-from-browser or --cookies for the authentication.")


@pytest.mark.parametrize("raw", [NSFW, PROTECTED, TOMBSTONE])
def test_closed_to_guests(raw):
    e = d._as_download_error(Exception(raw), "twitter")
    assert e.guest_wall and e.user_side and not e.auth
    assert str(e).startswith("X shows this post only to signed-in users")


@pytest.mark.parametrize("raw, message, user_side", [
    ("ERROR: [twitter+videobot] 100: This post does not exist: deleted, or a wrong link",
     "This video is no longer available — deleted or private.", True),
    ("ERROR: [twitter+videobot] 100: This X post has no photo or video",
     "This post is text only — no photo or video in it.", True),
    ("ERROR: [twitter+videobot] 100: This media is not available in your country (geo restriction)",
     "This video isn't available in the country where the bot runs.", True),
    # A rate limit is the bot's problem: reported, not taken for a guest wall.
    ("ERROR: [twitter+videobot] 100: Error(s) while querying API: Rate limit exceeded", None, False),
])
def test_other_x_errors(raw, message, user_side):
    e = d._as_download_error(Exception(raw), "twitter")
    assert not e.guest_wall and e.user_side == user_side
    if message:
        assert str(e) == message


def test_x_never_gets_cookies(config, cookie_file, tmp_path):
    from conftest import cookie
    cfg = config(cookie_file(cookie(".x.com", "auth_token")))
    opts = d._build_opts(cfg, str(tmp_path / "%(id)s"), POST, str(tmp_path))
    assert "cookiefile" not in opts and opts["noplaylist"] is False


def test_gif_becomes_an_animation(config, tmp_path, monkeypatch):
    def fake_extract(opts, url):
        for name in ("001-p1.jpg", "002-v2.mp4", "003-v3.mp4"):
            (tmp_path / name).write_bytes(b"x")
        return {"id": "100", "description": "hi", "entries": [
            {"id": "p1"}, {"id": "v2"}, {"id": "v3", "videobot_animation": True}]}
    monkeypatch.setattr(d, "_extract_info", fake_extract)
    monkeypatch.setattr(d, "_ensure_telegram_playable", lambda path: path)
    monkeypatch.setattr(d, "_probe_video", lambda path: {})
    result = d._download_blocking(POST, config(), str(tmp_path))
    assert [(i.is_video, i.is_animation) for i in result.items] == [
        (False, False), (True, False), (True, True)]


class _Chat:
    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        async def answer(**kwargs):
            self.calls.append((name, kwargs.get("caption"), kwargs.get("media")))
            return name
        return answer


def _result(*items, description="", title="Some One"):
    return d.DownloadResult(items=list(items), description=description, title=title)


def test_x_caption_is_the_text_and_never_the_title():
    gif = d.MediaItem(path="a.mp4", is_video=True, is_animation=True)
    chat = _Chat()
    asyncio.run(bot._send_media(chat, _result(gif, description="hi <b>"), POST))
    assert chat.calls == [("answer_animation", "hi &lt;b&gt;", None)]
    chat = _Chat()
    asyncio.run(bot._send_media(chat, _result(gif), POST))
    assert chat.calls == [("answer_animation", None, None)]


def test_gif_in_an_album_goes_as_a_video():
    from aiogram.types import InputMediaVideo
    gif = d.MediaItem(path="a.mp4", is_video=True, is_animation=True)
    pic = d.MediaItem(path="b.jpg", is_video=False)
    chat = _Chat()
    asyncio.run(bot._send_media(chat, _result(pic, gif, description="hi"), POST))
    [(name, _, media)] = chat.calls
    assert name == "answer_media_group" and isinstance(media[1], InputMediaVideo)
    assert media[0].caption == "hi"
