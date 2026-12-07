"""Daily Shorts: the cut's contract and checks, a real Chromium/FFmpeg vertical render, and the production flow on real
PostgreSQL. Model, speech, alignment and Slack's HTTP API are simulated fixtures; nothing here calls them."""

import asyncio
import copy
import importlib.util
import json
import re
import subprocess
from datetime import date, timedelta

import pytest
from psycopg.types.json import Jsonb

from quant_company.config import Settings
from quant_company.contracts import ProviderFault
from quant_company.video import runner as runner_module
from quant_company.video import shorts as shorts_module
from quant_company.video.body import parse
from quant_company.video.contracts import VisualReview, digest
from quant_company.video.lineup import lineup
from quant_company.video.render import checksum, run, verify_artifacts
from quant_company.video.runner import VideoRunner
from quant_company.video.shorts import (
    BRIEF_NARRATION,
    CHARS_PER_SECOND,
    CHECKS,
    CLOSE_NARRATION,
    CORE_NARRATION,
    HOOK_NARRATION,
    KO_COUNT,
    OUTLOOK_SHORTS,
    OUTRO,
    QA_JS,
    SAFE,
    ShortsPlan,
    ShortsRenderer,
    agenda_line,
    closes_of,
    cut_pictures,
    date_line,
    direction,
    estimated_seconds,
    opener_line,
    outro_line,
    settle,
    shorts_prompt,
    shorts_violations,
)
from quant_company.video.shorts_store import ACTIVE as SHORTS_ACTIVE
from quant_company.video.shorts_store import ShortsStore
from quant_company.video.speech_process import SpeechProcess

from .test_briefing import brief  # noqa: F401
from .test_video import body_source, good_review, video  # noqa: F401
from .test_video_delivery import FakeSlack, quiet_other_outbox, send
from .test_video_lineup import PM_TITLES, issue_body, issue_episode
from .test_video_motion import (
    InspectedRenderer,
    InspectingProvider,
    WordAligner,
    episode,
    library,
    produce_inspected,
    source,
)
from .test_video_render import ffmpeg_binary


def shorts(**changes):
    """A v2 cut of the fixture episode: its brief has one numbered issue (b006-b011), a 핵심 이슈 one."""
    value = dict(
        title='S&P 500 1.92% 상승, 반도체가 이끌었다', description='반도체가 이끈 미국 증시와 확산 여부를 짧게 정리합니다.',
        hook=dict(headline='반도체가 이끈 미국 증시, 확산은 아직', question='확산될까?',
                  narration='반도체가 주도했지만 업종별 흐름은 엇갈렸습니다.', claim_ids=['b001', 'b013']),
        issues=[dict(id='semis', issue=1, label='반도체 주도', agenda='반도체가 이끈 상승, 확산은 아직', big='1.92%',
                     big_label='S&P 500', dir='up', body='정규장 종가 기준 S&P 500이 올랐고 반도체가 상승을 주도했습니다.',
                     meaning='수익률 하락이 성장주 부담을 덜 수 있음',
                     narration='에스앤피 500이 정규장 종가 기준 1.92% 올랐고 반도체가 이끌었습니다. '
                               '수익률 하락은 성장주 부담을 낮출 수 있습니다.',
                     claim_ids=['b013', 'b007', 'b009'])],
        close=dict(conclusion='정리하면, 반도체가 이끌었지만 확산은 아직입니다.', signals=['비기술 업종 상승 확산', '한국 반도체 강세 지속'],
                   signals_narration='비기술 업종 확산과 한국 반도체 강세를 보세요.', claim_ids=['b011', 'b012']))
    value.update(changes)
    return ShortsPlan.model_validate(value)


def cut(*, issue=None, **changes):
    """The fixture plan as a dict with one issue's fields (or the plan's own) changed."""
    raw = shorts().model_dump(mode='json')
    if issue is not None:
        raw['issues'][issue].update(changes)
    else:
        raw.update(changes)
    return raw


def violations(raw):
    plan, episode_json = ShortsPlan.model_validate(raw), episode().model_dump(mode='json')
    return shorts_violations(plan, body_source(), episode_json, lineup(body_source(), episode_json))


def spoken_plan(core, others, hook=32, close=(35, 35)):
    """A cut whose spoken lines have exactly these lengths: core and others (brief issues) list narration lengths."""
    raw = shorts().model_dump(mode='json')
    base = raw['issues'][0]
    raw['hook']['narration'] = '가' * hook
    raw['issues'] = [{**base, 'id': f'issue-{n}', 'issue': n, 'narration': '가' * length}
                     for n, length in enumerate([*core, *others], 1)]
    raw['close'].update(conclusion='가' * close[0], signals_narration='가' * close[1])
    return ShortsPlan.model_validate(raw)


def test_a_cut_is_a_hook_one_to_seven_issues_and_a_close():
    plan = shorts().model_dump(mode='json')
    issue = plan['issues'][0]
    for issues in ([], [{**issue, 'id': f'issue-{n}', 'issue': 1} for n in range(8)]):
        with pytest.raises(ValueError, match='issues'):
            ShortsPlan.model_validate({**plan, 'issues': issues})
    for title in ('반도체가 이끌었다 | 9월 22일 아침 · 오늘의 증시story', '반도체가 이끌었다 · 그래서, 오늘장'):
        with pytest.raises(ValueError, match='series name'):
            ShortsPlan.model_validate({**plan, 'title': title})
    with pytest.raises(ValueError, match='unique'):
        ShortsPlan.model_validate({**plan, 'issues': [issue, issue]})
    with pytest.raises(ValueError, match='fixed scenes'):  # the cut's own scene IDs
        ShortsPlan.model_validate({**plan, 'issues': [{**issue, 'id': 'outro'}]})
    with pytest.raises(ValueError, match='delivery tags'):
        ShortsPlan.model_validate({**plan, 'close': {**plan['close'], 'signals_narration': '[calm] 비기술 업종 확산을 보세요.'}})
    with pytest.raises(ValueError, match='signs as words'):
        ShortsPlan.model_validate({**plan, 'close': {**plan['close'], 'signals_narration': '비기술 업종이 +2% 오르는지 보세요.'}})
    with pytest.raises(ValueError, match='big_label'):
        ShortsPlan.model_validate({**plan, 'issues': [{**issue, 'big_label': ''}]})
    # A brief issue may show no number and no 그래서 line.
    assert ShortsPlan.model_validate({**plan, 'issues': [{**issue, 'big': '', 'big_label': '', 'dir': None, 'meaning': ''}]})
    # A cut of the earlier shape (issues cut from scenes, a note per issue, signals on the plan) is not a v2 plan.
    old = {**plan, 'signals': ['a 신호다', 'b 신호다'], 'signals_narration': '신호를 봅니다.', 'signals_claim_ids': ['b011']}
    old.pop('close')
    with pytest.raises(ValueError):
        ShortsPlan.model_validate(old)


def test_the_hook_is_one_breath_after_the_date_line():
    # Owner, 10/20: the first preview's opener ran 11.5 s (the spec asks ~3-5 s); the on-screen headline carries the detail.
    plan = shorts().model_dump(mode='json')
    assert HOOK_NARRATION == 32 and len(plan['hook']['narration']) <= HOOK_NARRATION
    short, long = (ShortsPlan.model_validate({**plan, 'hook': {**plan['hook'], 'narration': '가' * n}}) for n in (10, 32))
    assert estimated_seconds(long) - estimated_seconds(short) == pytest.approx(22 / CHARS_PER_SECOND)


def test_fixed_lines():
    assert date_line({'source': {'day': '2026-10-20', 'edition_kind': 'am'}}) == '10월 20일 아침 브리핑입니다.'
    assert date_line({'source': {'day': '2026-10-20', 'edition_kind': 'close'}}).endswith('마감 브리핑입니다.')
    # 2026-10-27: the list scene says only the count; each issue's name comes back with k/N on its own scene.
    assert agenda_line(6) == '오늘 이슈는 여섯 가지입니다.' and agenda_line(1) == '오늘 이슈는 한 가지입니다.'
    assert [KO_COUNT[n] for n in range(1, 8)] == ['한', '두', '세', '네', '다섯', '여섯', '일곱']
    # Owner, 10/22: the hook comes first and the date after it.
    assert opener_line('10월 20일 아침 브리핑입니다.', '반등은 진짜일까?') == '반등은 진짜일까? 10월 20일 아침 브리핑입니다.'
    assert opener_line('10월 20일 아침 브리핑입니다.', '반도체가 이끌었습니다') == '반도체가 이끌었습니다. 10월 20일 아침 브리핑입니다.'
    # Owner, 10/27: the cut answers its opener, then points to the full episode and the report mail.
    close = shorts().close
    assert outro_line(close) == ('정리하면, 반도체가 이끌었지만 확산은 아직입니다. 비기술 업종 확산과 한국 반도체 강세를 보세요. '
                                 '자세한 분석은 본편에서, 매일 리포트 메일은 프로필 링크에서 신청하세요.')
    assert OUTRO['button'] == '본편 보기' and not hasattr(shorts_module, 'TEASER')


def test_six_issues_at_their_longest_are_found_before_speech():
    # Three core issues at 85 characters, three brief ones at 40, the answer and the signals at 70 together.
    longest = spoken_plan([85] * 3, [40] * 3)
    assert 85 <= estimated_seconds(longest) <= 90
    assert estimated_seconds(spoken_plan([85] * 3, [40] * 4)) > 90


def test_four_issues_at_their_middle_run_about_a_minute():
    assert 55 <= estimated_seconds(spoken_plan([72] * 2, [33] * 2, hook=28, close=(30, 30))) <= 66
    assert 70 <= estimated_seconds(spoken_plan([72] * 2, [33] * 4, hook=28, close=(30, 30))) <= 78


def lineup_plan(source, episode, **changes):
    """A passing cut of an issue_body brief: one issue per lineup entry, core and brief lengths, numbers from the facts."""
    issues = []
    for i in lineup(source, episode):
        n, ids = i.number, i.claim_ids
        core = i.tier == 'core'
        issues.append(dict(
            id=f'issue-{n}', issue=n, label=f'이슈 {chr(64 + n)}', agenda=f'{chr(64 + n)} 이슈 수급 부담 신호', big=f'{n}.{n}%', big_label='관련 지표',
            body=f'관련 지표가 {n}.{n}% 움직였습니다.', meaning='수급 부담으로 이어질 수 있음' if core else '',
            narration=(f'관련 지표가 {n}.{n}% 움직였습니다. 브리핑은 이 흐름이 결국 투자자 수급 부담으로 이어질 수 있다고 해석합니다.'
                       if core else f'관련 지표가 {n}.{n}% 움직여 수급 부담 신호입니다.'),
            claim_ids=list(ids[:2]) + ([ids[2]] if core else [])))
    claims = parse(source['body'])['claims']
    summary = next(k for k, v in claims.items() if v['section'] == '오늘의 핵심')
    following = next(k for k, v in claims.items() if v['section'] == '다음 확인할 것')
    value = dict(title='반등 실패, 수급 부담이 막았다', description='오늘 마감 이슈를 짧게 정리합니다.',
                 hook=dict(headline='반등은 실패, 코스닥 낙폭 확대', question='왜 꺾였나?', narration='반등을 시도했지만 끝내 꺾였습니다.',
                           claim_ids=[summary]),
                 issues=issues,
                 close=dict(conclusion='정리하면, 수급 부담이 반등을 막았습니다.', signals=['외국인 수급 전환', '코스닥 종가 회복'],
                            signals_narration='외국인 수급과 코스닥 종가를 보세요.', claim_ids=[issues[0]['claim_ids'][0], following]))
    value.update(changes)
    return ShortsPlan.model_validate(value)


FOUR = {1: '핵심 이슈', 2: '핵심 이슈', 3: '함께 볼 이슈', 4: '함께 볼 이슈'}


def lineup_violations(plan, source, episode):
    return shorts_violations(plan, source, episode, lineup(source, episode))


def test_a_cut_of_every_issue_in_order_passes():
    source = issue_body(PM_TITLES[:4])
    episode_json = issue_episode(source, FOUR)
    assert lineup_violations(lineup_plan(source, episode_json), source, episode_json) == []
    assert violations(cut()) == []  # the fixture brief's one issue


def test_every_briefing_issue_once_in_order():
    source = issue_body(PM_TITLES[:4])
    episode_json = issue_episode(source, FOUR)
    raw = lineup_plan(source, episode_json).model_dump(mode='json')
    issues = raw['issues']

    def found(changed):
        return ' '.join(lineup_violations(ShortsPlan.model_validate({**raw, 'issues': changed}), source, episode_json))

    assert 'Briefing issues [3] are missing' in found([issues[0], issues[1], issues[3]])
    split = {**issues[0], 'id': 'issue-1b'}
    assert 'Briefing issues [1] are split into more than one issue' in found([issues[0], split, *issues[1:]])
    assert 'out of the briefing order [1, 2, 3, 4]' in found([issues[1], issues[0], *issues[2:]])
    assert 'Issues [5] are not briefing issues' in found([*issues, {**issues[3], 'id': 'issue-5', 'issue': 5}])


def test_an_issue_cites_only_its_own_lines():
    source = issue_body(PM_TITLES[:4])
    episode_json = issue_episode(source, FOUR)
    plan = lineup_plan(source, episode_json).model_dump(mode='json')
    other = lineup(source, episode_json)[2].claim_ids[1]
    plan['issues'][1]['claim_ids'].append(other)
    assert any(f"Line IDs ['{other}'] in issue issue-2 belong to neither briefing issue 2" in f
               for f in lineup_violations(ShortsPlan.model_validate(plan), source, episode_json))


def test_core_and_brief_narration_lengths():
    source = issue_body(PM_TITLES[:4])
    episode_json = issue_episode(source, FOUR)
    plan = lineup_plan(source, episode_json).model_dump(mode='json')
    plan['issues'][0]['narration'] = '관련 지표가 1.1% 움직였습니다. 수급 부담입니다.'
    plan['issues'][2]['narration'] = '관련 지표가 3.3% 움직였고 이 흐름은 투자자 수급 부담으로 이어질 수 있습니다.'
    found = ' '.join(lineup_violations(ShortsPlan.model_validate(plan), source, episode_json))
    assert 'Issue issue-1 narration is 29 characters; a core issue takes 60-85' in found
    assert 'Issue issue-3 narration is 46 characters; a brief issue takes 25-40' in found


def test_a_core_issue_says_what_it_means():
    source = issue_body(PM_TITLES[:4])
    episode_json = issue_episode(source, FOUR)
    plan = lineup_plan(source, episode_json).model_dump(mode='json')
    plan['issues'][0]['meaning'] = ''
    assert any('Core issue issue-1 needs its 그래서 line' in f
               for f in lineup_violations(ShortsPlan.model_validate(plan), source, episode_json))
    plan['issues'][0]['meaning'], plan['issues'][3]['meaning'] = '수급 부담으로 이어질 수 있음', ''
    assert lineup_violations(ShortsPlan.model_validate(plan), source, episode_json) == []


def test_the_close_fits_its_budget():
    raw = cut()
    raw['close'].update(conclusion='정리하면, 반도체가 이끌었지만 비기술 업종 확산은 아직입니다.',
                        signals_narration='비기술 업종 확산과 한국 반도체 강세가 이어지는지 꼭 확인해 보세요.')
    assert any(f.startswith('The conclusion and the signals narration are 72 characters, over 70') for f in violations(raw))


def test_an_issue_the_episode_left_out_needs_only_its_briefing_lines():
    source = issue_body(PM_TITLES[:4])
    episode_json = issue_episode(source, FOUR, skip=(3,))
    plan = lineup_plan(source, episode_json)
    assert '3.3' not in json.dumps(episode_json, ensure_ascii=False)
    assert lineup_violations(plan, source, episode_json) == []
    raw = plan.model_dump(mode='json')
    raw['issues'][2]['big'] = '7.7%'  # in no line of issue 3
    assert any('Unbound number' in f and 'issue-3' in f
               for f in lineup_violations(ShortsPlan.model_validate(raw), source, episode_json))


def test_the_hook_takes_one_breath():
    plan = cut(hook={**cut()['hook'], 'narration': '가' * 33})
    assert 'Hook narration is 33 characters, over 32: one sentence in one breath after the date line' in ' '.join(
        violations(plan))
    assert not any('Hook narration' in f for f in violations(cut(hook={**cut()['hook'], 'narration': '가' * 32})))


def test_numbers_must_be_in_the_episode():
    # '21' is in the briefing line b002 ('2026-09-21 종가') but in no scene of the delivered episode.
    raw = cut(close={**cut()['close'], 'signals': ['21일 종가 확인', '한국 반도체 강세 지속'], 'claim_ids': ['b011', 'b002']})
    assert any('Number [\'21\'] in the close is not in the delivered episode' in f for f in violations(raw))


def test_only_visible_episode_text_counts_as_in_the_episode():
    # '5' (from '05:00' in b013) and '21' (b002) are in cited lines but in no visible text of the episode; card numbers,
    # icon sizes and colours (112, '01', #5EA0FF) are not text.
    for big, ids in (('5', ['b013']), ('112', ['b014'])):
        raw = cut(issue=0, big=big, dir=None, claim_ids=ids)
        assert any('not in the delivered episode' in f for f in violations(raw)), big
    assert 'not in the delivered episode' not in ' '.join(violations(cut()))


def test_an_over_long_plan_is_found_before_any_speech_is_paid():
    assert estimated_seconds(shorts()) < 60 and not any('Estimated length' in f for f in violations(cut()))
    plan = spoken_plan([85] * 3, [40] * 4)
    found = shorts_violations(plan, body_source(), episode().model_dump(mode='json'),
                              lineup(body_source(), episode().model_dump(mode='json')))
    assert any('Estimated length' in f and 'over the 90 s cap' in f for f in found)


def test_hook_and_close_lines_are_used_by_the_episode_or_the_issues():
    # b002 is a briefing line no scene of the episode carries and no issue owns.
    assert any('the hook' in f and 'used nowhere' in f for f in violations(cut(hook=dict(cut()['hook'], claim_ids=['b002']))))
    assert any('the close' in f and 'used nowhere' in f
               for f in violations(cut(close={**cut()['close'], 'claim_ids': ['b002']})))


def test_title_and_description_numbers_must_be_in_the_delivered_episode():
    raw = cut(title='S&P 500 21일 상승, 반도체가 이끌었다', close={**cut()['close'], 'claim_ids': ['b011', 'b012', 'b002']})
    found = violations(raw)
    assert any('title or description is not in the delivered episode' in f for f in found), found


@pytest.mark.parametrize('change,error', [
    (lambda r: r['issues'][0].update(big='5,400'), 'Unbound number'),
    (lambda r: r['issues'][0].update(dir='dn'), 'contradicts its line'),  # ▼ for the 1.92% rise
    (lambda r: r['issues'][0].update(narration='에스앤피 500이 정규장 종가 기준 1.92% 급락했고 반도체가 흔들렸습니다. '
                                               '수익률 하락은 성장주 부담을 낮출 수 있습니다.'), 'contradicts its line'),
    (lambda r: r['issues'][0].update(body='S&P 500이 1.92% 올랐고 반도체가 상승을 주도했습니다.',
                                     narration='에스앤피 500이 1.92% 올랐고 반도체가 이끌었습니다. 수익률 하락은 성장주 부담을 '
                                               '낮출 수 있다는 해석입니다.'), '종가'),  # no label
    (lambda r: r['issues'][0].update(narration='보도에 따르면 에스앤피 500이 정규장 종가 기준 1.92% 올랐습니다. 수익률 하락은 '
                                               '성장주 부담을 낮출 수 있습니다.'), '보도에 따르면'),
    (lambda r: r['close'].update(signals_narration='이 영상은 AI가 만든 요약입니다.'), 'tool wording'),
    (lambda r: r['close'].update(signals_narration='반도체는 지금 사세요. 확산을 보세요.'), 'Buy/sell'),
    (lambda r: r['hook'].update(headline='S&P 500이 3.1% 올랐다'), 'Unbound number'),
])
def test_the_cut_follows_the_episode_binding_rules(change, error):
    raw = cut()
    change(raw)
    assert any(error in f for f in violations(raw)), violations(raw)


def test_a_list_shares_its_verb_and_a_date_is_no_close():
    # 10/20 AM: all three cuts were given up on these lines.
    line = ('19일 정규장에서 에너지저장장치(ESS) 수요 기대에 삼성SDI는 11.70%, LG에너지솔루션은 7.20%, 포스코퓨처엠은 '
            '10.90% 상승 마감했다.')
    assert [direction(line, v) for v in ('11.70%', '7.20%', '10.90%')] == ['up', 'up', 'up']
    assert direction('삼성SDI는 11.70%, 반면 LG에너지솔루션은 3.10% 하락했다.', '11.70%') is None
    assert closes_of('나스닥 종합 26,430.89 pt · +1.11% · 정규장 종가 10/20 05:00 KST · Yahoo chart') == {'26430.89', '1.11'}


def test_an_arrow_its_line_does_not_state_is_dropped_not_rejected():
    raw = cut(issue=0, big='5,300', claim_ids=['b013'])  # a level: its line states no direction for it
    plan, dropped = settle(ShortsPlan.model_validate(raw), body_source())
    assert dropped == ['semis: 5,300'] and plan.issues[0].dir is None
    episode_json = episode().model_dump(mode='json')
    assert shorts_violations(plan, body_source(), episode_json, lineup(body_source(), episode_json)) == []
    raw = cut(issue=0, big='1.92%', dir='dn')  # against its line: kept, and the checks fail
    plan, dropped = settle(ShortsPlan.model_validate(raw), body_source())
    assert dropped == [] and any('contradicts its line' in f for f in violations(raw))


def prompt_for(source=None, episode_json=None, **options):
    source = source or body_source()
    episode_json = episode_json or episode().model_dump(mode='json')
    return shorts_prompt(source, episode_json, lineup(source, episode_json), **options)


def test_the_prompt_cuts_the_delivered_episode_and_leaves_flagged_claims_out():
    prompt = prompt_for(concerns=['나스닥 수치 해석이 과장됨'], feedback='- Unbound number')
    assert episode().upload.title in prompt and 'no greeting' in prompt and "Never say '보도에 따르면'" in prompt
    assert '나스닥 수치 해석이 과장됨' in prompt and 'Unbound number' in prompt and 'b013' in prompt


def test_the_prompt_lists_the_lineup_and_asks_one_issue_each():
    source = issue_body(PM_TITLES[:4])
    episode_json = issue_episode(source, FOUR)
    prompt = prompt_for(source, episode_json)
    data = json.loads(prompt.split('Lineup (one issue each, in this order):\n', 1)[1].split('\n', 1)[0])
    assert [(x['issue'], x['title'], x['tier']) for x in data] == [
        (1, PM_TITLES[0], 'core'), (2, PM_TITLES[1], 'core'), (3, PM_TITLES[2], 'brief'), (4, PM_TITLES[3], 'brief')]
    assert data[0]['episode_scenes'][0]['narration'] and data[2]['lines']
    # The rules a viewer feels: the summary of the episode, every issue once, an answer inside the cut, no bare hedge.
    for rule in ('exactly one issue per lineup entry', 'never split, merge, skip or replace', 'what happened, why it '
                 'matters and what it means', 'one number and what it means', 'starts with 정리하면',
                 'answers the hook', "never a bare hedge ('근거는 부족', '미확정', '확인되지 않았다')",
                 f'{CORE_NARRATION[0]}-{CORE_NARRATION[1]} characters', f'{BRIEF_NARRATION[0]}-{BRIEF_NARRATION[1]} characters',
                 f'at most {CLOSE_NARRATION} characters', f'at most {HOOK_NARRATION} characters', "'오늘 이슈는 네 가지입니다.'",
                 OUTRO['say']):
        assert rule in prompt, rule


def test_the_prompt_revises_the_previous_version():
    plain = prompt_for()
    previous = shorts().model_dump(mode='json')
    revised = prompt_for(previous=previous, feedback='- Core issue semis needs its 그래서 line')
    assert 'Revise the previous version below' in revised and 'Revise the previous version' not in plain
    assert json.dumps(previous, ensure_ascii=False, sort_keys=True) in revised


def test_the_prompt_asks_for_the_outlook_only_when_the_episode_carried_it():
    plain, taught = prompt_for(), prompt_for(outlook=True)
    assert 'the outlook the episode' not in plain  # an episode made before the outlook rule has none to give
    assert 'the outlook the episode' in taught and 'no target level, no advice' in taught
    assert taught.replace(OUTLOOK_SHORTS, '') == plain


def test_the_shorts_prompt_carries_only_given_lessons():
    plain = prompt_for()
    assert prompt_for(lessons=()) == plain  # older cuts unchanged
    taught = prompt_for(concerns=['나스닥 수치 해석이 과장됨'],
                        lessons=[{'id': 'x', 'scope': 'shorts', 'text': '첫 문장은 숫자 하나로 시작한다'}])
    assert 'channel_lessons' in taught and '첫 문장은 숫자 하나로 시작한다' in taught and 'channel_lessons' not in plain
    assert taught.index('Briefing body lines') < taught.index('channel_lessons') < taught.index('나스닥 수치 해석이 과장됨')


def tones(folder, seconds, ffmpeg):
    """One synthetic take per scene (opener, agenda, issues, outro), as long as given."""
    paths = []
    for i, length in enumerate(seconds):
        path = folder / f's{i}.wav'
        run([ffmpeg, '-y', '-v', 'error', '-f', 'lavfi', '-i', f'sine=frequency={330 + i * 60}:sample_rate=48000:duration={length}',
             str(path)])
        paths.append(path)
    return paths


def render_fixture(tmp_path, assets=True, source=None):
    """Settings, job and the episode's pictures (the motion fixture library) for a real Shorts render."""
    if not importlib.util.find_spec('playwright'):
        pytest.skip('Install optional video dependencies and Chromium')
    ffmpeg = ffmpeg_binary()
    settings = Settings(video_artifact_dir=tmp_path, video_ffmpeg=ffmpeg, video_ffprobe='', video_asset_dir=tmp_path / 'assets')
    if assets:
        library(tmp_path / 'assets', ffmpeg)
    job = {'id': 'fixture', 'source': {**(source or body_source()), 'edition_kind': 'am'}, 'policy': {'template': 'motion-v2'}}
    return ffmpeg, settings, job


def without_pictures(episode_json, *scene_ids):
    """The episode with those scenes drawn as the fixture's flow card, which shows no picture (a headline card must)."""
    flow = next(s for s in episode().model_dump(mode='json')['scenes'] if s['id'] == 'flow')
    for scene in episode_json['scenes']:
        if scene['id'] in scene_ids:
            scene.update(type=flow['type'], data=copy.deepcopy(flow['data']))
    return episode_json


def multi_cut(tmp_path, titles, chapters, skip=(), photo_first=()):
    """(ffmpeg, settings, job, episode JSON, plan) for a real render of an issue_body brief; photo_first: issue numbers
    whose headline card shows the fixture photo instead of the illustration."""
    source = issue_body(titles)
    ffmpeg, settings, job = render_fixture(tmp_path, source=source)
    episode_json = issue_episode(source, chapters, skip)
    for scene in episode_json['scenes']:
        if scene['id'] in {f'issue-{n}' for n in photo_first}:
            scene['data']['image'] = {'asset': 'fixture-photo'}
    return ffmpeg, settings, job, episode_json, lineup_plan(job['source'], episode_json)


# A short agenda take is held for the list; the outro is held for its button. One take per scene of the fixture cut
# (opener, agenda, its one issue, outro).
TAKES = [4, 1, 8, 4]


def test_the_speech_process_ends_before_the_frames_are_captured(tmp_path):
    """11/02 PM: the alignment model's memory and the frames' together ran the worker out of memory (speech_process)."""
    ffmpeg, settings, job = render_fixture(tmp_path)
    assert isinstance(ShortsRenderer(settings).aligner, SpeechProcess)
    events = []

    class Closing(WordAligner):
        def close(self):
            events.append('close')

    renderer = ShortsRenderer(settings, Closing())
    capture = renderer._capture

    def capturing(*args):
        events.append('frames')
        return capture(*args)

    renderer._capture = capturing
    renderer.render(job, shorts(), episode().model_dump(mode='json'), tmp_path / 'out', tones(tmp_path, TAKES, ffmpeg))
    assert events == ['close', 'frames']


def test_a_cut_captured_by_several_browsers_is_the_cut_one_browser_captures(tmp_path):
    """The Fargate task captures the cut with its 16 vCPU (owner, 2026-11-05); the frames are the same ones, joined."""
    ffmpeg, settings, job = render_fixture(tmp_path)
    plan, episode_json = shorts(), episode().model_dump(mode='json')
    paths = tones(tmp_path, TAKES, ffmpeg)
    one = ShortsRenderer(settings, WordAligner()).render(job, plan, episode_json, tmp_path / 'one', paths)
    many = ShortsRenderer(settings, WordAligner()).render(job, plan, episode_json, tmp_path / 'many', paths, workers=3)
    assert many['frames'] == one['frames'] and many['duration'] == pytest.approx(one['duration'], abs=0.05)
    assert many['renderer'] == one['renderer'] == shorts_module.SHORTS_RENDERER_DIGEST
    frames = [re.findall(r'frame=\s*(\d+)', subprocess.run(
        [ffmpeg, '-i', str(tmp_path / d / 'shorts.mp4'), '-map', '0:v:0', '-f', 'null', '-'], capture_output=True,
        text=True, check=True).stderr)[-1] for d in ('one', 'many')]
    assert frames[0] == frames[1] == str(one['frames'])
    compared = subprocess.run([ffmpeg, '-i', str(tmp_path / 'one' / 'shorts.mp4'), '-i', str(tmp_path / 'many' / 'shorts.mp4'),
                               '-lavfi', 'psnr', '-f', 'null', '-'], capture_output=True, text=True, check=True).stderr
    average = re.search(r'average:(\S+)', compared).group(1)
    assert average == 'inf' or float(average) > 40, compared[-300:]
    assert not list((tmp_path / 'many').glob('range-*')) and not (tmp_path / 'many' / 'ranges.txt').exists()
    verify_artifacts(many, tmp_path)


def test_a_vertical_cut_renders_inside_the_shorts_safe_area(tmp_path):
    ffmpeg, settings, job = render_fixture(tmp_path)
    plan = shorts()
    paths = tones(tmp_path, TAKES, ffmpeg)
    manifest = ShortsRenderer(settings, WordAligner()).render(job, plan, episode().model_dump(mode='json'), tmp_path / 'out', paths)
    assert manifest['size'] == [1080, 1920] and manifest['fps'] == 30
    scenes = manifest['scenes']
    assert [s['id'] for s in scenes] == ['opener', 'agenda', 'semis', 'outro']
    assert [s['type'] for s in scenes] == ['opener', 'agenda', 'issue', 'outro']
    assert not any(k in f for f in manifest['findings'] for k in ('outside-safe-area', 'overlap', 'covered')), manifest['findings']
    assert scenes[1]['t1'] - scenes[1]['t0'] >= 2.0 + 0.4 * len(plan.issues) - 1e-6
    assert scenes[-1]['t1'] - scenes[-1]['t0'] >= 6.0 - 1e-6
    assert scenes[0]['t0'] == 0 and manifest['duration'] == pytest.approx(scenes[-1]['t1'], abs=.5)
    assert manifest['music'] is None and manifest['review']['audio'] == {}
    pictures = {p['scene']: p for p in manifest['pictures']}
    # Every scene but the yellow end screen shows the issue's photo (the episode's illustration is never shown).
    assert set(pictures) == {s['id'] for s in scenes} - {'outro'}
    assert pictures['semis']['credit'].startswith('자료사진') and not any('without a picture' in f for f in manifest['findings'])
    upload = (tmp_path / 'out' / 'shorts-upload.txt').read_text()
    assert plan.title in upload and '#Shorts' in upload and '관련 동영상' in upload and '|' not in upload.split('\n')[1]
    assert '[태그]\n반도체, S&P 500, 나스닥 종합' in upload  # the episode's tags (owner, 2026-11-09)
    srt = (tmp_path / 'out' / 'shorts.srt').read_text()
    assert '9월 22일 아침 브리핑입니다.' in srt and '오늘 이슈는 한 가지입니다.' in srt and '정리하면' in srt
    assert '자세한 분석은 본편에서' in srt and '프로필 링크에서 신청하세요.' in srt  # the end screen (owner, 10/21, 10/27)
    assert '[고정 댓글]\n확산될까? 여러분은 어떻게 보세요? 댓글로 남겨 주세요.' in upload
    assert [f['scene'] for f in manifest['review']['frames']] == [s['id'] for s in scenes]
    assert all((tmp_path / 'out' / f['file']).stat().st_size for f in manifest['review']['frames'])
    assert not (tmp_path / 'out' / 'page').exists() and not list((tmp_path / 'out').glob('aud-*.wav'))
    verify_artifacts(manifest, tmp_path)


def test_six_issues_render_inside_the_safe_area(tmp_path):
    ffmpeg, settings, job, episode_json, plan = multi_cut(
        tmp_path, PM_TITLES, {1: '핵심 이슈', 2: '핵심 이슈', 3: '핵심 이슈', 4: '함께 볼 이슈', 5: '함께 볼 이슈', 6: '함께 볼 이슈'})
    raw = plan.model_dump(mode='json')
    for issue in raw['issues']:  # every screen line at its longest
        n = issue['issue']
        issue.update(label=f'긴 이슈 이름 {n}번 이야기'[:12], agenda=f'{n}.{n}% 움직인 지표, 수급 부담은 아직 계속되는 중'[:26],
                     body=(f'관련 지표가 {n}.{n}% 움직였고 이는 투자자 수급 부담과 업종별 차별화가 함께 나타났다는 뜻입니다. '
                           '다음 장에서 이어지는지 봐야 합니다.')[:70],
                     meaning=('수급 부담이 이어지면 반등 시도가 다시 꺾일 수 있다는 점을 뜻합니다 정말로' if n <= 3 else '')[:40])
    plan = ShortsPlan.model_validate(raw)
    built = ShortsRenderer(settings, WordAligner()).build(job, plan, episode_json, tmp_path / 'out',
                                                          tones(tmp_path, [4, 1, 6, 6, 6, 3, 3, 3, 3], ffmpeg))
    scenes = built['ep']['scenes']
    assert [s['id'] for s in scenes] == ['opener', 'agenda', *(f'issue-{n}' for n in range(1, 7)), 'outro']
    found = on_page(built['page'], [QA_JS, "document.querySelectorAll('.agenda .row').length"], t=scenes[1]['t1'] - 0.3)
    assert found == [[], 6]
    for scene in scenes:
        [issues] = on_page(built['page'], [QA_JS], t=scene['t1'] - 0.3)
        assert not issues, (scene['id'], issues)


def on_page(page, scripts, t=0.0, style=''):
    """Each script's value on the built page at time t (a QA function gets the safe area), optionally with a style
    added first."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            tab = browser.new_page(viewport={'width': 1080, 'height': 1920})
            tab.goto((page / 'index.html').as_uri())
            tab.evaluate('document.fonts.ready')
            if style:
                tab.add_style_tag(content=style)
            tab.evaluate(f'seek({t})')
            return [tab.evaluate(s, SAFE) if s.startswith('(safe)') else tab.evaluate(s) for s in scripts]
        finally:
            browser.close()


def scene_classes(page):
    """The page's scenes as built: {id: (EP bg, blur, the scene element's classes)}."""
    [scenes] = on_page(page, ["EP.scenes.map(s => ({id: s.id, bg: s.bg, blur: s.blur,"
                              " cls: [...document.querySelector(`.scene[data-id=\"${s.id}\"]`).classList]}))"])
    return {s['id']: (s['bg'], s['blur'], s['cls']) for s in scenes}


def test_layout_qa_finds_text_covered_by_the_background(tmp_path):
    ffmpeg, settings, job = render_fixture(tmp_path)
    built = ShortsRenderer(settings, WordAligner()).build(job, shorts(), episode().model_dump(mode='json'), tmp_path / 'out',
                                                          tones(tmp_path, TAKES, ffmpeg))
    issue = built['scenes'][2]
    [found] = on_page(built['page'], [QA_JS], issue['t1'] - 0.3)
    assert found == []
    # The pictures drawn over the text (the first draft's bug): every box is still in place, but nothing can be read.
    [found] = on_page(built['page'], [QA_JS], issue['t1'] - 0.3, style='#bgs{z-index:5}')
    assert {f[0] for f in found} == {'covered'} and any('1.92%' in f[1] for f in found), found


def test_build_keeps_a_minus_without_an_arrow(tmp_path):
    ffmpeg, settings, job = render_fixture(tmp_path)
    shown = []
    for name, big, dir_ in (('level', '-0.2%', None), ('fall', '-0.59%', 'dn')):  # a signed level; an arrow for the sign
        raw = shorts().model_dump(mode='json')
        raw['issues'][0].update(big=big, dir=dir_)
        built = ShortsRenderer(settings, WordAligner()).build(job, ShortsPlan.model_validate(raw), episode().model_dump(mode='json'),
                                                              tmp_path / name, tones(tmp_path, TAKES, ffmpeg))
        shown += on_page(built['page'], ["document.querySelector('.scene.issue .num .v').textContent"])
    assert shown == ['-0.2%', '▼0.59%']


def test_a_long_total_is_a_finding_not_a_raise(tmp_path):
    ffmpeg, settings, job = render_fixture(tmp_path)
    takes = tones(tmp_path, [25, 25, 25, 25], ffmpeg)  # ~100 s of paid speech
    built = ShortsRenderer(settings, WordAligner()).build(job, shorts(), episode().model_dump(mode='json'), tmp_path / 'out', takes)
    assert 90 < built['total'] < 180
    assert any('at most 90 s' in f for f in built['findings'])


def test_a_sparse_library_entry_cannot_raise_the_credit(tmp_path):
    ffmpeg = ffmpeg_binary()
    settings = Settings(video_artifact_dir=tmp_path, video_ffmpeg=ffmpeg, video_asset_dir=tmp_path / 'assets')
    shelf = library(tmp_path / 'assets', ffmpeg)
    for entry in shelf.values():
        entry.pop('author', None)
        entry.pop('license', None)
    raw = episode().model_dump(mode='json')
    raw['scenes'][3]['data']['image'] = {'asset': 'fixture-photo'}  # the issue's headline card shows the photo
    job = {'id': 'fixture', 'source': source(), 'policy': {'template': 'motion-v2'}}
    pictures = cut_pictures(job, raw, shorts(), settings, shelf, lineup(source(), raw))
    assert pictures['issues'][0][0]['credit'] == '자료사진 ·  · '


def test_every_scene_has_a_picture(tmp_path):
    ffmpeg, settings, job, episode_json, plan = multi_cut(tmp_path, PM_TITLES[:2], {1: '핵심 이슈', 2: '함께 볼 이슈'})
    paths = tones(tmp_path, [4, 1, 6, 3, 3], ffmpeg)
    bare = without_pictures({**episode_json, 'thumbnail_image': ''}, 'issue-1', 'issue-2')  # only issue-1-view keeps its photo
    built = ShortsRenderer(settings, WordAligner()).build(job, plan, bare, tmp_path / 'out', paths)
    shown = scene_classes(built['page'])
    # No thumbnail picture: the cover is issue 1's own picture (its photo card), sharp behind the opener and blurred
    # behind the agenda; issue 2 has no picture of its own, so it is yellow, which is the design and no finding (owner,
    # 2026-11-06), and so is the end screen (template v6).
    assert {i: (bg, blur) for i, (bg, blur, _) in shown.items()} == {
        'opener': ('img/photo.png', False), 'agenda': ('img/photo.png', True), 'issue-1': ('img/photo.png', False),
        'issue-2': (None, False), 'outro': (None, False)}
    assert [i for i, (*_, cls) in shown.items() if 'nophoto' in cls] == ['issue-2', 'outro']
    assert not any('picture' in f for f in built['findings'])
    assert 'issue-2' not in {p['scene'] for p in built['pictures']}  # no credit for a picture not shown
    # No picture anywhere (no reviewed library, no episode picture): yellow scenes, never a bare frame, and a finding
    # for the scenes that show the cover.
    settings.video_asset_dir = tmp_path / 'empty'
    built = ShortsRenderer(settings, WordAligner()).build(job, plan, bare, tmp_path / 'none', paths)
    shown = scene_classes(built['page'])
    assert all(bg is None and 'nophoto' in cls for bg, _, cls in shown.values()), shown
    assert [f for f in built['findings'] if 'picture' in f] == [
        f'Shorts scene without a picture: {i}' for i in ('opener', 'agenda')]


def test_an_issue_without_its_own_picture_shows_the_plain_background_not_another_issues(tmp_path):
    """11/06 AM: four issues showed other issues' pictures (a server rack behind the oil tanker issue), as the cut's two
    chapters made 'the same chapter's picture' another issue's (owner, 2026-11-06: the plain background instead)."""
    ffmpeg, settings, job, episode_json, plan = multi_cut(
        tmp_path, PM_TITLES[:3], {1: '핵심 이슈', 2: '함께 볼 이슈', 3: '함께 볼 이슈'}, photo_first=(3,))
    raw = without_pictures(episode_json, 'issue-2')  # issue 2's only card has no picture; issue 3's shares its chapter
    shelf = json.loads((tmp_path / 'assets' / 'manifest.json').read_text())
    pictures = cut_pictures(job, raw, plan, settings, shelf, lineup(job['source'], raw))
    assert [[p['path'].rsplit('/', 1)[1] for p in own] for own in pictures['issues']] == [
        ['illu.png', 'photo.png'], [], ['photo.png']]
    built = ShortsRenderer(settings, WordAligner()).build(job, plan, raw, tmp_path / 'out', tones(tmp_path, [4, 1, 6, 3, 3, 3], ffmpeg))
    shown = scene_classes(built['page'])
    # The illustration is never shown (owner, 2026-12-07): issue 1 shows its own photo, so issue 3, whose only picture
    # is that photo, is yellow like issue 2.
    assert {i: (bg, blur) for i, (bg, blur, _) in shown.items()} == {
        'opener': ('img/photo.png', False), 'agenda': ('img/photo.png', True), 'issue-1': ('img/photo.png', False),
        'issue-2': (None, False), 'issue-3': (None, False), 'outro': (None, False)}
    credits = {p['scene']: p['credit'] for p in built['pictures']}
    assert 'issue-2' not in credits and credits['issue-1'] == '자료사진 · Fixture Author · CC BY 4.0'
    assert not any('picture' in f for f in built['findings'])


def test_a_scene_about_another_issue_lends_its_picture_to_none(tmp_path):
    """11/06 AM: the oil issue showed the AI scene's server rack, a scene about AI that also cited an oil line."""
    ffmpeg, settings, job, episode_json, plan = multi_cut(tmp_path, PM_TITLES[:2], {1: '핵심 이슈', 2: '함께 볼 이슈'})
    raw = without_pictures(episode_json, 'issue-2')
    two = lineup(job['source'], raw)[1]
    view = next(s for s in raw['scenes'] if s['id'] == 'issue-1-view')
    view['claim_ids'].append(two.claim_ids[1])  # still about issue 1 (two of its lines), and it covers issue 2 too
    found = lineup(job['source'], raw)
    assert found[1].scene_ids == ('issue-2', 'issue-1-view') and found[1].about == ('issue-2',)
    assert found[0].about == ('issue-1', 'issue-1-view')
    shelf = json.loads((tmp_path / 'assets' / 'manifest.json').read_text())
    assert cut_pictures(job, raw, plan, settings, shelf, found)['issues'][1] == []


def test_two_issues_never_show_the_same_picture(tmp_path):
    """11/03 PM: one chip photo behind three issues. An issue whose first picture an earlier issue shows takes its next
    own one, else the plain background."""
    ffmpeg, settings, job, episode_json, plan = multi_cut(
        tmp_path, PM_TITLES[:3], {1: '핵심 이슈', 2: '핵심 이슈', 3: '함께 볼 이슈'})
    built = ShortsRenderer(settings, WordAligner()).build(job, plan, episode_json, tmp_path / 'out',
                                                          tones(tmp_path, [4, 1, 6, 6, 3, 3], ffmpeg))
    shown = scene_classes(built['page'])
    # Each 핵심 이슈 has its headline card (the illustration, never shown) and its photo card; issue 3 only the
    # illustration. Issue 1 takes the photo, so issue 2 and issue 3 are yellow.
    assert {i: shown[i][:2] for i in ('issue-1', 'issue-2', 'issue-3')} == {
        'issue-1': ('img/photo.png', False), 'issue-2': (None, False), 'issue-3': (None, False)}
    assert not any('picture' in f for f in built['findings'])


def test_an_issue_without_scenes_shows_the_plain_background(tmp_path):
    ffmpeg, settings, job, episode_json, plan = multi_cut(tmp_path, PM_TITLES[:2], {1: '핵심 이슈', 2: '함께 볼 이슈'},
                                                          skip=(2,))
    assert lineup(job['source'], episode_json)[1].scene_ids == ()
    shelf = json.loads((tmp_path / 'assets' / 'manifest.json').read_text())
    pictures = cut_pictures(job, episode_json, plan, settings, shelf, lineup(job['source'], episode_json))
    assert pictures['issues'][1] == []
    built = ShortsRenderer(settings, WordAligner()).build(job, plan, episode_json, tmp_path / 'out',
                                                          tones(tmp_path, [4, 1, 6, 3, 3], ffmpeg))
    assert scene_classes(built['page'])['issue-2'][:2] == (None, False)


def test_the_headline_breaks_after_its_first_comma(tmp_path):
    ffmpeg, settings, job = render_fixture(tmp_path)
    takes = tones(tmp_path, TAKES, ffmpeg)
    raw = shorts().model_dump(mode='json')
    # The headline's text, its breaks, whether each part is drawn on one line, and its size against the CSS size (92px).
    lines = ("[...document.querySelectorAll('.opener .h1')].map(e => [e.innerText, e.querySelectorAll('br').length,"
             " [...e.querySelectorAll('.part')].every(p => new Set([...p.getClientRects()].map(r => Math.round(r.top))).size === 1),"
             " parseFloat(getComputedStyle(e).fontSize) / 92])")
    shown = {}
    # The owner's 10/20 headline broke mid-phrase ('나스닥 1.11% 반등, AI 칩 / 살 돈엔 금리 10% 이상').
    for name, headline in (('comma', '나스닥 1.11% 반등, AI 칩 살 돈엔 금리 10% 이상'), ('fixture', raw['hook']['headline']),
                           ('wide', '반도체, 미국 증시를 이끌었지만 비기술 업종 확산은 아직 혼조였다'), ('plain', '반도체가 이끈 미국 증시'),
                           ('long', '다우 1.02% 올랐지만, 반대매매에 LIG D&A 제재까지')):
        raw['hook']['headline'] = headline
        built = ShortsRenderer(settings, WordAligner()).build(job, ShortsPlan.model_validate(raw), episode().model_dump(mode='json'),
                                                              tmp_path / name, takes)
        [[shown[name]], fullwidth] = on_page(built['page'], [lines, "headline('반도체 주도，확산은 아직')"])
    # Its second part needs the headline ~13% smaller to fit one line; the fixture's fits at the headline size.
    assert shown['comma'][:3] == ['나스닥 1.11% 반등,\nAI 칩 살 돈엔 금리 10% 이상', 1, True] and 0.85 <= shown['comma'][3] < 0.9
    assert shown['fixture'] == ['반도체가 이끈 미국 증시,\n확산은 아직', 1, True, 1]
    # A second part that cannot fit one line even 15% smaller: the headline wraps as written, at its size.
    assert shown['wide'] == ['반도체, 미국 증시를 이끌었지만 비기술 업종 확산은 아직 혼조였다', 0, True, 1]
    assert shown['plain'] == ['반도체가 이끈 미국 증시', 0, True, 1]
    # 10/21: a second part too long for one line wraps below the break, and 'LIG D&A' stays on one line.
    assert shown['long'] == ['다우 1.02% 올랐지만,\n반대매매에 LIG\u00a0D&A 제재까지', 1, False, 1]
    assert '<br class="comma">' in fullwidth and '반도체 주도，</span>' in fullwidth


def test_each_issue_leads_with_its_line_and_the_list_rows_come_in_one_by_one(tmp_path):
    # Owner, 10/21: an issue led with a bare number; its one-line takeaway (its row in the list) now heads it. The list
    # says only its count (2026-10-27), so its rows come in one by one.
    ffmpeg, settings, job, episode_json, plan = multi_cut(tmp_path, PM_TITLES[:3], {1: '핵심 이슈', 2: '함께 볼 이슈', 3: '함께 볼 이슈'})
    built = ShortsRenderer(settings, WordAligner()).build(job, plan, episode_json, tmp_path / 'out',
                                                          tones(tmp_path, [4, 1, 6, 3, 3, 3], ffmpeg))
    assert 'at' not in built['ep']['scenes'][1]['data']
    [starts, heads] = on_page(built['page'], ["[...document.querySelectorAll('.agenda .row')].map(e => e.dataset.in.split(',')[0])",
                                              "[...document.querySelectorAll('.issue .ih')].map(e => e.innerText)"])
    assert starts == ['0.15', '0.45', '0.75'] and heads == [i.agenda for i in plan.issues]


def test_a_core_card_shows_what_it_means_and_a_brief_card_does_not(tmp_path):
    ffmpeg, settings, job, episode_json, plan = multi_cut(tmp_path, PM_TITLES[:2], {1: '핵심 이슈', 2: '함께 볼 이슈'})
    built = ShortsRenderer(settings, WordAligner()).build(job, plan, episode_json, tmp_path / 'out',
                                                          tones(tmp_path, [4, 1, 6, 3, 3], ffmpeg))
    assert [s['data']['tier'] for s in built['ep']['scenes'][2:4]] == ['core', 'brief']
    [cards] = on_page(built['page'], ["[...document.querySelectorAll('.scene.issue')].map(e => [e.querySelector('.card').className,"
                                      " e.querySelector('.tag')?.innerText || ''])"])
    assert cards == [['card', '그래서 · 수급 부담으로 이어질 수 있음'], ['card brief', '']]


def test_the_end_screen_answers_with_the_conclusion_and_points_to_the_episode(tmp_path):
    # Owner, 10/22: the question bar stays up over the list and the issues. Owner, 10/27: the cut answers it at the end.
    ffmpeg, settings, job = render_fixture(tmp_path)
    plan = shorts()
    built = ShortsRenderer(settings, WordAligner()).build(job, plan, episode().model_dump(mode='json'), tmp_path / 'out',
                                                          tones(tmp_path, TAKES, ffmpeg))
    scenes = {s['id']: s for s in built['ep']['scenes']}
    bar = "[getComputedStyle(document.querySelector('#qbar')).opacity, document.querySelector('#qbar').innerText]"
    [[hidden, _]] = on_page(built['page'], [bar], t=1.0)  # the opener shows the question big itself
    [[shown, text]] = on_page(built['page'], [bar], t=scenes['semis']['t0'] + 1.0)
    assert float(hidden) == 0 and float(shown) == 1 and text == f'오늘의 질문{plan.hook.question}'
    end = scenes['outro']
    [found] = on_page(built['page'], ["[document.querySelector('.outro .oq').innerText, document.querySelector('.outro .play').innerText,"
                                      " document.querySelector('.outro .mailrow').innerText,"
                                      " [...document.querySelectorAll('.outro .sig span')].map(e => e.innerText)]"], t=end['t1'] - 0.3)
    assert found == [plan.close.conclusion, '본편 보기', OUTRO['mail_line'], plan.close.signals]
    [issues] = on_page(built['page'], [QA_JS], t=end['t1'] - 0.3)
    assert not issues, issues
    # A long question beside a long credit (a 48-character author is allowed): neither covers nor overlaps the other,
    # and the hidden bar never sits over the opener's or the outro's credit.
    raw = plan.model_dump(mode='json')
    raw['hook']['question'] = '외국인 매수 다음 장도 이어질까요?'  # 19 characters
    built = ShortsRenderer(settings, WordAligner()).build(job, ShortsPlan.model_validate(raw), episode().model_dump(mode='json'),
                                                          tmp_path / 'long', tones(tmp_path, TAKES, ffmpeg))
    page_js = built['page'] / 'episode.js'
    ep = json.loads(page_js.read_text().removeprefix('window.EP=').removesuffix(';'))
    for s in ep['scenes']:
        s['credit'] = '자료사진 · ' + 'Republic of Korea Armed Forces Photographer Kim' + ' · CC BY-SA 4.0'
    page_js.write_text('window.EP=' + json.dumps(ep, ensure_ascii=False) + ';')
    for s in ep['scenes']:
        [issues] = on_page(built['page'], [QA_JS], t=s['t1'] - 0.3)
        assert not issues, (s['id'], issues)


class HearingAligner(WordAligner):
    """Reports a misheard number in the issue's take (the one that says 에스앤피 500)."""

    def align(self, audio, expected):
        aligned = super().align(audio, expected)
        return {**aligned, 'findings': ['heard 1.92 as 192']} if '에스앤피' in expected else aligned


def test_heard_findings_are_kept_per_scene(tmp_path):
    ffmpeg, settings, job = render_fixture(tmp_path)
    manifest = ShortsRenderer(settings, HearingAligner()).render(job, shorts(), episode().model_dump(mode='json'),
                                                                 tmp_path / 'out', tones(tmp_path, TAKES, ffmpeg))
    assert manifest['review']['audio'] == {'semis': 'heard 1.92 as 192'}
    assert 'Scene semis: heard 1.92 as 192' in manifest['findings']
    # The depth stays with the scenes the analysis measures (spec: 장면 데이터에 표시).
    assert [s.get('tier') for s in manifest['scenes']] == [None, None, 'core', None]


class RecordingAligner(WordAligner):
    def __init__(self):
        self.expected = []

    def align(self, audio, expected):
        self.expected.append(expected)
        return super().align(audio, expected)


def test_each_take_is_checked_against_what_it_says(tmp_path):
    # A scene voiced again in Korean number words is aligned against those words, not the digits (review #3).
    ffmpeg, settings, job = render_fixture(tmp_path)
    aligner = RecordingAligner()
    said = ['훅 문장 구월 이십이일 아침 브리핑입니다.', '오늘 이슈는 한 가지입니다.', '에스앤피 오백이 일 점 구이 퍼센트 올랐습니다.',
            '정리하면, 반도체가 이끌었습니다.']
    ShortsRenderer(settings, aligner).build(job, shorts(), episode().model_dump(mode='json'), tmp_path / 'out',
                                            tones(tmp_path, TAKES, ffmpeg), texts=said)
    assert aligner.expected == said


def test_music_is_optional(tmp_path):
    av = pytest.importorskip('av')  # the cut is read back with PyAV (the video extra)

    from quant_company.video.shorts import music_track

    ffmpeg, settings, job = render_fixture(tmp_path)
    assert music_track(settings, job) is None  # no folder
    (tmp_path / 'assets' / 'music').mkdir()
    assert music_track(settings, job) is None  # an empty folder
    run([ffmpeg, '-y', '-v', 'error', '-f', 'lavfi', '-i', 'sine=frequency=220:sample_rate=44100:duration=3',
         str(tmp_path / 'assets' / 'music' / 'a.mp3')])
    assert music_track(settings, job) == tmp_path / 'assets' / 'music' / 'a.mp3'
    paths = tones(tmp_path, TAKES, ffmpeg)
    manifest = ShortsRenderer(settings, WordAligner()).render(job, shorts(), episode().model_dump(mode='json'),
                                                             tmp_path / 'out', paths)
    assert manifest['music'] == 'a.mp3'
    total = manifest['scenes'][-1]['t1']
    with av.open(str(tmp_path / 'out' / 'shorts.mp4')) as media:
        stream = media.streams.audio[0]
        assert float(stream.duration * stream.time_base) == pytest.approx(total, abs=.25)
    # The bed plays on under the outro's held silence, where no narration is left (the 3-s track loops).
    outro = manifest['scenes'][-1]
    report = subprocess.run([ffmpeg, '-hide_banner', '-ss', f"{outro['t1'] - 1.8:.2f}", '-t', '0.6', '-i',
                             str(tmp_path / 'out' / 'shorts.mp4'), '-af', 'volumedetect', '-f', 'null', '-'],
                            capture_output=True, text=True, check=True).stderr
    assert float(re.search(r'mean_volume: (-?[\d.]+) dB', report).group(1)) > -60
    # Several tracks take turns by the episode's date.
    (tmp_path / 'assets' / 'music' / 'b.mp3').write_bytes((tmp_path / 'assets' / 'music' / 'a.mp3').read_bytes())
    day = date.fromisoformat(job['source']['day'])
    assert music_track(settings, job).name == ['a.mp3', 'b.mp3'][day.toordinal() % 2]


def test_music_is_never_fatal_and_never_lifts_the_peak(tmp_path, monkeypatch):
    from quant_company.video import shorts as shorts_module
    from quant_company.video.shorts import mix_music

    ffmpeg = ffmpeg_binary()
    settings = Settings(video_artifact_dir=tmp_path, video_ffmpeg=ffmpeg, video_ffprobe='')
    # Clicks at the narration chain's 0.79 limit over a steady loud bed: too short for the ducking to catch, so without
    # a limiter after the mix the two add up past -2 dBFS (about -1.6 dB).
    narration, bed = tmp_path / 'narration.wav', tmp_path / 'bed.wav'
    click = '0.79*eq(mod(n\\,12000)\\,0)*gte(t\\,1)'
    run([ffmpeg, '-y', '-v', 'error', '-f', 'lavfi', '-i', f'aevalsrc={click}|{click}:s=48000:d=4', str(narration)])
    run([ffmpeg, '-y', '-v', 'error', '-f', 'lavfi', '-i', 'aevalsrc=0.9|0.9:s=48000:d=4', str(bed)])
    sound, music, found = mix_music(settings, tmp_path, narration, 4.0, bed)
    assert (sound, music, found) == (tmp_path / 'mixed.wav', 'bed.wav', [])
    report = subprocess.run([ffmpeg, '-hide_banner', '-i', str(sound), '-af', 'volumedetect', '-f', 'null', '-'],
                            capture_output=True, text=True, check=True).stderr
    assert float(re.search(r'max_volume: (-?[\d.]+) dB', report).group(1)) <= -2.0
    # A track FFmpeg cannot read, or a mix that hangs: the cut goes on with the narration alone.
    broken = tmp_path / 'broken.mp3'
    broken.write_bytes(b'not an mp3 at all' * 100)
    assert mix_music(settings, tmp_path, narration, 4.0, broken) == (
        narration, None, ['Music bed broken.mp3 could not be mixed; the cut has no music'])

    def hung(argv, timeout=600):
        raise subprocess.TimeoutExpired(argv, timeout)

    monkeypatch.setattr(shorts_module, 'run', hung)
    assert mix_music(settings, tmp_path, narration, 4.0, bed)[:2] == (narration, None)


class ShortsFileRenderer:
    """Writes the cut's files and one review frame per scene, like ShortsRenderer; heard: speech-to-text findings per
    scene for the first render."""

    def __init__(self, heard=None):
        self.calls, self.plans, self.texts, self.heard = [], [], [], heard or {}

    def render(self, job, plan, episode, directory, paths, stop=None, texts=None):
        self.calls.append((len(paths), paths[-1]))
        self.plans.append(plan)
        self.texts.append(texts)
        files = {'shorts.mp4': b'simulated-shorts', 'shorts.srt': b'1\n00:00:00,000 --> 00:00:01,000\nx\n',
                 'shorts-upload.txt': '[제목]\nS&P 500 1.92% 상승\n'.encode(), 'shorts-plan.json': plan.model_dump_json().encode()}
        for name, content in files.items():
            (directory / name).write_bytes(content)
        (directory / 'review').mkdir(exist_ok=True)
        ids = ['opener', 'agenda', *(i.id for i in plan.issues), 'outro']
        for n, scene in enumerate(ids):
            (directory / f'review/{n:02}-{scene}.jpg').write_bytes(b'\xff\xd8simulated-frame')
        heard, self.heard = self.heard, {}
        manifest = {'title': plan.title, 'duration': 46.0, 'qa_passed': True, 'findings': [], 'directory': str(directory),
                    'scenes': [{'id': i.id, 'type': 'issue'} for i in plan.issues],
                    'review': {'frames': [{'scene': s, 'file': f'review/{n:02}-{s}.jpg'} for n, s in enumerate(ids)],
                               'audio': heard},
                    'files': {n: checksum(directory / n) for n in files}}
        manifest['digest'] = digest(manifest)
        return manifest


class ShortsProvider(InspectingProvider):
    """The episode's simulated editors, with the Shorts review and inspection answered from their own queues: they share
    the episode's contracts and are told apart by request ID (video-<job>-shorts-review-N, -shorts-visual-N)."""

    def __init__(self, visual):
        from quant_company.video.contracts import VisualReview

        from .test_video import good_review

        super().__init__(visual)
        self.shorts_queues = {'review': [good_review()], 'visual': [VisualReview(passed=True, issues=[])]}

    async def run(self, request):
        for kind in ('review', 'visual'):
            if f'-shorts-{kind}-' in request.request_id:
                queue = self.shorts_queues[kind]
                self.queues[f'shorts-{kind}'] = queue
                saved, request = request, request.model_copy(update={'output_contract': f'shorts-{kind}'})
                response = await super().run(request)
                self.calls[-1] = saved
                return response
        return await super().run(request)


def shorts_calls(provider, kind):
    """The Shorts turns of one kind ('shorts' = writing and fixes, 'review', 'visual'), in order."""
    return [c for c in provider.calls if ('-shorts-' in c.request_id) and (
        c.output_contract == 'video_shorts_v1' if kind == 'shorts' else f'-shorts-{kind}-' in c.request_id)]


async def delivered_episode(store, tmp_path, monkeypatch, brief, clock=None):  # noqa: F811
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from quant_company.video.contracts import VisualReview

    store.settings.video_upload_enabled = store.settings.video_publish_enabled = False
    provider = ShortsProvider(visual=[VisualReview(passed=True, issues=[])])
    provider.queues['video_shorts_v1'] = [shorts()]
    job, speech = await produce_inspected(store, tmp_path, monkeypatch, provider, InspectedRenderer(), brief)
    assert job['state'] == 'delivering', job['error']
    with store.db.transaction() as conn:  # the dispatcher's receipt of the episode files (simulated)
        conn.execute("UPDATE video_jobs SET state='delivered' WHERE id=%s", (job['id'],))
    if clock is not None:  # midday: no next episode is due (shorts_store.QUIET)
        clock['at'] = datetime(2026, 9, 22, 12, 0, tzinfo=ZoneInfo('Asia/Seoul'))
    return job, provider, speech


async def shorts_ticks(store, provider, speech, renderer, job, limit=12):
    shorts_store = ShortsStore(store.company)
    for _ in range(limit):
        runner = VideoRunner(store.company, provider, speech)
        runner.shorts_renderer = renderer
        await runner.tick()
        with store.db.transaction() as conn:
            conn.execute('UPDATE video_shorts SET lease_until=NULL WHERE job_id=%s', (job['id'],))
        row = shorts_store.get(job['id'])
        if row and row['state'] not in SHORTS_ACTIVE:
            return row
    return shorts_store.get(job['id'])


async def test_a_delivered_episode_gets_its_shorts_in_the_same_thread(brief, video, tmp_path, monkeypatch):  # noqa: F811
    store, clock = video
    job, provider, speech = await delivered_episode(store, tmp_path, monkeypatch, brief, clock)
    renderer = ShortsFileRenderer()
    assert (await VideoRunner(store.company, provider, speech).tick())['state'] == 'idle'  # off by default
    store.settings.video_shorts_enabled = True
    takes = len(speech.calls)
    row = await shorts_ticks(store, provider, speech, renderer, job)
    assert row['state'] == 'delivering', row['error']
    [request], [review] = shorts_calls(provider, 'shorts'), shorts_calls(provider, 'review')
    assert request.request_id == f"video-{job['id']}-shorts-1" and episode().upload.title in request.prompt
    assert review.request_id == f"video-{job['id']}-shorts-review-1" and review.output_contract == 'video_review_v1'
    # Written at the episode script's effort and reviewed at the same effort (owner, 2026-10-28: "너가 최적으로
    # 진행해줘"): measured on the 10/27 close preview, xhigh found max's findings in a third of the time.
    assert request.reasoning_effort == review.reasoning_effort == job['policy']['effort'] == 'xhigh'
    assert job['policy']['review_effort'] == 'max'  # the episode's own review stays at max
    assert row['qa']['review_rounds'][0]['passed'] and row['qa']['review_findings'] == []
    count = 2 + len(shorts().issues) + 1
    assert len(speech.calls) - takes == count == 4
    assert speech.calls[-count]['text'].endswith(' 9월 22일 아침 브리핑입니다.')  # the hook first (owner, 10/22)
    assert speech.calls[-1]['text'].endswith(OUTRO['say'])
    assert renderer.calls == [(count, renderer.calls[0][1])]
    with store.db.transaction() as conn:
        message = conn.execute("SELECT o.text,o.thread_ts FROM outbox o WHERE o.id=%s", (row['delivery_message_id'],)).fetchone()
        keys = [r['id'].split(':', 1)[1] for r in conn.execute(
            "SELECT id FROM video_effects WHERE job_id=%s AND id LIKE %s", (job['id'], '%:shorts-speech-%')).fetchall()]
    assert message['text'].startswith('<@UHUMAN>\n쇼츠 준비 완료') and '이슈 1개' in message['text'] and len(keys) == count
    quiet_other_outbox(store, row['delivery_message_id'])
    slack = FakeSlack()
    assert await send(store, slack)
    assert [f['name'] for f in slack.uploaded.values()] == ['아침브리핑_20260922_쇼츠.mp4', '아침브리핑_20260922_쇼츠.srt',
                                                             '아침브리핑_20260922_쇼츠_업로드문안.txt']
    assert ShortsStore(store.company).get(job['id'])['state'] == 'delivered'
    # One cut per episode: nothing is made again.
    calls = len(provider.calls)
    await VideoRunner(store.company, provider, speech).tick()
    assert len(provider.calls) == calls


async def test_a_cut_receives_the_shorts_lessons_frozen_in_its_episode_job(brief, video, tmp_path, monkeypatch):  # noqa: F811
    store, clock = video
    job, provider, speech = await delivered_episode(store, tmp_path, monkeypatch, brief, clock)
    lessons = [{'id': '1', 'scope': 'thumbnail', 'text': '썸네일 교훈 본편 전용'},
               {'id': '2', 'scope': 'shorts', 'text': '쇼츠 첫 문장은 숫자 하나로'}]
    with store.db.transaction() as conn:
        conn.execute("UPDATE video_jobs SET policy=policy||%s WHERE id=%s", (Jsonb({'lessons': lessons}), job['id']))
    store.settings.video_shorts_enabled = True
    await shorts_ticks(store, provider, speech, ShortsFileRenderer(), job)
    request = next(c for c in provider.calls if c.output_contract == 'video_shorts_v1')
    assert '쇼츠 첫 문장은 숫자 하나로' in request.prompt and '썸네일 교훈 본편 전용' not in request.prompt


async def test_a_plan_of_the_old_shape_is_written_again(brief, video, tmp_path, monkeypatch):  # noqa: F811
    # A cut written before the release (issues cut from scenes, signals on the plan) waits between ticks with no lease
    # while the release swaps the worker: it is written again under the new shape, never a failed tick.
    store, clock = video
    job, provider, speech = await delivered_episode(store, tmp_path, monkeypatch, brief, clock)
    store.settings.video_shorts_enabled = True
    row = await shorts_ticks(store, provider, speech, ShortsFileRenderer(), job, limit=1)
    assert row['state'] == 'reviewing', row['error']
    old = {**row['plan'], 'signals': ['비기술 업종 확산', '한국 반도체 강세'], 'signals_narration': '확산을 봅니다.',
           'signals_claim_ids': ['b011']}
    old.pop('close')
    with store.db.transaction() as conn:
        conn.execute("UPDATE video_shorts SET state='synthesizing',plan=%s::jsonb WHERE job_id=%s", (json.dumps(old), job['id']))
    row = await shorts_ticks(store, provider, speech, ShortsFileRenderer(), job, limit=1)
    assert row['state'] == 'writing' and row['qa']['older_shape'] is True
    row = await shorts_ticks(store, provider, speech, ShortsFileRenderer(), job)
    assert row['state'] == 'delivering', row['error']
    assert [c.request_id.rsplit('-', 1)[-1] for c in shorts_calls(provider, 'shorts')] == ['1', '2']


async def test_a_cut_voiced_before_new_fixed_lines_voices_them_before_it_renders(brief, video, tmp_path, monkeypatch):  # noqa: F811
    # A release between ticks (10/21: the read list, the mail invitation): the rendering step finds a take it lacks.
    store, clock = video
    job, provider, speech = await delivered_episode(store, tmp_path, monkeypatch, brief, clock)
    store.settings.video_shorts_enabled = True
    row = await shorts_ticks(store, provider, speech, ShortsFileRenderer(), job, limit=1)
    for _ in range(12):
        if row['state'] == 'rendering':
            break
        row = await shorts_ticks(store, provider, speech, ShortsFileRenderer(), job, limit=1)
    assert row['state'] == 'rendering', row['error']
    with store.db.transaction() as conn:
        conn.execute("DELETE FROM video_effects WHERE job_id=%s AND id LIKE %s", (job['id'], '%:shorts-speech-3-%'))
    renderer, takes = ShortsFileRenderer(), len(speech.calls)
    row = await shorts_ticks(store, provider, speech, renderer, job, limit=1)
    assert row['state'] == 'synthesizing' and not renderer.calls
    row = await shorts_ticks(store, provider, speech, renderer, job)
    assert row['state'] == 'delivering', row['error']
    assert len(speech.calls) - takes == 1 and speech.calls[-1]['text'].endswith(OUTRO['say']) and len(renderer.calls) == 1


async def test_a_briefing_without_numbered_issues_spends_no_turn(brief, video, tmp_path, monkeypatch):  # noqa: F811
    store, clock = video
    job, provider, speech = await delivered_episode(store, tmp_path, monkeypatch, brief, clock)
    store.settings.video_shorts_enabled = True
    source = dict(store.get(job['id'])['source'])
    source['body'] = [re.sub(r'\*\d+\. ([^*]+)\*', r'*\1*', part) for part in source['body']]
    with store.db.transaction() as conn:
        conn.execute('UPDATE video_jobs SET source=%s::jsonb,source_digest=%s WHERE id=%s',
                     (json.dumps(source), digest(source), job['id']))
    row = await shorts_ticks(store, provider, speech, ShortsFileRenderer(), job)
    assert row['state'] == 'skipped' and row['error'] == 'too_few_issues' and not shorts_calls(provider, 'shorts')


def shorts_lease_left(store, job):
    with store.db.transaction() as conn:
        return conn.execute('SELECT lease_until-now() AS left FROM video_shorts WHERE job_id=%s', (job['id'],)).fetchone()['left']


async def test_a_worker_that_dies_mid_cut_leaves_it_to_the_next_within_minutes(brief, video, tmp_path, monkeypatch):  # noqa: F811
    """11/02 PM: the video worker ran out of memory at 19:12 mid-render; the cut's 60-minute claim held it until 20:10."""
    store, clock = video
    job, provider, speech = await delivered_episode(store, tmp_path, monkeypatch, brief, clock)
    store.settings.video_shorts_enabled = True
    shorts_store = ShortsStore(store.company)
    assert shorts_store.claim()['state'] == 'writing'
    # The worker dies here: nothing renews or clears its claim.
    assert shorts_store.claim() is None
    assert timedelta(0) < shorts_lease_left(store, job) <= timedelta(minutes=5)

    # A live worker renews it while the step runs; a step that saves nothing keeps the cut for its hour, as before.
    with store.db.transaction() as conn:
        conn.execute('UPDATE video_shorts SET lease_until=NULL WHERE job_id=%s', (job['id'],))
    monkeypatch.setattr(runner_module, 'RENEW_SECONDS', .05)
    runner, held = VideoRunner(store.company, provider, speech), []

    async def step(row, current):
        held.append(shorts_store.get(row['job_id'])['lease_until'])
        await asyncio.sleep(.3)
        held.append(shorts_store.get(row['job_id'])['lease_until'])

    runner.shorts_step = step
    await runner.tick()
    assert held[1] > held[0]
    assert timedelta(minutes=55) < shorts_lease_left(store, job) <= timedelta(minutes=60)


async def test_the_episode_goes_first_and_a_late_cut_is_given_up(brief, video, tmp_path, monkeypatch):  # noqa: F811
    store, clock = video
    job, provider, speech = await delivered_episode(store, tmp_path, monkeypatch, brief, clock)
    store.settings.video_shorts_enabled = True
    shorts_store = ShortsStore(store.company)
    with store.db.transaction() as conn:  # its script is still under review: nothing to cut yet
        conn.execute("UPDATE video_jobs SET state='reviewing' WHERE id=%s", (job['id'],))
    assert shorts_store.claim() is None and shorts_store.get(job['id']) is None  # an episode is in production
    with store.db.transaction() as conn:
        conn.execute("UPDATE video_jobs SET state='delivered' WHERE id=%s", (job['id'],))
    assert shorts_store.claim()['state'] == 'writing'
    with store.db.transaction() as conn:
        conn.execute("UPDATE video_shorts SET lease_until=NULL")
        newer = dict(job, id='00000000-0000-0000-0000-000000000001', version=2, state='superseded')
        conn.execute("""INSERT INTO video_jobs(id,edition_id,version,source_digest,source,policy,state,publish_deadline,
            created_at) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,now()+interval '1 minute')""",
                     (newer['id'], job['edition_id'], 2, job['source_digest'], json.dumps(job['source']),
                      json.dumps(job['policy']), 'superseded', job['publish_deadline']))
    assert shorts_store.claim() is None
    assert shorts_store.get(job['id'])['state'] == 'skipped' and shorts_store.get(job['id'])['error'] == 'superseded'
    with store.db.transaction() as conn:
        note = conn.execute("SELECT text FROM messages WHERE kind='video_status' AND text LIKE '쇼츠는 다음 회차%'").fetchone()
    assert note and not note['text'].startswith('<@')


async def test_shorts_leave_the_credits_the_next_episodes_need(brief, video, tmp_path, monkeypatch):  # noqa: F811
    store, clock = video
    job, provider, speech = await delivered_episode(store, tmp_path, monkeypatch, brief, clock)
    store.settings.video_shorts_enabled = True
    with store.db.transaction() as conn:
        spent = conn.execute('SELECT COALESCE(sum(credits),0) AS n FROM video_effects').fetchone()['n']
    store.settings.video_monthly_credit_limit = spent + 50  # less than the reserve kept for the next episodes
    takes = len(speech.calls)
    row = await shorts_ticks(store, provider, speech, ShortsFileRenderer(), job)
    assert row['state'] == 'skipped' and row['error'] == 'credit_reserve' and len(speech.calls) == takes


async def test_the_reserve_is_kept_in_the_month_not_in_the_episode_cap(brief, video, tmp_path, monkeypatch):  # noqa: F811
    store, clock = video
    job, provider, speech = await delivered_episode(store, tmp_path, monkeypatch, brief, clock)
    store.settings.video_shorts_enabled = True
    with store.db.transaction() as conn:
        spent = conn.execute('SELECT COALESCE(sum(credits),0) AS n FROM video_effects').fetchone()['n']
    store.settings.video_episode_credit_limit = spent + 5  # room for the cut's four takes, not for another 80
    row = await shorts_ticks(store, provider, speech, ShortsFileRenderer(), job)
    assert row['state'] == 'delivering', row['error']


async def test_no_cut_starts_while_the_next_episode_is_due_or_after_a_stuck_one(brief, video, tmp_path, monkeypatch):  # noqa: F811
    from datetime import datetime
    from zoneinfo import ZoneInfo

    store, clock = video
    job, provider, speech = await delivered_episode(store, tmp_path, monkeypatch, brief, clock)
    store.settings.video_shorts_enabled = True
    shorts_store = ShortsStore(store.company)
    clock['at'] = datetime(2026, 9, 22, 16, 30, tzinfo=ZoneInfo('Asia/Seoul'))  # the close brief's episode is due
    assert shorts_store.claim() is None and shorts_store.get(job['id']) is None
    clock['at'] = datetime(2026, 9, 22, 12, 0, tzinfo=ZoneInfo('Asia/Seoul'))
    with store.db.transaction() as conn:  # an older episode stuck in production for days no longer holds the cuts
        conn.execute("""INSERT INTO video_jobs(id,edition_id,version,source_digest,source,policy,state,publish_deadline,
            created_at) VALUES(%s,%s,3,%s,%s,%s,'queued',%s,now()-interval '3 days')""",
                     ('00000000-0000-0000-0000-000000000003', job['edition_id'], job['source_digest'],
                      json.dumps(job['source']), json.dumps(job['policy']), job['publish_deadline']))
    assert shorts_store.claim()['state'] == 'writing'


async def test_the_morning_cut_starts_once_its_episode_and_mail_are_out(brief, video, tmp_path, monkeypatch):  # noqa: F811
    from datetime import datetime
    from zoneinfo import ZoneInfo

    store, clock = video
    job, provider, speech = await delivered_episode(store, tmp_path, monkeypatch, brief, clock)
    store.settings.video_shorts_enabled = True
    shorts_store = ShortsStore(store.company)
    assert job['source']['day'] == '2026-09-22' and job['source']['edition_kind'] == 'am'
    clock['at'] = datetime(2026, 9, 23, 8, 0, tzinfo=ZoneInfo('Asia/Seoul'))  # the next morning's brief is due
    assert shorts_store.claim() is None
    clock['at'] = datetime(2026, 9, 22, 16, 30, tzinfo=ZoneInfo('Asia/Seoul'))  # an AM episode leaves the close window
    assert shorts_store.claim() is None
    clock['at'] = datetime(2026, 9, 22, 8, 0, tzinfo=ZoneInfo('Asia/Seoul'))  # that morning's episode is out
    with store.db.transaction() as conn:  # its mail still waits for the model
        conn.execute("""INSERT INTO newsletter_issues(id,edition_id,state,auto,max_attempts,fallback_at,expires_at)
            VALUES(%s,%s,'writing',true,2,now()+interval '30 minutes',now()+interval '12 hours')""",
                     ('00000000-0000-0000-0000-000000000004', job['edition_id']))
    assert shorts_store.claim() is None and shorts_store.get(job['id']) is None
    with store.db.transaction() as conn:  # past its fallback time the mail no longer needs the model
        conn.execute("UPDATE newsletter_issues SET fallback_at=now()-interval '1 minute'")
    assert shorts_store.claim()['state'] == 'writing'


async def test_the_close_cut_starts_once_the_close_episode_is_out(brief, video, tmp_path, monkeypatch):  # noqa: F811
    from datetime import datetime
    from zoneinfo import ZoneInfo

    store, clock = video
    job, provider, speech = await delivered_episode(store, tmp_path, monkeypatch, brief, clock)
    store.settings.video_shorts_enabled = True
    with store.db.transaction() as conn:
        conn.execute("""UPDATE video_jobs SET source=jsonb_set(source,'{edition_kind}','"close"') WHERE id=%s""",
                     (job['id'],))
    clock['at'] = datetime(2026, 9, 23, 7, 0, tzinfo=ZoneInfo('Asia/Seoul'))  # a close episode leaves the morning window
    assert ShortsStore(store.company).claim() is None
    clock['at'] = datetime(2026, 9, 22, 18, 30, tzinfo=ZoneInfo('Asia/Seoul'))
    assert ShortsStore(store.company).claim()['state'] == 'writing'


def in_production(store, job, state='inspecting', edition='close'):
    """The episode back in production past its script, its own step holding its lease (like an episode whose visual
    review is running). A closing episode by default: its cut waits for it, while a morning cut goes first (FIRST)."""
    with store.db.transaction() as conn:
        conn.execute("""UPDATE video_jobs SET state=%s,lease_until=now()+interval '1 hour',
            policy=jsonb_set(policy,'{edition}',to_jsonb(%s::text)) WHERE id=%s""", (state, edition, job['id']))


def deliver(store, job, plan_sql='plan'):
    """The dispatcher's receipt of the episode files; plan_sql: the delivered plan as its final edits left it."""
    with store.db.transaction() as conn:
        conn.execute(f"UPDATE video_jobs SET state='delivered',lease_until=NULL,plan={plan_sql} WHERE id=%s", (job['id'],))
        conn.execute('UPDATE video_shorts SET lease_until=NULL WHERE job_id=%s', (job['id'],))


def api_only(calls):
    return [getattr(c, 'api_only', False) for c in calls]


def on_fargate(monkeypatch, store, renderer):
    """Renders on the render task (production): simulated by the file renderer instead of an ECS task."""
    store.settings.video_render_backend = 'remote'

    async def remote(self, row, job, plan, takes, directory, texts, qa):
        paths = await self.fetch_audio(job, takes, directory)
        return renderer.render(job, plan, job['plan'], directory, paths, None, texts)
    monkeypatch.setattr('quant_company.video.runner.VideoRunner.shorts_render_remote', remote)


async def shorts_until(store, provider, speech, job, states, limit=12):
    """Shorts ticks until the cut reaches one of the states."""
    shorts_store = ShortsStore(store.company)
    for _ in range(limit):
        await VideoRunner(store.company, provider, speech).tick()
        with store.db.transaction() as conn:
            conn.execute('UPDATE video_shorts SET lease_until=NULL WHERE job_id=%s', (job['id'],))
        row = shorts_store.get(job['id'])
        if row and row['state'] in states:
            return row
    return shorts_store.get(job['id'])


async def test_a_cut_is_written_beside_its_episode_once_the_script_is_final(brief, video, tmp_path, monkeypatch):  # noqa: F811
    # Owner, 2026-11-05: the cut is written and reviewed while its episode is still in production, voiced and rendered
    # once the episode is out.
    store, clock = video
    job, provider, speech = await delivered_episode(store, tmp_path, monkeypatch, brief, clock)
    store.settings.video_shorts_enabled = True
    shorts_store = ShortsStore(store.company)
    in_production(store, job, 'reviewing')  # its script may still change
    assert shorts_store.claim() is None and shorts_store.get(job['id']) is None
    in_production(store, job, 'rendering')
    row = shorts_store.claim()
    assert row['state'] == 'writing'
    # Written against the episode as it is now; its final edits are checked after the delivery.
    assert row['qa']['episode'] == {'plan': job['plan'], 'concerns': job['qa'].get('review_findings', [])}
    with store.db.transaction() as conn:
        conn.execute("UPDATE video_shorts SET state='synthesizing',lease_until=NULL")
    assert shorts_store.claim() is None  # written and reviewed: the voice waits for the episode
    deliver(store, job)
    assert shorts_store.claim()['state'] == 'synthesizing'


async def test_a_morning_cut_goes_out_before_its_episode_once_its_pictures_are_final(brief, video, tmp_path, monkeypatch):  # noqa: F811
    # Owner, 2026-11-06: the morning cut is voiced, rendered and inspected beside its episode, so it can be up before
    # the market opens; it waits only until the episode's pictures are final (the episode is rendering).
    from quant_company.video.shorts_store import delivery_text

    store, clock = video
    job, provider, speech = await delivered_episode(store, tmp_path, monkeypatch, brief, clock)
    store.settings.video_shorts_enabled = True
    shorts_store = ShortsStore(store.company)
    in_production(store, job, 'rendering', edition='am')
    assert shorts_store.claim()['state'] == 'writing'
    with store.db.transaction() as conn:
        conn.execute("UPDATE video_shorts SET state='synthesizing',lease_until=NULL")
    in_production(store, job, 'synthesizing', edition='am')  # the episode's pictures may still change
    assert shorts_store.claim() is None
    in_production(store, job, 'rendering', edition='am')
    assert shorts_store.claim()['state'] == 'synthesizing'
    with store.db.transaction() as conn:
        conn.execute("UPDATE video_shorts SET state='writing',lease_until=NULL")
    in_production(store, job, 'inspecting', edition='am')
    takes, renderer = len(speech.calls), ShortsFileRenderer()
    on_fargate(monkeypatch, store, renderer)
    handed = []
    monkeypatch.setattr(VideoRunner, 'early_provider', property(lambda self: Handed(self._provider, handed)))
    row = await shorts_ticks(store, provider, speech, renderer, job)
    assert row['state'] == 'delivering', row['error']
    assert store.get(job['id'])['state'] == 'inspecting'  # out before its episode
    assert len(speech.calls) - takes == 4 and len(renderer.calls) == 1
    # Every turn of the cut keeps off the episode's subscription slot while the episode runs: the runtime gives it the
    # Shorts' own (2026-11-18), so it is no longer asked of the API lane alone; each is handed over at once.
    cut = shorts_calls(provider, 'shorts') + shorts_calls(provider, 'review') + shorts_calls(provider, 'visual')
    assert api_only(shorts_calls(provider, 'shorts')) == api_only(shorts_calls(provider, 'visual')) == [False]
    assert sorted(handed) == sorted(c.request_id for c in cut) and len(cut) == 3
    with store.db.transaction() as conn:
        text = conn.execute("SELECT text FROM messages WHERE kind='video_shorts' ORDER BY created_at DESC LIMIT 1").fetchone()
    assert '본편보다 먼저 준비됐습니다' in text['text']
    assert '본편보다 먼저' in delivery_text(job, {'title': 't'}, early=True)
    assert '본편보다 먼저' not in delivery_text(job, {'title': 't'})


async def test_a_morning_cut_meets_the_episodes_later_edits_before_it_goes_out(brief, video, tmp_path, monkeypatch):  # noqa: F811
    # Review of the morning-first change: the episode's final check can still edit its screens after the cut was
    # checked; the cut never goes out with a number the episode took off.
    store, clock = video
    job, provider, speech = await delivered_episode(store, tmp_path, monkeypatch, brief, clock)
    store.settings.video_shorts_enabled = True
    in_production(store, job, 'inspecting', edition='am')
    renderer = ShortsFileRenderer()
    on_fargate(monkeypatch, store, renderer)
    row = await shorts_until(store, provider, speech, job, ('inspecting',))
    assert row['state'] == 'inspecting' and len(renderer.calls) == 1
    with store.db.transaction() as conn:  # the episode's screen fix changed a number the cut shows
        conn.execute("UPDATE video_jobs SET plan=replace(plan::text,'1.92','1.95')::jsonb WHERE id=%s", (job['id'],))
    row = await shorts_until(store, provider, speech, job, ('writing', 'delivering'))
    assert row['state'] == 'writing'  # never delivered against the old episode
    second = await shorts_until(store, provider, speech, job, ('reviewing', 'synthesizing'), limit=2)
    prompt = shorts_calls(provider, 'shorts')[-1].prompt
    assert "Number ['1.92'] in issue semis is not in the delivered episode" in prompt and second is not None
    assert ShortsStore(store.company).get(job['id'])['qa']['episode']['plan'] == store.get(job['id'])['plan']


async def test_a_morning_look_the_runtime_refuses_is_asked_again_as_a_new_request(brief, video, tmp_path, monkeypatch):  # noqa: F811
    from quant_company.video.contracts import VisualReview

    store, clock = video
    job, provider, speech = await delivered_episode(store, tmp_path, monkeypatch, brief, clock)
    store.settings.video_shorts_enabled = True
    in_production(store, job, 'inspecting', edition='am')
    renderer = ShortsFileRenderer()
    on_fargate(monkeypatch, store, renderer)
    refused = ProviderFault('busy', 'Claude is already executing a review.', 10)  # the Shorts' slot is taken
    provider.shorts_queues['visual'] = [refused, refused, VisualReview(passed=True, issues=[])]
    row = await shorts_until(store, provider, speech, job, ('inspecting',))
    for _ in range(2):
        await VideoRunner(store.company, provider, speech).tick()
        with store.db.transaction() as conn:
            conn.execute('UPDATE video_shorts SET lease_until=NULL WHERE job_id=%s', (job['id'],))
    assert ShortsStore(store.company).get(job['id'])['qa']['look_refused'] == 2
    deliver(store, job)  # the episode is out: the look waits for its answer as usual
    row = await shorts_ticks(store, provider, speech, renderer, job)
    assert row['state'] == 'delivering', row['error']
    looks = shorts_calls(provider, 'visual')
    assert [c.request_id.rsplit('shorts-', 1)[1] for c in looks] == ['visual-1', 'visual-1-r1', 'visual-1-r2']
    assert api_only(looks) == [False, False, False]


async def test_a_morning_cut_never_renders_on_the_worker_while_its_episode_runs(brief, video, tmp_path, monkeypatch):  # noqa: F811
    store, clock = video
    job, provider, speech = await delivered_episode(store, tmp_path, monkeypatch, brief, clock)
    store.settings.video_shorts_enabled = True
    in_production(store, job, 'inspecting', edition='am')
    renderer = ShortsFileRenderer()  # the worker's own render (no render task configured)
    row = await shorts_until(store, provider, speech, job, ('rendering',))
    await shorts_until(store, provider, speech, job, ('inspecting',), limit=2)
    row = ShortsStore(store.company).get(job['id'])
    assert row['state'] == 'rendering' and row['error'] == 'episode_first' and not renderer.calls


class Handed:
    """The worker's short-wait client (VideoRunner.early_provider): records the turns it handed over."""

    def __init__(self, provider, handed):
        self.provider, self.handed = provider, handed

    async def run(self, request):
        self.handed.append(request.request_id)
        return await self.provider.run(request)


async def test_a_cut_beside_its_episode_hands_its_turns_over_and_is_voiced_after_the_episode(brief, video, tmp_path, monkeypatch):  # noqa: F811
    store, clock = video
    job, provider, speech = await delivered_episode(store, tmp_path, monkeypatch, brief, clock)
    store.settings.video_shorts_enabled = True
    in_production(store, job)
    handed = []
    monkeypatch.setattr(VideoRunner, 'early_provider', property(lambda self: Handed(self._provider, handed)))
    takes, renderer = len(speech.calls), ShortsFileRenderer()
    row = await shorts_ticks(store, provider, speech, renderer, job, limit=4)
    assert row['state'] == 'synthesizing' and len(speech.calls) == takes and not renderer.calls
    # Owner, 2026-11-18: the cut's turns no longer wait for the API lane beside the episode. They take it first and
    # otherwise the Shorts' own subscription slot (claude_runner.LOCKS), never the episode's, and are handed over at
    # once so the worker goes back to the episode.
    cut = shorts_calls(provider, 'shorts') + shorts_calls(provider, 'review')
    assert sorted(handed) == sorted(c.request_id for c in cut) and len(cut) == 2 and api_only(cut) == [False, False]
    deliver(store, job)
    row = await shorts_ticks(store, provider, speech, renderer, job)
    assert row['state'] == 'delivering', row['error']
    assert len(speech.calls) - takes == 4 and len(renderer.calls) == 1
    # Once the episode is out a turn waits for its answer as usual.
    assert len(handed) == 2 and api_only(shorts_calls(provider, 'visual')) == [False]
    assert len(shorts_calls(provider, 'shorts')) == 1


async def test_a_turn_the_runtime_refuses_beside_the_episode_uses_no_attempt(brief, video, tmp_path, monkeypatch):  # noqa: F811
    store, clock = video
    job, provider, speech = await delivered_episode(store, tmp_path, monkeypatch, brief, clock)
    store.settings.video_shorts_enabled = True
    in_production(store, job)
    refused = ProviderFault('busy', 'Claude is already executing a review.', 10)  # the Shorts' slot is taken
    provider.queues['video_shorts_v1'] = [refused, shorts()]
    provider.shorts_queues['review'] = [refused, good_review()]
    row = await shorts_ticks(store, provider, speech, ShortsFileRenderer(), job, limit=6)
    assert row['state'] == 'synthesizing', row['error']
    assert [a['outcome'] for a in row['qa']['attempts']] == ['lane_refused', 'passed']
    assert [r.get('outcome', r['passed']) for r in row['qa']['review_rounds']] == ['lane_refused', True]
    assert row['qa']['review_findings'] == []
    # Nothing ran: the next ask is a new request.
    assert [c.request_id.rsplit('-', 1)[-1] for c in shorts_calls(provider, 'shorts')] == ['1', '2']
    assert [c.request_id.rsplit('-', 1)[-1] for c in shorts_calls(provider, 'review')] == ['1', '2']


async def test_a_turn_refused_beside_the_episode_is_asked_again_a_minute_later_at_the_soonest(brief, video, tmp_path, monkeypatch):  # noqa: F811
    # The Shorts' slot answers busy in 10 seconds; a superseded cut's turn may hold it for the process limit, and each
    # ask is a new request, so the cut asks again no sooner than a minute later.
    store, clock = video
    job, provider, speech = await delivered_episode(store, tmp_path, monkeypatch, brief, clock)
    store.settings.video_shorts_enabled = True
    in_production(store, job)
    provider.queues['video_shorts_v1'] = [ProviderFault('busy', 'Claude is already executing a review.', 10), shorts()]
    await VideoRunner(store.company, provider, speech).tick()
    with store.db.transaction() as conn:
        row = conn.execute('SELECT error,extract(epoch FROM lease_until-now()) AS wait FROM video_shorts WHERE job_id=%s',
                           (job['id'],)).fetchone()
    assert row['error'] == 'lane_busy' and 50 < row['wait'] <= 60


async def test_a_turn_still_running_when_the_episode_is_out_is_asked_again_as_it_was_sent(brief, video, tmp_path, monkeypatch):  # noqa: F811
    store, clock = video
    job, provider, speech = await delivered_episode(store, tmp_path, monkeypatch, brief, clock)
    store.settings.video_shorts_enabled = True
    in_production(store, job)
    provider.queues['video_shorts_v1'] = [ProviderFault('pending', 'The model turn is still running.', 30), shorts()]
    await VideoRunner(store.company, provider, speech).tick()
    assert ShortsStore(store.company).get(job['id'])['error'] == 'model_pending'
    deliver(store, job)
    row = await shorts_ticks(store, provider, speech, ShortsFileRenderer(), job)
    assert row['state'] == 'delivering', row['error']
    first, again = shorts_calls(provider, 'shorts')
    # The runtime keys the turn by its ID and input: the same request again, or the answer would be lost.
    assert first == again and api_only([first]) == [False]


async def test_a_turn_asked_of_the_api_lane_alone_before_the_shorts_slot_is_asked_again_unchanged(brief, video, tmp_path, monkeypatch):  # noqa: F811
    # A release on 2026-11-18 may land while a cut's turn, asked of the API lane alone by the release before, still
    # runs: it is asked again exactly as first sent, or the runtime's receipt would not match and the answer be lost.
    from quant_company.providers.claude_runner import ClaudeRequest
    from quant_company.video.contracts import digest

    store, clock = video
    job, provider, speech = await delivered_episode(store, tmp_path, monkeypatch, brief, clock)
    store.settings.video_shorts_enabled = True
    in_production(store, job)
    provider.queues['video_shorts_v1'] = [ProviderFault('pending', 'The model turn is still running.', 30), shorts()]
    await VideoRunner(store.company, provider, speech).tick()
    (sent,) = shorts_calls(provider, 'shorts')
    before = ClaudeRequest.model_validate(sent.model_dump() | {'api_only': True})
    with store.db.transaction() as conn:  # how the release before recorded it
        conn.execute('UPDATE video_effects SET request_digest=%s WHERE id=%s',
                     (digest(before.model_dump(mode='json')), f"{job['id']}:shorts-1"))
    await shorts_until(store, provider, speech, job, ('reviewing',), limit=2)
    first, again = shorts_calls(provider, 'shorts')
    assert again == before and api_only([first, again]) == [False, True]


async def test_a_cut_written_beside_its_episode_is_checked_against_the_delivered_one(brief, video, tmp_path, monkeypatch):  # noqa: F811
    store, clock = video
    job, provider, speech = await delivered_episode(store, tmp_path, monkeypatch, brief, clock)
    store.settings.video_shorts_enabled = True
    in_production(store, job)
    row = await shorts_ticks(store, provider, speech, ShortsFileRenderer(), job, limit=4)
    assert row['state'] == 'synthesizing'
    # The final editor reworded a title after the cut was written; every number the cut shows is still there.
    deliver(store, job, "jsonb_set(plan,'{upload,title}',to_jsonb((plan->'upload'->>'title')||' !'))")
    row = await shorts_ticks(store, provider, speech, ShortsFileRenderer(), job)
    assert row['state'] == 'delivering', row['error']
    assert len(shorts_calls(provider, 'shorts')) == 1
    assert row['qa']['episode']['plan'] == store.get(job['id'])['plan']


async def test_a_cut_the_delivered_episode_no_longer_supports_is_written_again(brief, video, tmp_path, monkeypatch):  # noqa: F811
    store, clock = video
    job, provider, speech = await delivered_episode(store, tmp_path, monkeypatch, brief, clock)
    store.settings.video_shorts_enabled = True
    in_production(store, job)
    row = await shorts_ticks(store, provider, speech, ShortsFileRenderer(), job, limit=4)
    assert row['state'] == 'synthesizing'
    # The final editor's fix took the cut's 1.92% off the episode's screens.
    deliver(store, job, "replace(plan::text,'1.92','1.95')::jsonb")
    takes = len(speech.calls)
    for _ in range(2):
        await VideoRunner(store.company, provider, speech).tick()
        with store.db.transaction() as conn:
            conn.execute('UPDATE video_shorts SET lease_until=NULL WHERE job_id=%s', (job['id'],))
    assert len(speech.calls) == takes  # nothing voiced from the cut the episode no longer supports
    first, second = shorts_calls(provider, 'shorts')
    assert "Number ['1.92'] in issue semis is not in the delivered episode" in second.prompt
    assert '1.95' in second.prompt and api_only([second]) == [False]
    assert ShortsStore(store.company).get(job['id'])['qa']['episode']['plan'] == store.get(job['id'])['plan']


def test_a_turn_beside_the_episode_hands_the_worker_back_within_seconds(video):  # noqa: F811
    from pydantic import SecretStr

    store, _ = video
    store.settings.model_runtime_token = SecretStr('simulated-token')
    runner = VideoRunner(store.company)
    # claude-runtime keeps running a turn the client stopped waiting for: the cut asks, and the episode's next step
    # runs while the turn thinks.
    assert runner.early_provider.timeout_seconds == runner_module.EARLY_WAIT_SECONDS
    assert runner_module.EARLY_WAIT_SECONDS <= 10 < runner.provider.timeout_seconds


async def test_a_lost_completion_keeps_the_file_receipt(brief, video, tmp_path, monkeypatch):  # noqa: F811
    store, clock = video
    job, provider, speech = await delivered_episode(store, tmp_path, monkeypatch, brief, clock)
    store.settings.video_shorts_enabled = True
    row = await shorts_ticks(store, provider, speech, ShortsFileRenderer(), job)
    shorts_store = ShortsStore(store.company)
    shorts_store.delivery_receipt(row['delivery_message_id'], {'files': [{'id': 'F1', 'uploaded': True}], 'complete_requested': True})
    with store.db.transaction() as conn:  # the dispatcher died after asking Slack to share the files
        conn.execute("UPDATE outbox SET status='uncertain' WHERE id=%s", (row['delivery_message_id'],))
    assert shorts_store.sync_deliveries() == 1
    current = shorts_store.get(job['id'])
    assert current['state'] == 'delivery_uncertain' and current['qa']['delivery']['files'][0]['id'] == 'F1'
    with store.db.transaction() as conn:
        note = conn.execute("SELECT o.text FROM outbox o JOIN messages m ON m.id=o.id WHERE m.text LIKE %s",
                            ('%쇼츠 파일 전달 결과 확인 필요%',)).fetchone()
    assert note['text'].startswith('<@UHUMAN>\n') and '서버 보관 경로' in note['text']


async def test_a_lost_turn_is_asked_again_as_a_new_attempt(brief, video, tmp_path, monkeypatch):  # noqa: F811
    store, clock = video
    job, provider, speech = await delivered_episode(store, tmp_path, monkeypatch, brief, clock)
    store.settings.video_shorts_enabled = True
    provider.queues['video_shorts_v1'] = [ProviderFault('uncertain', 'the CLI exited'), shorts()]
    row = await shorts_ticks(store, provider, speech, ShortsFileRenderer(), job)
    assert row['state'] == 'delivering', row['error']
    assert [a['outcome'] for a in row['qa']['attempts']] == ['uncertain', 'passed']
    keys = [c.request_id.rsplit('-', 1)[-1] for c in provider.calls if c.output_contract == 'video_shorts_v1']
    assert keys == ['1', '2']


def given_up(store, job, checks):
    """The cut as a worker before CHECKS 4 left it: skipped on its checks, at that version of them."""
    with store.db.transaction() as conn:
        conn.execute("UPDATE video_shorts SET state='skipped',error='check_failed',lease_until=NULL,"
                     "qa=qa||jsonb_build_object('checks',%s::int) WHERE job_id=%s", (checks, job['id']))


def shorts_keys(provider):
    return [c.request_id.rsplit('-', 1)[-1] for c in shorts_calls(provider, 'shorts')]


async def test_a_cut_given_up_on_older_checks_is_checked_again_without_a_new_turn(brief, video, tmp_path, monkeypatch):  # noqa: F811
    store, clock = video
    job, provider, speech = await delivered_episode(store, tmp_path, monkeypatch, brief, clock)
    store.settings.video_shorts_enabled = True
    provider.queues['video_shorts_v1'] = [shorts(), shorts(), shorts()]
    checks = runner_module.shorts_violations
    monkeypatch.setattr(runner_module, 'shorts_violations', lambda plan, source, episode, issues: ['an older check'])
    row = await shorts_ticks(store, provider, speech, ShortsFileRenderer(), job, limit=3)
    assert row['state'] == 'writing' and [a['outcome'] for a in row['qa']['attempts']] == ['check_failed'] * 3
    given_up(store, job, CHECKS)
    shorts_store = ShortsStore(store.company)
    assert shorts_store.claim() is None  # given up on the current checks: not looked at again
    monkeypatch.setattr(runner_module, 'shorts_violations', checks)
    given_up(store, job, CHECKS - 1)  # as if given up before this version of the checks
    turns = len(shorts_calls(provider, 'shorts'))
    row = await shorts_ticks(store, provider, speech, ShortsFileRenderer(), job)
    assert row['state'] == 'delivering', row['error']
    assert len(shorts_calls(provider, 'shorts')) == turns  # the written versions, no new writing turn
    assert row['qa']['attempts'][-1]['recheck'] == {'checks': CHECKS, 'findings': []}
    assert 'recheck' not in row['qa'] and row['plan'] == shorts().model_dump(mode='json')


async def test_the_cut_given_up_by_the_old_worker_in_the_release_is_written_again(brief, video, tmp_path, monkeypatch):  # noqa: F811
    # 10/20 PM: the v1 worker claimed the cut at 19:00 while claude-runtime already wrote the v2 plan, so all three turns
    # were rejected and the cut was skipped on checks 3 with no version written.
    store, clock = video
    job, provider, speech = await delivered_episode(store, tmp_path, monkeypatch, brief, clock)
    store.settings.video_shorts_enabled = True
    provider.queues['video_shorts_v1'] = [ProviderFault('invalid_output', 'hook: Extra inputs are not permitted; scenes: Field required')]
    row = await shorts_ticks(store, provider, speech, ShortsFileRenderer(), job, limit=3)
    assert [a['outcome'] for a in row['qa']['attempts']] == ['rejected'] * 3
    assert CHECKS == 5
    given_up(store, job, 3)
    provider.queues['video_shorts_v1'] = [shorts()]
    row = await shorts_ticks(store, provider, speech, ShortsFileRenderer(), job)
    assert row['state'] == 'delivering', row['error']
    assert [a['outcome'] for a in row['qa']['attempts']] == ['rejected'] * 3 + ['passed'] and 'recheck' not in row['qa']
    assert shorts_keys(provider) == ['1', '2', '3', '4']


async def test_a_cut_is_produced_with_its_fewest_findings_after_the_last_version(brief, video, tmp_path, monkeypatch):  # noqa: F811
    store, clock = video
    job, provider, speech = await delivered_episode(store, tmp_path, monkeypatch, brief, clock)
    store.settings.video_shorts_enabled = True
    titles = [f'반도체가 이끈 미국 증시 {name}판' for name in ('첫', '둘째', '셋째', '넷째', '다섯째')]
    found = {t: [f'{t} 지적 {"가나다라"[k]}' for k in range(n)] for t, n in zip(titles, (3, 1, 2, 1, 4), strict=True)}
    provider.queues['video_shorts_v1'] = [shorts(title=t) for t in titles]
    monkeypatch.setattr(runner_module, 'shorts_violations', lambda plan, source, episode, issues: found[plan.title])
    row = await shorts_ticks(store, provider, speech, ShortsFileRenderer(), job, limit=16)  # 5 versions, 5 takes, render
    assert row['state'] == 'delivering', row['error']
    assert [a['outcome'] for a in row['qa']['attempts']] == ['check_failed'] * 5 and shorts_keys(provider) == ['1', '2', '3', '4', '5']
    # One finding each in the second and the fourth version: the latest is produced, its finding in the thread.
    assert row['plan']['title'] == titles[3] and row['qa']['shipped_attempt'] == 4
    assert row['qa']['shipped_with_findings'] == ['반도체가 이끈 미국 증시 넷째판 지적 가']
    with store.db.transaction() as conn:
        text = conn.execute('SELECT text FROM outbox WHERE id=%s', (row['delivery_message_id'],)).fetchone()['text']
    assert '자동 검사 지적 1건(아래, 제작은 계속함)' in text and '• 대본: 반도체가 이끈 미국 증시 넷째판 지적 가\n' in text


async def test_a_cut_with_no_valid_version_waits_and_writes_again(brief, video, tmp_path, monkeypatch):  # noqa: F811
    from datetime import UTC, datetime, timedelta

    store, clock = video
    job, provider, speech = await delivered_episode(store, tmp_path, monkeypatch, brief, clock)
    store.settings.video_shorts_enabled = True
    provider.queues['video_shorts_v1'] = [ProviderFault('invalid_output', 'issues: Field required')]
    row = await shorts_ticks(store, provider, speech, ShortsFileRenderer(), job, limit=5)
    assert row['state'] == 'writing' and [a['outcome'] for a in row['qa']['attempts']] == ['rejected'] * 5
    runner = VideoRunner(store.company, provider, speech)
    runner.shorts_renderer = ShortsFileRenderer()
    await runner.tick()
    row = ShortsStore(store.company).get(job['id'])
    # Nothing to produce: never skipped, asked again in 30 minutes (until the next episode starts).
    assert row['state'] == 'writing' and row['error'] == 'no_valid_version' and len(row['qa']['attempts']) == 5
    assert row['lease_until'] > datetime.now(UTC) + timedelta(minutes=29)
    await runner.tick()  # still waiting
    assert len(shorts_keys(provider)) == 5
    provider.queues['video_shorts_v1'] = [shorts()]
    row = await shorts_ticks(store, provider, speech, ShortsFileRenderer(), job)
    assert row['state'] == 'delivering', row['error']
    assert shorts_keys(provider) == ['1', '2', '3', '4', '5', '6'] and row['qa']['attempts'][-1]['outcome'] == 'passed'


def test_cut_pictures_follow_the_lineup_scenes(tmp_path):
    ffmpeg = ffmpeg_binary()
    settings = Settings(video_artifact_dir=tmp_path, video_ffmpeg=ffmpeg, video_asset_dir=tmp_path / 'assets')
    shelf = library(tmp_path / 'assets', ffmpeg)
    job = {'id': 'fixture', 'source': source(), 'policy': {'template': 'motion-v2'}}
    raw = episode().model_dump(mode='json')
    plan = shorts()
    pictures = cut_pictures(job, raw, plan, settings, shelf, lineup(source(), raw))
    assert pictures['issues'][0][0] == {'path': str(tmp_path / 'assets' / 'illu.png'), 'credit': '', 'photo': False}
    assert pictures['hook'] == pictures['cover'] == pictures['issues'][0][0]  # the episode thumbnail is fixture-illustration
    # Without the headline card's picture and the thumbnail, the issue shows its next cited card's (the photo).
    raw = without_pictures({**raw, 'thumbnail_image': ''}, 'head')
    pictures = cut_pictures(job, raw, plan, settings, shelf, lineup(source(), raw))
    assert pictures['issues'][0][0]['path'] == str(tmp_path / 'assets' / 'photo.png')
    assert pictures['issues'][0][0]['credit'] == '자료사진 · Fixture Author · CC BY 4.0' and pictures['hook'] == pictures['issues'][0][0]


def test_takes_open_with_the_date_and_close_with_the_outro():
    job = {'id': 'fixture', 'source': source(), 'policy': {'voice': 'v', 'speech_model': 'm'}}
    plan = shorts()
    takes = VideoRunner.shorts_takes(None, job, plan)
    texts = [request['text'] for _, request in takes]
    assert len(takes) == 2 + len(plan.issues) + 1
    assert texts[0].endswith(' 9월 22일 아침 브리핑입니다.') and texts[1] == agenda_line(1)
    assert texts[-1].startswith('정리하면, 반도체가 이끌었지만 확산은 아직입니다.') and texts[-1].endswith(OUTRO['say'])
    assert all(key.startswith(f'shorts-speech-{i}-') for i, (key, _) in enumerate(takes))


async def test_recheck_skips_versions_of_the_old_shape(brief, video, tmp_path, monkeypatch):  # noqa: F811
    store, clock = video
    job, provider, speech = await delivered_episode(store, tmp_path, monkeypatch, brief, clock)
    store.settings.video_shorts_enabled = True
    provider.queues['video_shorts_v1'] = [shorts(), shorts(), shorts()]
    checks = runner_module.shorts_violations
    monkeypatch.setattr(runner_module, 'shorts_violations', lambda plan, source, episode, issues: ['a check'])
    row = await shorts_ticks(store, provider, speech, ShortsFileRenderer(), job, limit=3)
    assert [a['outcome'] for a in row['qa']['attempts']] == ['check_failed'] * 3
    monkeypatch.setattr(runner_module, 'shorts_violations', checks)
    old = {'title': 'old', 'description': 'old', 'hook': '옛 훅', 'points': [], 'closing': 'x'}
    given_up(store, job, CHECKS - 1)
    with store.db.transaction() as conn:
        conn.execute("UPDATE video_effects SET receipt=jsonb_set(receipt,'{output}',%s::jsonb) WHERE job_id=%s AND id LIKE %s",
                     (json.dumps(old), job['id'], '%:shorts-_'))
    row = await shorts_ticks(store, provider, speech, ShortsFileRenderer(), job)
    # The versions of the old shape are passed over and the cut writes on.
    assert row['state'] == 'delivering', row['error']
    assert [a.get('recheck') for a in row['qa']['attempts']] == [{'checks': CHECKS, 'findings': ['older plan shape']}] * 3 + [None]
    assert row['qa']['attempts'][-1]['outcome'] == 'passed' and shorts_keys(provider) == ['1', '2', '3', '4']


async def test_review_concerns_are_written_into_the_next_version(brief, video, tmp_path, monkeypatch):  # noqa: F811
    from quant_company.video.contracts import VideoReview

    store, clock = video
    job, provider, speech = await delivered_episode(store, tmp_path, monkeypatch, brief, clock)
    store.settings.video_shorts_enabled = True
    concern = '시작 질문에 Shorts 안에서 답하지 않음: 결론 문장을 시작 질문에 맞추세요'
    provider.shorts_queues['review'] = [VideoReview(facts=True, numbers=True, conditions=True, coverage=False,
                                                    readability=True, concerns=[concern]), good_review()]
    provider.queues['video_shorts_v1'] = [shorts(), shorts(title='S&P 500 1.92% 상승, 반도체가 끌었다')]
    row = await shorts_ticks(store, provider, speech, ShortsFileRenderer(), job, limit=16)
    assert row['state'] == 'delivering', row['error']
    first, second = shorts_calls(provider, 'shorts')
    # The second version revises the first with the reviewer's concerns, not a new script from scratch.
    assert concern in second.prompt and 'coverage check failed' in second.prompt
    assert 'Revise the previous version below' in second.prompt and 'Revise the previous version' not in first.prompt
    assert [r['passed'] for r in row['qa']['review_rounds']] == [False, True] and row['qa']['review_findings'] == []
    assert row['plan']['title'] == 'S&P 500 1.92% 상승, 반도체가 끌었다'


async def test_concerns_left_after_two_reviews_travel_with_the_cut(brief, video, tmp_path, monkeypatch):  # noqa: F811
    from quant_company.video.contracts import VideoReview

    store, clock = video
    job, provider, speech = await delivered_episode(store, tmp_path, monkeypatch, brief, clock)
    store.settings.video_shorts_enabled = True
    left = VideoReview(facts=True, numbers=True, conditions=True, coverage=True, readability=False,
                       concerns=['용어 풀이가 없음: 할인 부담을 쉬운 말로'])
    provider.shorts_queues['review'] = [left]
    row = await shorts_ticks(store, provider, speech, ShortsFileRenderer(), job, limit=16)
    assert row['state'] == 'delivering', row['error']  # never held on its review
    assert len(shorts_calls(provider, 'review')) == 2 and len(shorts_calls(provider, 'shorts')) == 2
    assert row['qa']['review_findings'] == ['용어 풀이가 없음: 할인 부담을 쉬운 말로', 'readability check failed']


async def test_a_lost_review_turn_reviews_the_same_plan_again(brief, video, tmp_path, monkeypatch):  # noqa: F811
    store, clock = video
    job, provider, speech = await delivered_episode(store, tmp_path, monkeypatch, brief, clock)
    store.settings.video_shorts_enabled = True
    provider.shorts_queues['review'] = [ProviderFault('uncertain', 'the CLI exited'), good_review()]
    row = await shorts_ticks(store, provider, speech, ShortsFileRenderer(), job, limit=1)
    row = await shorts_ticks(store, provider, speech, ShortsFileRenderer(), job, limit=1)
    assert row['state'] == 'reviewing' and row['error'] == 'model_retry'
    with store.db.transaction() as conn:
        conn.execute('UPDATE video_shorts SET lease_until=NULL WHERE job_id=%s', (job['id'],))
    row = await shorts_ticks(store, provider, speech, ShortsFileRenderer(), job)
    assert row['state'] == 'delivering', row['error']
    assert [r.get('outcome') for r in row['qa']['review_rounds']] == ['uncertain', None]
    assert len(shorts_calls(provider, 'shorts')) == 1  # nothing was rewritten


def visual_issue(scene, kind, detail, fix):
    from quant_company.video.contracts import VisualReview

    return VisualReview(passed=False, issues=[dict(scene=scene, kind=kind, detail=detail, fix=fix)])


async def test_a_cut_is_inspected_before_it_is_delivered(brief, video, tmp_path, monkeypatch):  # noqa: F811
    store, clock = video
    job, provider, speech = await delivered_episode(store, tmp_path, monkeypatch, brief, clock)
    store.settings.video_shorts_enabled = True
    row = await shorts_ticks(store, provider, speech, ShortsFileRenderer(), job)
    assert row['state'] == 'delivering', row['error']
    [visual] = shorts_calls(provider, 'visual')
    assert visual.request_id == f"video-{job['id']}-shorts-visual-1" and visual.output_contract == 'video_visual_review_v1'
    assert visual.reasoning_effort == job['policy']['effort'] and len(visual.attachments) == 4  # one per scene
    assert '1=opener, 2=agenda, 3=semis, 4=outro' in visual.prompt.replace('image ', '')
    assert row['qa']['inspections'][0]['issues'] == [] and row['qa']['inspection_findings'] == []


async def test_a_screen_fix_never_changes_what_is_said(brief, video, tmp_path, monkeypatch):  # noqa: F811
    store, clock = video
    job, provider, speech = await delivered_episode(store, tmp_path, monkeypatch, brief, clock)
    store.settings.video_shorts_enabled = True
    provider.shorts_queues['visual'] = [visual_issue('semis', 'clipped_text', '본문이 두 줄을 넘어 잘림', '본문을 짧게'),
                                        visual_issue('semis', 'other', '문제 없음', 'none')]
    fixed = cut(issue=0, body='S&P 500이 정규장 종가 기준 1.92% 올랐습니다.',
                narration='에스앤피 500이 1.92% 올랐다는 다른 말입니다. 수익률 하락은 성장주 부담을 낮출 수 있다고 봅니다.')
    provider.queues['video_shorts_v1'] = [shorts(), ShortsPlan.model_validate(fixed)]
    renderer = ShortsFileRenderer()
    row = await shorts_ticks(store, provider, speech, renderer, job, limit=20)
    assert row['state'] == 'delivering', row['error']
    [_, fix] = shorts_calls(provider, 'shorts')
    assert fix.request_id == f"video-{job['id']}-shorts-fix-1" and '본문이 두 줄을 넘어 잘림' in fix.prompt
    assert fix.reasoning_effort == job['policy']['effort']
    # The screen changed, what is said did not: the second render reuses every paid take.
    assert [p.issues[0].body for p in renderer.plans] == [shorts().issues[0].body, 'S&P 500이 정규장 종가 기준 1.92% 올랐습니다.']
    assert renderer.plans[1].narrations() == shorts().narrations()
    with store.db.transaction() as conn:
        takes = conn.execute("SELECT count(*) AS n FROM video_effects WHERE job_id=%s AND id LIKE %s",
                             (job['id'], '%:shorts-speech-%')).fetchone()['n']
    assert takes == 4 and row['plan']['issues'][0]['body'] == 'S&P 500이 정규장 종가 기준 1.92% 올랐습니다.'
    assert row['qa']['inspection_findings'] == ['semis: 문제 없음']


async def test_a_fix_that_adds_findings_is_reverted(brief, video, tmp_path, monkeypatch):  # noqa: F811
    store, clock = video
    job, provider, speech = await delivered_episode(store, tmp_path, monkeypatch, brief, clock)
    store.settings.video_shorts_enabled = True
    provider.shorts_queues['visual'] = [visual_issue('semis', 'readability', '숫자가 작음', '숫자를 키움')]
    worse = cut(issue=0, big='7.7%')  # a number in no cited line
    provider.queues['video_shorts_v1'] = [shorts(), ShortsPlan.model_validate(worse)]
    renderer = ShortsFileRenderer()
    row = await shorts_ticks(store, provider, speech, renderer, job, limit=20)
    assert row['state'] == 'delivering', row['error']
    assert row['qa']['inspections'][0]['fix_reverted'] is True and len(renderer.calls) == 1
    assert row['plan']['issues'][0]['big'] == '1.92%' and row['qa']['inspection_findings'] == ['semis: 숫자가 작음']


async def test_a_misread_scene_is_voiced_again_in_korean_numbers(brief, video, tmp_path, monkeypatch):  # noqa: F811
    from quant_company.video.render import korean_numbers

    store, clock = video
    job, provider, speech = await delivered_episode(store, tmp_path, monkeypatch, brief, clock)
    store.settings.video_shorts_enabled = True
    provider.shorts_queues['visual'] = [visual_issue('semis', 'audio_text', '1.92를 일구이로 읽음', '숫자를 풀어 다시 녹음'),
                                        VisualReview(passed=True, issues=[])]
    renderer, before = ShortsFileRenderer(heard={'semis': 'heard 1.92 as 192'}), len(speech.calls)
    row = await shorts_ticks(store, provider, speech, renderer, job, limit=24)
    assert row['state'] == 'delivering', row['error']
    assert row['qa']['retake'] == ['semis'] and len(renderer.calls) == 2
    assert len(speech.calls) - before == 5 and speech.calls[-1]['text'] == korean_numbers(shorts().issues[0].narration)
    # The renderer aligns each take against what it says: the retaken scene in its number words.
    assert renderer.texts[-1][2] == korean_numbers(shorts().issues[0].narration) and renderer.texts[0][2] != renderer.texts[-1][2]
    assert 'heard 1.92 as 192' in shorts_calls(provider, 'visual')[0].prompt


async def test_inspection_stops_after_its_last_round(brief, video, tmp_path, monkeypatch):  # noqa: F811
    store, clock = video
    job, provider, speech = await delivered_episode(store, tmp_path, monkeypatch, brief, clock)
    store.settings.video_shorts_enabled = True
    titles = iter(['S&P 500 1.92% 상승, 반도체 주도', 'S&P 500 1.92% 상승, 반도체 견인', 'S&P 500 1.92% 상승, 반도체 앞장'])
    provider.shorts_queues['visual'] = [visual_issue('opener', 'readability', '제목이 길어 보임', '제목을 다듬기')]
    provider.queues['video_shorts_v1'] = [shorts(), *(shorts(title=t) for t in titles)]
    renderer = ShortsFileRenderer()
    row = await shorts_ticks(store, provider, speech, renderer, job, limit=30)
    assert row['state'] == 'delivering', row['error']  # never held on its inspection
    # One look, one fixed re-render, one more look (10/30 AM: three looks and two re-renders took 30 minutes).
    assert len(row['qa']['inspections']) == 2 and len(renderer.calls) == 2
    assert row['qa']['inspection_findings'] == ['opener: 제목이 길어 보임']


def test_the_delivery_text_lists_review_and_screen_findings():
    from quant_company.video.shorts_store import delivery_text

    job = {'source': {'edition_kind': 'close'}}
    artifacts = {'title': '반등 실패, 수급 부담이 막았다', 'duration': 71.6, 'findings': ['Scene semis: heard 1.92 as 192'],
                 'scenes': [{'id': 'a', 'type': 'issue'}, {'id': 'b', 'type': 'issue'}]}
    text = delivery_text(job, artifacts, ['숫자 지적'], ['용어 풀이가 없음'], ['semis: 숫자가 작음'])
    assert '길이 72초 · 이슈 2개' in text and '자동 검사 지적 4건(아래, 제작은 계속함)' in text
    assert ('• 대본: 숫자 지적\n• 검토: 용어 풀이가 없음\n• 화면: semis: 숫자가 작음\n'
            '• 화면·음성: Scene semis: heard 1.92 as 192\n') in text


def test_an_issue_may_not_cite_another_issues_lines_through_a_shared_scene():
    source = issue_body(PM_TITLES[:4])
    episode_json = issue_episode(source, FOUR)
    issues = lineup(source, episode_json)
    episode_json['scenes'][2]['claim_ids'].append(issues[1].claim_ids[1])  # issue-1's card also cites issue 2's fact
    plan = lineup_plan(source, episode_json).model_dump(mode='json')
    plan['issues'][1]['claim_ids'].append(issues[0].claim_ids[1])  # issue 2 borrows issue 1's fact through that card
    assert any("belong to neither briefing issue 2" in f
               for f in lineup_violations(ShortsPlan.model_validate(plan), source, episode_json))


def test_a_fix_trading_a_finding_for_a_new_one_is_not_taken():
    from quant_company.video.runner import fix_adds_findings

    assert fix_adds_findings(['a', 'b'], ['a', 'c']) and fix_adds_findings([], ['a'])
    assert not fix_adds_findings(['a', 'b'], ['a']) and not fix_adds_findings(['a'], ['a'])


def test_an_arrow_is_for_a_change_and_never_asked_of_a_level():
    # 10/29 close: requiring an arrow wherever the line states a direction drew ▲ beside a yield (5.044%) and an index
    # (104.2), read as rises of that size. The arrow stays optional and the writer is told it marks a change only.
    assert not any('stated by its line' in f for f in violations(cut(issue=0, dir=None)))
    prompt = shorts_prompt(body_source(), episode().model_dump(mode='json'),
                           lineup(body_source(), episode().model_dump(mode='json')))
    assert 'only when big is itself the rise or fall' in prompt and 'never beside a level' in prompt


def test_the_meaning_line_reads_like_the_body(tmp_path):
    # Preview 10/27 AM: the 그래서 line, the core issue's takeaway, was drawn smaller than the body it concludes.
    ffmpeg, settings, job = render_fixture(tmp_path)
    built = ShortsRenderer(settings, WordAligner()).build(job, shorts(), episode().model_dump(mode='json'), tmp_path / 'out',
                                                          tones(tmp_path, TAKES, ffmpeg))
    [[tag, body]] = on_page(built['page'], ["['.issue .tag', '.issue .card p'].map(s => parseFloat(getComputedStyle("
                                            "document.querySelector(s)).fontSize))"])
    assert tag >= 0.85 * body, (tag, body)


def test_a_caption_never_breaks_at_a_middle_dot(tmp_path):
    # 10/28 close: captions broke as '…엔비디아 / ·AMD…', the dot opening the second line.
    ffmpeg, settings, job = render_fixture(tmp_path)
    raw = shorts().model_dump(mode='json')
    raw['issues'][0]['narration'] = ('에스앤피 500이 정규장 종가 기준 1.92% 올랐고 엔비디아·AMD 같은 반도체가 이끌었습니다. '
                                     '수익률 하락은 부담을 낮출 수 있습니다.')
    built = ShortsRenderer(settings, WordAligner()).build(job, ShortsPlan.model_validate(raw), episode().model_dump(mode='json'),
                                                          tmp_path / 'out', tones(tmp_path, TAKES, ffmpeg))
    issue = built['scenes'][2]
    shown = []
    for t in [issue['t0'] + 0.2 + k * 0.25 for k in range(int((issue['t1'] - issue['t0']) / 0.25) - 1)]:
        [text] = on_page(built['page'], ["document.querySelector('#capbox').innerHTML"], t=t)
        if '·' in text:
            shown.append(text)
            break
    assert shown and '\u2060·\u2060' in shown[0], shown


def test_text_stays_readable_over_a_bright_picture(tmp_path):
    # 10/29: white headlines over a bright factory roof and a face were hard to read.
    ffmpeg, settings, job = render_fixture(tmp_path)  # skips without the video extra and Chromium, like the other renders
    Image = pytest.importorskip('PIL.Image')
    Image.new('RGB', (1280, 720), (255, 255, 255)).save(tmp_path / 'assets' / 'illu.png')  # the issue's own picture, white
    built = ShortsRenderer(settings, WordAligner()).build(job, shorts(), episode().model_dump(mode='json'), tmp_path / 'out',
                                                          tones(tmp_path, TAKES, ffmpeg))
    issue = built['scenes'][2]
    [box] = on_page(built['page'], ["(() => { const r = document.querySelector('.scene.issue .ih').getBoundingClientRect();"
                                    " return [r.left, r.top, r.right, r.bottom]; })()"], t=issue['t1'] - 0.3)
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        tab = browser.new_page(viewport={'width': 1080, 'height': 1920})
        tab.goto((built['page'] / 'index.html').as_uri())
        tab.evaluate('document.fonts.ready')
        tab.evaluate('pictures()')
        tab.evaluate('document.querySelectorAll(".scene .box").forEach(b => b.style.visibility = "hidden")')
        tab.evaluate(f"seek({issue['t1'] - 0.3})")
        tab.screenshot(path=str(tmp_path / 'bg.png'))
        browser.close()
    region = Image.open(tmp_path / 'bg.png').convert('L').crop(tuple(round(v) for v in box))
    pixels = list(region.getdata())
    assert sum(pixels) / len(pixels) / 255 < 0.42, sum(pixels) / len(pixels) / 255  # the ground behind the headline


async def test_a_step_clears_the_reason_of_the_last_wait(brief, video, tmp_path, monkeypatch):  # noqa: F811
    # 10/30 AM: 'model_pending' from a waited visual turn stayed on the cut through its later render.
    store, clock = video
    job, provider, speech = await delivered_episode(store, tmp_path, monkeypatch, brief, clock)
    store.settings.video_shorts_enabled = True
    provider.queues['video_shorts_v1'] = [ProviderFault('pending', 'still running', 20), shorts()]
    row = await shorts_ticks(store, provider, speech, ShortsFileRenderer(), job, limit=1)
    assert row['state'] == 'writing' and row['error'] == 'model_pending'
    with store.db.transaction() as conn:
        conn.execute('UPDATE video_shorts SET lease_until=NULL WHERE job_id=%s', (job['id'],))
    row = await shorts_ticks(store, provider, speech, ShortsFileRenderer(), job, limit=1)
    assert row['state'] == 'reviewing' and row['error'] is None


def test_the_shorts_carry_the_anything_story_brand(tmp_path):
    # Owner, 2026-11-10: the briefings go back to 뭐든story, its logo and name on screen and in the copy.
    from quant_company.video.shorts import ShortsRenderer, upload_text

    page = ShortsRenderer._page(ShortsRenderer.__new__(ShortsRenderer), tmp_path)
    html = (page / 'index.html').read_text()
    assert '<img src="logo_mark.png" alt="">뭐든story<span id="badge"></span>' in html and '오늘장' not in html
    assert (page / 'logo_mark.png').is_file() and not (page / 'brand_mark.svg').exists()
    text = upload_text(shorts(), {'source': {'day': '2026-09-22', 'edition_kind': 'am'}}, [], {})
    assert '본편: 9월 22일 아침 브리핑 · 오늘의 증시story' in text and '#Shorts #증시story #뭐든story' in text
    assert '오늘장' not in text


def test_the_shorts_upload_copy_carries_the_episodes_tags():
    # Owner, 2026-11-09: the Shorts upload copy gives the same tags as its episode's, ready to paste.
    from quant_company.video.shorts import upload_text
    from quant_company.video.upload import FIXED_TAGS

    from .test_video_motion import episode

    delivered = episode().model_dump(mode='json')
    text = upload_text(shorts(), {'source': {'day': '2026-09-22', 'edition_kind': 'am'}}, [], delivered)
    tags = list(dict.fromkeys(delivered['upload']['tags'])) + list(FIXED_TAGS)
    assert f"[태그]\n{', '.join(tags)}\n" in text  # the episode's upload.txt line (motion.py)
    assert text.index('[설명]') < text.index('[태그]') < text.index('[고정 댓글]')
    # An episode without upload copy (a facts edition) leaves the section out.
    assert '[태그]' not in upload_text(shorts(), {'source': {'day': '2026-09-22', 'edition_kind': 'am'}}, [],
                                      {k: v for k, v in delivered.items() if k != 'upload'})
