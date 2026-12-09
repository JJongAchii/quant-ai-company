"""Briefing upload copy (docs/DAILY_BRIEF_DESIGN_SPEC.md §15): fixed title prefix, description template,
chapters from the rendered timeline, references from the delivered brief body's source list, bounded tags."""

import re
from typing import Literal

from pydantic import Field, field_validator

from ..contracts import StrictModel
from .channels import CHANNELS, MAIN

# Owner decision 2026-10-10: the series name moves to the end of the title. From 2026-11-04 to 2026-11-10 the briefings
# went out on their own channel as '그래서, 오늘장'; the owner brought them back to 뭐든story on 2026-11-10.
#   PM: '<key number/stock + question or next-session point> | <M월 D일> 마감 · 오늘의 증시story'
#   AM: '<one overnight number + one of today's events> | <M월 D일> 아침 · 오늘의 증시story'
SERIES = '오늘의 증시story'
OLD_SERIES = '그래서, 오늘장'
EDITION_WORD = {'am': '아침', 'close': '마감'}
SUFFIX_MAX = len(' | 12월 31일 마감 · ' + SERIES)
SUFFIX = re.compile(r' \| (\d{1,2})월 (\d{1,2})일 (아침|마감) · ' + re.escape(SERIES) + '$')
# No buy/sell instruction anywhere in the copy.
INSTRUCTION = re.compile(r'매수하세요|매도하세요|사세요|파세요|사야 (?:할|합)|팔아야|매수 추천|매도 추천|지금 사|담으세요|담아야|손절하|강력 매수|강력 매도')


def closing(key=MAIN):
    return ('──────────\n\n'
            '오늘 시장에 무슨 일이 있었는지,\n'
            '어떤 소식이 주가를 움직였는지.\n'
            f"{CHANNELS[key]['closing']}\n\n"
            '궁금한 시장 이야기나 다음에 다뤘으면 하는 주제가 있다면 댓글로 남겨주세요.')


CLOSING = closing()
SIGNATURE = CHANNELS[MAIN]['signature']
# The subscriber report mail signup (owner, 2026-10-20): two lines on top of the description and a last line under the
# pinned comment, added by the renderer after the copy checks (the form is no brief reference, so check() rejects it).
SIGNUP_URL = 'https://forms.gle/JffyKEoKmSCNFKsJ8'
SIGNUP_LEAD = f'📩 구독자 전용 · 매일 아침·마감 증시 리포트를 메일로 받아보세요\n👉 {SIGNUP_URL}\n\n'
SIGNUP_COMMENT = f'📩 구독자 전용 매일 증시 리포트 메일 신청: {SIGNUP_URL}'
BASE_TAGS = CHANNELS[MAIN]['base_tags']
FIXED_TAGS = CHANNELS[MAIN]['fixed_tags']
TIMING = {'am': '장전', 'intraday': '장중', 'close': '마감'}
# Production/tool wording never appears on screen, in narration or in the upload copy (owner rule). Market topics
# such as "AI 반도체" stay allowed; only phrases about how the episode was made are rejected.
TOOL_WORDING = re.compile(r'AI\s*(?:시장분석|분석|해설|앵커|음성|내레이션|생성|요약|가 만든|로 만든|가 작성|가 정리)'
                          r'|인공지능이 (?:만든|작성|정리)|Analyst|Claude|Codex|Runway|ElevenLabs|클로드|런웨이|일레븐랩스'
                          r'|자동 생성|자동으로 생성|생성형|검토용 샘플')


class UploadCopy(StrictModel):
    """Model-written parts only; layout, fixed lines, chapters and references are filled by the service."""
    title: str = Field(min_length=5, max_length=100-SUFFIX_MAX)
    lead: str = Field(min_length=10, max_length=160)
    intro: str = Field(min_length=10, max_length=320)
    market: Literal['국내', '미국', '글로벌']
    stories: list[str] = Field(min_length=3, max_length=3)
    hashtags: list[str] = Field(min_length=1, max_length=2)
    tags: list[str] = Field(min_length=13, max_length=23)

    @field_validator('title')
    @classmethod
    def hook(cls, value):
        if '|' in value or '증시story' in value or OLD_SERIES in value:
            raise ValueError('Title is the hook only; the service appends the date, edition and series name')
        return value

    @field_validator('hashtags')
    @classmethod
    def hashtag(cls, value):
        if any(not re.fullmatch(r'#[0-9A-Za-z가-힣]{1,20}', h) or h in BASE_TAGS for h in value):
            raise ValueError('Hashtags are #word and exclude the fixed channel tags')
        return value

    @field_validator('tags')
    @classmethod
    def tag(cls, value):
        if any(not 1 <= len(t) <= 30 or ',' in t or t.startswith('#') or t in FIXED_TAGS for t in value):
            raise ValueError('Tags are plain keywords; the channel tags are appended by the service')
        return value


def stamp(seconds):
    return f'{int(seconds) // 60:02}:{int(seconds) % 60:02}'


def references(source, used_ids):
    """Outlets named by the cited lines of the delivered body, with the URL the body itself links."""
    from .body import references as body_references

    return body_references(source, used_ids)[0]


def compose(copy, day, asof, edition, chapters, refs, playlist_url='', strict=True, channel=MAIN):
    """Fill the owner's template exactly; only the {…} slots vary. channel: the channel's series name, closing lines,
    collection link and tags (video/channels.py)."""
    marks = CHANNELS[channel]
    lines = [copy.lead, copy.intro, '', f'📅 {day:%Y.%m.%d} | {copy.market} 증시',
             f'자료 기준: {asof:%Y.%m.%d %H:%M} (한국시간) · {TIMING[edition]}', '', '📌 오늘 짚어볼 이야기']
    lines += [f'• {s}' for s in copy.stories]
    lines += ['', '⏱ 영상 순서'] + [f'{stamp(start)} {title}' for start, title in chapters]
    if refs:
        lines += ['', '📚 참고 자료'] + refs
    lines += ['', closing(channel), '']
    if playlist_url:
        lines += [f"▶ {marks['collection']} 모아보기", playlist_url, '']
    lines += [marks['signature'], '', ' '.join(marks['base_tags'] + tuple(copy.hashtags))]
    title = f"{copy.title} | {day.month}월 {day.day}일 {EDITION_WORD.get(edition, '아침')} · {marks['series']}"
    # Another channel's copy drops 뭐든story's own names from the written keywords.
    own = () if channel == MAIN else (*FIXED_TAGS, *marks['fixed_tags'])
    tags = list(dict.fromkeys(t for t in copy.tags if t not in own)) + list(marks['fixed_tags'])
    result = {'title': title, 'description': '\n'.join(lines), 'tags': tags}
    try:
        check(result, refs_allowed={r for r in refs if r.startswith('http')}, playlist_url=playlist_url, channel=channel)
    except ValueError as error:
        if strict:
            raise
        # The owner uploads by hand: the copy is still written and the broken rule is reported with it.
        result['findings'] = [f'Upload copy: {error}']
    return result


def check(result, refs_allowed=frozenset(), playlist_url='', channel=MAIN):
    title, text, tags = result['title'], result['description'], result['tags']
    marks = CHANNELS[channel]
    suffix = SUFFIX if channel == MAIN else re.compile(SUFFIX.pattern.replace(re.escape(SERIES), re.escape(marks['series'])))
    if not suffix.search(title) or title.startswith('[') or len(title) > 100:
        raise ValueError(f"Title ends with ' | M월 D일 아침|마감 · {marks['series']}' and has at most 100 characters")
    if INSTRUCTION.search(title) or INSTRUCTION.search(text):
        raise ValueError('Buy/sell instruction wording in the upload copy')
    if TOOL_WORDING.search(title) or TOOL_WORDING.search(text) or any(TOOL_WORDING.search(t) for t in tags):
        raise ValueError('Production or tool wording in the upload copy')
    if len(text) > 5000 or len(text.encode()) > 5000:
        raise ValueError('Description exceeds the YouTube limit')
    base_tags = marks['base_tags']
    order = ['📅 ', '자료 기준: ', '📌 오늘 짚어볼 이야기', '⏱ 영상 순서', closing(channel), marks['signature'], ' '.join(base_tags)]
    positions = [text.find(x) for x in order]
    if -1 in positions or positions != sorted(positions):
        raise ValueError('Description does not follow the fixed template order')
    times = re.findall(r'^(\d{2}):(\d{2}) \S', text.split('⏱ 영상 순서\n', 1)[1].split('\n\n', 1)[0], flags=re.M)
    seconds = [int(m) * 60 + int(s) for m, s in times]
    if len(seconds) < 3 or seconds[0] != 0 or any(b - a < 10 for a, b in zip(seconds, seconds[1:], strict=False)):
        raise ValueError('Chapters start at 00:00, list at least three and are at least 10 seconds apart')
    if not re.search('^' + re.escape(' '.join(base_tags)) + r'( #[0-9A-Za-z가-힣]{1,20}){1,2}$', text, flags=re.M):
        raise ValueError(f"Hashtag line must be {' '.join(base_tags)} plus one or two topic tags")
    urls = set(re.findall(r'https?://\S+', text)) - ({playlist_url} if playlist_url else set())
    if not urls <= set(refs_allowed):
        raise ValueError('Reference URL is not from the delivered brief body')
    if not 15 <= len(tags) <= 25 or len(', '.join(tags)) > 500 or tags[-2:] != list(marks['fixed_tags']):
        raise ValueError('Tags: 15-25 keywords, 500 characters, channel tags last')
    return True
