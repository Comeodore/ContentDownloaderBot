"""Override of yt-dlp's X (Twitter) post extractor: photos, GIFs, the full text.

It replaces TwitterIE (named "twitter+videobot"); Spaces and broadcasts stay
yt-dlp's.

yt-dlp takes only videos from a post: photos drop out, and a photo-only post
fails with "No video could be found". Here every media item comes in the post's
order (photos as JPEG up to 4096 px, videos, GIFs), then the quoted post's, then
a website card's (unified_card). GIFs are flagged `videobot_animation` so the bot
sends them as animations.

Links aren't followed. With no media yt-dlp opens the first link in the text on
any site it has an extractor for (a YouTube channel link would pull a whole
playlist). Here such a post is "text only"; only Space and broadcast cards,
which stay on x.com, are followed.

Guest answers (verified 2026-11-15 on gallery-dl's and yt-dlp's test posts): a
deleted or made-up post comes back as an empty result, which yt-dlp reported as
"No video could be found"; an age-restricted one as a TweetTombstone with no
text; geo-blocked media as ext_media_availability Unavailable/Geoblocked, its
URLs answering 403. A long post (note tweet) has its full text only in
note_tweet; legacy full_text is cut at 280 and HTML-escaped.

The bot runs X as a guest only (downloader._GUEST_ONLY_SITES).
"""
import html
import json
import re

from yt_dlp.extractor.twitter import TwitterBroadcastIE, TwitterIE, TwitterSpacesIE
from yt_dlp.utils import (
    ExtractorError,
    float_or_none,
    int_or_none,
    str_or_none,
    traverse_obj,
    truncate_string,
    unified_timestamp,
)

# X serves any photo as JPEG up to 4096 px. For a JPEG upload that's the original
# file (same bytes as name=orig); a PNG comes converted, which keeps it under
# Telegram's 10 MB photo limit.
_PHOTO_QUERY = '?format=jpg&name=4096x4096'
_PHOTO_URL_RE = re.compile(r'(https://pbs\.twimg\.com/media/[\w-]+)(?:\.\w+)?')


def _photo_url(media):
    url = media.get('media_url_https') or ''
    m = _PHOTO_URL_RE.fullmatch(url)
    return m.group(1) + _PHOTO_QUERY if m else None


def _note(result):
    """The note_tweet of a long post ({text, entity_set}), or None."""
    result = result or {}
    if result.get('__typename') == 'TweetWithVisibilityResults':
        result = result.get('tweet') or {}
    return traverse_obj(result, ('note_tweet', 'note_tweet_results', 'result', {dict}))


def _post_text(status, media):
    """The text as X shows it: no leading reply mentions, no media links, links expanded."""
    note = status.get('videobot_note')
    if note and note.get('text'):
        text = note['text']
        urls = traverse_obj(note, ('entity_set', 'urls', ..., {dict}))
    else:
        text = traverse_obj(status, (('full_text', 'text'), {str}), get_all=False) or ''
        # The range starts after "@a @b " in a reply; its end is left alone, the
        # indices may not count emoji the way Python does.
        start = int_or_none(traverse_obj(status, ('display_text_range', 0))) or 0
        text = html.unescape(text[start:])
        urls = traverse_obj(status, ('entities', 'urls', ..., {dict}))
    for u in urls:
        if u.get('url'):
            text = text.replace(u['url'], u.get('expanded_url') or u['url'])
    for m in media:
        if m.get('url'):
            text = text.replace(m['url'], '')
    return text.strip()


def _card_media(status):
    """Media of a website/app card (unified_card) in the card's order."""
    card = status.get('card') or {}
    if (card.get('name') or '').split(':')[-1] != 'unified_card':
        return []
    raw = traverse_obj(card, ('binding_values', 'unified_card', 'string_value', {str}))
    try:
        unified = json.loads(raw or '{}')
    except json.JSONDecodeError:
        return []
    media = unified.get('media_entities') or {}
    order = []
    for comp in (unified.get('component_objects') or {}).values():
        data = comp.get('data') or {}
        order += [data.get('id'), *traverse_obj(data, ('media_list', ..., 'id'))]
    ids = [i for i in order if i in media] or list(media)
    return [media[i] for i in dict.fromkeys(ids) if isinstance(media[i], dict)]


def _available(media):
    return traverse_obj(media, ('ext_media_availability', 'status')) != 'Unavailable'


class _TwitterIE(TwitterIE, plugin_name='videobot'):
    def _graphql_to_legacy(self, data, twid):
        result = traverse_obj(data, ('tweetResult', 'result', {dict})) or {}
        if not result:
            raise ExtractorError('This post does not exist: deleted, or a wrong link', expected=True)
        typename = result.get('__typename')
        if typename == 'TweetTombstone' and not traverse_obj(result, ('tombstone', 'text', 'text')):
            self.raise_login_required('This post is hidden from logged-out visitors')
        if typename == 'TweetUnavailable' and result.get('reason') == 'Suspended':
            raise ExtractorError('This post is no longer available: its account is suspended',
                                 expected=True)
        status = super()._graphql_to_legacy(data, twid)
        if note := _note(result):
            status['videobot_note'] = note
        inner = result.get('tweet') if typename == 'TweetWithVisibilityResults' else result
        retweeted = traverse_obj(inner, ('legacy', 'retweeted_status_result', 'result', {dict}))
        if (note := _note(retweeted)) and isinstance(status.get('retweeted_status'), dict):
            status['retweeted_status']['videobot_note'] = note
        return status

    def _media_entry(self, media, twid):
        media_id = str_or_none(media.get('id_str') or media.get('id')) or twid
        kind = media.get('type')
        if kind == 'photo':
            url = _photo_url(media)
            if not url:
                return None
            return {
                'id': media_id,
                'formats': [{'format_id': 'photo', 'url': url, 'ext': 'jpg'}],
            }
        if kind not in ('video', 'animated_gif'):
            return None
        formats = []
        for variant in traverse_obj(media, ('video_info', 'variants', ..., {dict})):
            formats.extend(self._extract_variant_formats(variant, twid)[0])
        if not formats:
            return None
        entry = {
            'id': media_id,
            'formats': formats,
            'duration': float_or_none(traverse_obj(media, ('video_info', 'duration_millis')), 1000),
            'thumbnail': media.get('media_url_https'),
            # yt-dlp's choice: the HTTP mp4s carry no codec.
            '_format_sort_fields': ('res', 'proto:m3u8', 'br', 'size'),
        }
        if kind == 'animated_gif':
            entry['videobot_animation'] = True
        return entry

    def _linked_stream(self, status):
        """A Space or broadcast the post's card points to, as a url result, or None."""
        card = status.get('card') or {}
        name = (card.get('name') or '').split(':')[-1]
        values = card.get('binding_values') or {}

        def value(key):
            v = values.get(key) or {}
            return v.get(f'{str(v.get("type")).lower()}_value')

        if name == 'broadcast':
            url, ie = value('broadcast_url'), TwitterBroadcastIE
        elif name == 'audiospace' and value('id'):
            url, ie = f'https://x.com/i/spaces/{value("id")}', TwitterSpacesIE
        else:
            return None
        return self.url_result(url, ie) if isinstance(url, str) and ie.suitable(url) else None

    def _real_extract(self, url):
        twid = self._match_id(url)
        status = self._extract_status(twid)

        own = traverse_obj(status, ('extended_entities', 'media', ..., {dict}))
        media = [*own, *traverse_obj(status, ('quoted_status', 'extended_entities', 'media', ..., {dict})),
                 *_card_media(status)]
        entries = [e for m in media if _available(m) and (e := self._media_entry(m, twid))]

        text = _post_text(status, own)
        user = status.get('user') or {}
        uploader = user.get('name')
        title = truncate_string(re.sub(r'\s+', ' ', text), left=72)
        info = {
            'title': ' - '.join(filter(None, (uploader, title))) or f'X post {twid}',
            'description': text,
            'uploader': uploader,
            'uploader_id': user.get('screen_name'),
            'timestamp': unified_timestamp(status.get('created_at')),
        }

        if not entries:
            if any(traverse_obj(m, ('ext_media_availability', 'reason')) == 'Geoblocked' for m in media):
                raise ExtractorError('This media is not available in your country (geo restriction)',
                                     expected=True)
            if media:
                raise ExtractorError('This media is no longer available', expected=True)
            if stream := self._linked_stream(status):
                return stream
            raise ExtractorError('This X post has no photo or video', expected=True)
        if len(entries) == 1:
            return {**info, **entries[0], 'display_id': twid}
        return self.playlist_result(
            [{**info, **e, 'display_id': twid} for e in entries], twid, info['title'], text,
            uploader=uploader, uploader_id=info['uploader_id'], timestamp=info['timestamp'])
