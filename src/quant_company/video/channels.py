"""The YouTube channels the briefing videos are made for.

뭐든story (@anything-story) is the channel of record: every episode and Shorts is written, checked, delivered and
measured for it. Since 2026-12-09 (owner) each delivered episode and Shorts is rendered once more for 그래서, 오늘장
(@sotodaysmarket) from the same script, voice and pictures; only the channel's marks change: its name and logo on
screen, its spoken greeting in the opening, its bar on the thumbnail, and the series name, closing lines, tags and
playlist of the upload copy (video/copies.py). The owner uploads that copy there by hand; analytics reads 뭐든story only.

A render learns its channel from job['channel'] (absent: 뭐든story)."""

MAIN = 'anything'
ENDCARD = '오늘 영상이 도움이 되셨다면 구독과 좋아요, 알림 설정 부탁드려요.'
CHANNELS = {
    MAIN: {
        'name': '뭐든story', 'logo': 'logo_mark.png',
        # 'say' is what the speech model reads ('story' in Korean letters, so it is not read as English), 'show' the
        # caption (owner, 2026-10-19 and 2026-11-10).
        'greeting': {'say': '안녕하세요, 뭐든 스토리입니다.', 'show': '안녕하세요, 뭐든story입니다.'},
        'series': '오늘의 증시story', 'collection': '증시story',
        'closing': '증시story에서 그 앞뒤 이야기를 함께 짚어봅니다.',
        'signature': '세상의 뭐든, 이야기로 만나다. 뭐든story.',
        'base_tags': ('#증시story', '#뭐든story'), 'fixed_tags': ('증시story', '뭐든story'),
        'playlist': None,  # settings.video_playlist_url
        'file_tag': ''},
    # The briefings' own channel from 2026-11-04 to 11-10, with its marks of then (owner, 2026-12-09: the same
    # template, only 뭐든story changed to 그래서, 오늘장; the November logo; "안녕하세요, 그래서, 오늘장입니다.").
    'sotodaysmarket': {
        'name': '그래서, 오늘장', 'logo': 'brand_mark.svg',
        'greeting': {'say': '안녕하세요, 그래서, 오늘장입니다.', 'show': '안녕하세요, 그래서, 오늘장입니다.'},
        'series': '그래서, 오늘장', 'collection': '그래서, 오늘장',
        'closing': '그래서, 오늘장에서 그 앞뒤 이야기를 함께 짚어봅니다.',
        'signature': '그래서, 오늘장 · 매 거래일 아침과 장 마감 뒤에 만나요.',
        'base_tags': ('#그래서오늘장', '#오늘장'), 'fixed_tags': ('그래서 오늘장', '그래서오늘장'),
        'playlist': 'https://www.youtube.com/playlist?list=PLAMiTJ2pkjHY',
        'file_tag': '_그래서오늘장'},
}


def key_of(job):
    key = (job or {}).get('channel') or MAIN
    if key not in CHANNELS:
        raise ValueError(f'Unknown channel {key!r}')
    return key


def of(job):
    """The channel a render is for (job['channel'], else 뭐든story)."""
    return CHANNELS[key_of(job)]


def brand_lines(key=MAIN):
    """The channel's fixed opening and closing (owner, 2026-10-19): the same line, voice and picture in every episode.
    The renderer adds them around the written plan. The closing line names no channel, so every channel shares its
    recording. Under the name the opening shows the series, unless the series is the name itself."""
    channel = CHANNELS[key]
    series = channel['series'] if channel['series'] != channel['name'] else ''
    return {'sting': {**channel['greeting'], 'lead': 0.25, 'tail': 0.45, 'min': 2.0,
                      'data': {'title': channel['name'], 'series': series}},
            'endcard': {'say': ENDCARD, 'show': ENDCARD, 'lead': 0.3, 'tail': 1.0, 'min': 4.5,
                        'data': {'title': channel['name']}}}
