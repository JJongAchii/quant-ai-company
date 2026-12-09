"""Channel copies (owner, 2026-12-09; video/channels.py, video/copies.py): every delivered episode and Shorts is
rendered once more for 그래서, 오늘장 with only the channel's marks changed, and handed over in the same thread.

Real PostgreSQL for the flow; the model, Runway, Fargate (in-memory S3/ECS) and Slack's HTTP API are simulated.
The render and the thumbnail bar use the real template in Chromium where the test says so."""

import importlib.util
import json
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from quant_company.video import remote as remote_module
from quant_company.video.channels import CHANNELS, brand_lines
from quant_company.video.contracts import VisualReview, digest
from quant_company.video.copies import CopyStore, delivery_text, names
from quant_company.video.remote import render_task
from quant_company.video.render import checksum, run, verify_artifacts
from quant_company.video.runner import VideoRunner

from .test_briefing import brief  # noqa: F401
from .test_video import video  # noqa: F401
from .test_video_delivery import FakeSlack, send
from .test_video_motion import (
    BrandRenderer,
    InspectedRenderer,
    WordAligner,
    episode,
    ffmpeg_binary,
    library,
    produce_inspected,
    source,
)
from .test_video_remote import FakeECS, FakeS3, TaskShortsRenderer, remote_settings
from .test_video_shorts import ShortsFileRenderer, ShortsProvider, shorts, shorts_ticks

GREETING = '안녕하세요, 그래서, 오늘장입니다.'


def chromium():
    if not importlib.util.find_spec('playwright') or not importlib.util.find_spec('PIL'):
        pytest.skip('Install optional video dependencies and Chromium')


def test_the_other_channel_keeps_its_november_marks_and_the_main_channel_keeps_its_own():
    from quant_company.video.motion import BRAND, CHANNEL

    other = brand_lines('sotodaysmarket')
    assert other['sting']['say'] == other['sting']['show'] == GREETING
    assert other['sting']['data'] == {'title': '그래서, 오늘장', 'series': ''}  # the name is the series
    # The closing names no channel: one recording serves both.
    assert other['endcard']['say'] == BRAND['endcard']['say'] and other['endcard']['data'] == {'title': '그래서, 오늘장'}
    assert BRAND['sting']['say'] == '안녕하세요, 뭐든 스토리입니다.' and BRAND['sting']['data']['series'] == '오늘의 증시story'
    assert CHANNEL == {'name': '뭐든story', 'logo': 'logo_mark.png'}
    design = Path(__file__).parents[1] / 'src' / 'quant_company' / 'video' / 'design'
    assert (design / CHANNELS['sotodaysmarket']['logo']).read_text().startswith('<svg')


def test_copy_files_carry_the_channel_name_before_their_suffix():
    job = {'source': {'day': '2026-12-09', 'edition_kind': 'close'}}
    assert [n for _, n, _ in names(job, 'episode', 'sotodaysmarket')] == [
        '마감브리핑_20261209_그래서오늘장.mp4', '마감브리핑_20261209_그래서오늘장_썸네일.png',
        '마감브리핑_20261209_그래서오늘장.srt', '마감브리핑_20261209_그래서오늘장_업로드문안.txt']
    assert [n for _, n, _ in names(job, 'shorts', 'sotodaysmarket')] == [
        '마감브리핑_20261209_그래서오늘장_쇼츠.mp4', '마감브리핑_20261209_그래서오늘장_쇼츠.srt',
        '마감브리핑_20261209_그래서오늘장_쇼츠_업로드문안.txt']
    assert names(job, 'episode', 'sotodaysmarket')[0][2] == '그래서, 오늘장 영상'


def test_a_copy_renders_the_channels_name_greeting_and_upload_copy(tmp_path):
    from quant_company.config import Settings
    from quant_company.video.motion import MotionRenderer

    chromium()
    ffmpeg = ffmpeg_binary()
    settings = Settings(video_artifact_dir=tmp_path, video_ffmpeg=ffmpeg, video_ffprobe='', video_asset_dir=tmp_path / 'assets',
                        video_render_workers=2)
    library(tmp_path / 'assets', ffmpeg)
    plan = episode()
    paths, brand = [], {}
    for i in range(len(plan.scenes)):
        paths.append(tmp_path / f'a{i}.wav')
        run([ffmpeg, '-y', '-v', 'error', '-f', 'lavfi', '-i', f'sine=frequency={330 + i * 60}:sample_rate=48000:duration=3',
             str(paths[-1])])
    for name, seconds in (('sting', 2.4), ('endcard', 4.6)):
        brand[name] = tmp_path / f'{name}.wav'
        run([ffmpeg, '-y', '-v', 'error', '-f', 'lavfi', '-i', f'sine=frequency=520:sample_rate=48000:duration={seconds}',
             str(brand[name])])
    job = {'id': 'fixture', 'source': source(), 'policy': {'template': 'motion-v2'}, 'channel': 'sotodaysmarket'}
    manifest = MotionRenderer(settings, WordAligner()).render(job, plan, tmp_path / 'out', paths, brand=brand)
    srt = (tmp_path / 'out' / 'subtitles.srt').read_text()
    assert srt.split('\n')[2] == GREETING and '뭐든' not in srt
    assert manifest['title'].endswith(' | 9월 22일 아침 · 그래서, 오늘장')
    assert manifest['tags'][-2:] == ['그래서 오늘장', '그래서오늘장'] and '뭐든story' not in manifest['tags']
    upload = (tmp_path / 'out' / 'upload.txt').read_text()
    assert '#그래서오늘장 #오늘장 #반도체' in upload and '그래서, 오늘장에서 그 앞뒤 이야기를 함께 짚어봅니다.' in upload
    assert '▶ 그래서, 오늘장 모아보기\nhttps://www.youtube.com/playlist?list=PLAMiTJ2pkjHY' in upload
    assert '그래서, 오늘장 · 매 거래일 아침과 장 마감 뒤에 만나요.' in upload
    assert '#뭐든story' not in upload and '증시story' not in upload and '세상의 뭐든' not in upload
    assert 'PLbCkACCer37U' not in upload
    assert not any(f.startswith('Upload copy') for f in manifest['findings'])
    # The opening and closing are checked on screen like every card, with the channel's own mark.
    assert not [f for f in manifest['findings'] if 'brand' in f], manifest['findings']
    verify_artifacts(manifest, tmp_path)


def test_the_screen_shows_the_channels_name_and_its_logo(tmp_path):
    chromium()
    import shutil
    from importlib.resources import files

    from playwright.sync_api import sync_playwright

    from quant_company.video.motion import CHROMIUM_ARGS

    page = tmp_path / 'page'
    shutil.copytree(files('quant_company.video').joinpath('design'), page)
    lines = brand_lines('sotodaysmarket')
    rows = [{'id': f'brand-{n}', 'chapter': '', 'type': n, 'narration': lines[n]['show'], 'brand': True,
             'data': dict(lines[n]['data']), 't0': i * 6.0, 't1': i * 6.0 + 6} for i, n in enumerate(('sting', 'endcard'))]
    ep = {'date_label': '12.09 수', 'asof': '', 'sample_mark': '', 'brand_name': '그래서, 오늘장', 'logo': 'brand_mark.svg',
          'brand_label': '아침 시장 브리핑', 'chapter_names': ['오프닝'],
          'ticker': {'label': '종가', 'items': [{'name': '금', 'value': '4,113.5', 'change': '1.0%', 'dir': 'up'}]},
          'scenes': rows, 'total': 12.0, 'changes': [], 'captions': []}
    (page / 'episode.js').write_text('window.EP=' + json.dumps(ep, ensure_ascii=False) + ';')
    with sync_playwright() as pw:
        browser = pw.chromium.launch(args=CHROMIUM_ARGS)
        tab = browser.new_page(viewport={'width': 1920, 'height': 1080})
        tab.goto((page / 'index.html').as_uri())
        tab.evaluate('document.fonts.ready')
        seen = []
        for row in rows:
            tab.evaluate(f"seek({row['t1'] - 0.6})")
            seen.append(tab.evaluate("""(() => ({brand: document.querySelector('#brand').textContent,
                logo: document.querySelector('#logo').naturalWidth,
                marks: [...document.querySelectorAll('.sting img, .endcard .mark img')].filter(i => i.getBoundingClientRect().width > 0)
                  .map(i => i.naturalWidth),
                name: (document.querySelector('.sting .name, .endcard .mark') || {}).textContent}))()"""))
        browser.close()
    sting, endcard = seen
    assert sting['brand'] == '그래서, 오늘장' and sting['logo'] > 0 and sting['marks'] and all(sting['marks'])
    assert sting['name'].strip() == '그래서, 오늘장' and endcard['name'].strip() == '그래서, 오늘장' and all(endcard['marks'])


def test_the_thumbnail_gets_the_channels_bar_over_the_delivered_picture(tmp_path):
    chromium()
    from PIL import Image

    from quant_company.video import thumbnail as thumbs

    source_png, out = tmp_path / 'delivered.png', tmp_path / 'copy'
    out.mkdir()
    Image.new('RGB', (1280, 720), (40, 160, 90)).save(source_png)
    (out / 'thumbnail.png').write_bytes(b'template thumbnail of the copy render')
    manifest = {'directory': str(out), 'qa_passed': True, 'files': {'thumbnail.png': checksum(out / 'thumbnail.png')},
                'findings': [thumbs.TEMPLATE_FINDING, 'other']}
    manifest['digest'] = digest(manifest)
    result = thumbs.rebrand(manifest, source_png, '마감 브리핑', 'sotodaysmarket')
    with Image.open(out / 'thumbnail.png') as image:
        assert image.size == (1280, 720)
        assert image.getpixel((640, 300)) == (40, 160, 90)  # the picture is the delivered one
        assert image.getpixel((640, 625)) != (40, 160, 90)  # the bar is painted over its bottom 100 px
        red = image.getpixel((20, 716))
        assert red[0] > 200 and red[1] < 60  # the watched-progress strip on top again
    assert result['files']['thumbnail.png'] == checksum(out / 'thumbnail.png') and result['findings'] == ['other']
    assert json.loads((out / 'manifest.json').read_text()) == result
    verify_artifacts(result, tmp_path)
    html = thumbs.bar_page('마감 브리핑', '그래서, 오늘장', 'brand_mark.svg')
    assert '<img src="brand_mark.svg">그래서, 오늘장<span>마감 브리핑</span>' in html


def test_a_shorts_copy_names_its_channel_on_screen_and_in_its_upload_copy(tmp_path):
    from quant_company.config import Settings
    from quant_company.video.shorts import ShortsRenderer, upload_text

    renderer = ShortsRenderer(Settings(_env_file=None, video_artifact_dir=tmp_path))
    page = renderer._page(tmp_path / 'copy', {'channel': 'sotodaysmarket'})
    html = (page / 'index.html').read_text()
    assert '<img class="own" src="brand_mark.svg" alt="">그래서, 오늘장<span id="badge">' in html
    assert 'body.yellow #top img.own{filter:none}' in html and (page / 'brand_mark.svg').is_file()
    main = (renderer._page(tmp_path / 'main', {}) / 'index.html').read_text()
    assert '<img src="logo_mark.png" alt="">뭐든story<span id="badge">' in main and '오늘장' not in main
    plan, ep = shorts(), episode().model_dump(mode='json')
    job = {'source': {'day': '2026-12-09', 'edition_kind': 'am'}, 'channel': 'sotodaysmarket'}
    text = upload_text(plan, job, [], ep)
    assert '본편: 12월 9일 아침 브리핑 · 그래서, 오늘장' in text and '#Shorts #그래서오늘장 #오늘장' in text
    assert text.split('[태그]\n', 1)[1].split('\n', 1)[0].endswith('그래서 오늘장, 그래서오늘장') and 'story' not in text
    assert '본편: 12월 9일 아침 브리핑 · 오늘의 증시story' in upload_text(plan, {**job, 'channel': None}, [], ep)


class TaskRenderer(InspectedRenderer):
    """The episode renderer inside the Fargate task, with every file the owner receives."""

    def __init__(self):
        super().__init__()
        self.seen = {}

    def render(self, job, plan, directory, paths, texts=None, brand=None):
        self.seen.update(job=job, brand={n: p.read_bytes() for n, p in (brand or {}).items()})
        manifest = {k: v for k, v in super().render(job, plan, directory, paths, texts, brand).items() if k != 'digest'}
        (directory / 'subtitles.srt').write_text(f'1\n00:00:00,000 --> 00:00:02,000\n{GREETING}\n')
        (directory / 'upload.txt').write_text('[제목]\n반도체가 이끌었다 | 9월 22일 아침 · 그래서, 오늘장\n')
        manifest['files'] = {**manifest['files'], **{n: checksum(directory / n) for n in ('subtitles.srt', 'upload.txt')}}
        manifest.update(title='반도체가 이끌었다 | 9월 22일 아침 · 그래서, 오늘장', duration=272.0)
        manifest['digest'] = digest(manifest)
        return manifest


async def delivered_with_shorts(store, clock, tmp_path, monkeypatch, brief):  # noqa: F811
    """An episode made with its opening and closing, delivered, and its Shorts delivered after it (both local)."""
    store.settings.video_upload_enabled = store.settings.video_publish_enabled = False
    # Every recorded line is usable speech of a second and a half (the fixed lines are measured before they are kept).
    monkeypatch.setattr('quant_company.video.runner.probe', lambda path, settings: {'format': {'duration': '1.5'}})
    provider = ShortsProvider(visual=[VisualReview(passed=True, issues=[])])
    provider.queues['video_shorts_v1'] = [shorts()]
    job, speech = await produce_inspected(store, tmp_path, monkeypatch, provider, BrandRenderer(), brief,
                                          audio=lambda url, path: path.write_bytes(url.encode()))
    assert job['state'] == 'delivering' and job['artifacts']['brand'] == ['endcard', 'sting'], job['error']
    with store.db.transaction() as conn:
        conn.execute("UPDATE video_jobs SET state='delivered' WHERE id=%s", (job['id'],))
    clock['at'] = datetime(2026, 9, 22, 12, 0, tzinfo=ZoneInfo('Asia/Seoul'))
    store.settings.video_shorts_enabled = True
    cut = await shorts_ticks(store, provider, speech, ShortsFileRenderer(), job)
    assert cut['state'] == 'delivering', cut['error']
    with store.db.transaction() as conn:
        conn.execute("UPDATE video_shorts SET state='delivered' WHERE job_id=%s", (job['id'],))
    return job, provider, speech


async def copy_ticks(store, provider, speech, s3, ecs, settings, stop, limit=40):
    """Worker ticks, with each Fargate task the worker launched run in place and stopped cleanly."""
    done, seen = set(), {}
    for _ in range(limit):
        await VideoRunner(store.company, provider, speech).tick()
        with store.db.transaction() as conn:
            conn.execute('UPDATE video_copies SET lease_until=NULL')
        for request in ecs.runs:
            token = request['clientToken']
            if token in done:
                continue
            done.add(token)
            uri = request['overrides']['containerOverrides'][0]['command'][-1]
            prefix = uri.split('render-bucket/', 1)[1]
            kind = 'shorts' if ('render-bucket', prefix + '/in/shorts.json') in s3.objects else 'episode'
            seen[kind] = TaskShortsRenderer() if kind == 'shorts' else TaskRenderer()
            render_task(settings, uri, s3=s3, renderer=seen[kind])
            ecs.finish(ecs.tokens[token])
        with store.db.transaction() as conn:
            rows = conn.execute('SELECT * FROM video_copies ORDER BY kind').fetchall()
        if stop(rows):
            return rows, seen
    return rows, seen


async def test_a_delivered_episode_and_shorts_are_copied_for_the_other_channel(brief, video, tmp_path, monkeypatch):  # noqa: F811
    store, clock = video
    job, provider, speech = await delivered_with_shorts(store, clock, tmp_path, monkeypatch, brief)
    settings = remote_settings(store, tmp_path)
    s3, ecs = FakeS3(), FakeECS()
    monkeypatch.setattr(remote_module, 'boto3_clients', lambda s: (s3, ecs))
    painted = []

    def rebrand(artifacts, picture, label, channel):
        painted.append((Path(picture), label, channel))
        return artifacts

    monkeypatch.setattr('quant_company.video.thumbnail.rebrand', rebrand)
    assert (await VideoRunner(store.company, provider, speech).tick())['state'] == 'idle'  # off unless a channel is set
    settings.video_copy_channel = 'sotodaysmarket'
    recorded = len(speech.calls)
    rows, seen = await copy_ticks(store, provider, speech, s3, ecs, settings,
                                  lambda rows: len(rows) == 2 and all(r['state'] != 'rendering' for r in rows))
    copy, cut = rows
    assert (copy['kind'], copy['state'], cut['kind'], cut['state']) == ('episode', 'delivering', 'shorts', 'delivering'), \
        [r['error'] for r in rows]
    # Only the channel's greeting was voiced, once; the closing line and every take are the delivered ones.
    assert [c['text'] for c in speech.calls[recorded:]] == [GREETING]
    assert copy['qa']['brand_new'] == ['sting'] and sorted(copy['qa']['brand']) == ['endcard', 'sting']
    assert seen['episode'].seen['job']['channel'] == 'sotodaysmarket' == seen['shorts'].seen['job']['channel']
    assert sorted(seen['episode'].seen['brand']) == ['endcard', 'sting']
    delivered = store.get(job['id'])
    assert seen['episode'].seen['brand']['endcard'] == (
        Path(store.settings.video_artifact_dir) / 'brand' / delivered['qa']['brand']['endcard']).read_bytes()
    assert painted == [(Path(delivered['artifacts']['directory']) / 'thumbnail.png', '아침 시장 브리핑', 'sotodaysmarket')]
    # The 뭐든story files are untouched.
    assert delivered['state'] == 'delivered' and delivered['artifacts'] == store.get(job['id'])['artifacts']
    with store.db.transaction() as conn:
        assert conn.execute('SELECT state FROM video_shorts WHERE job_id=%s', (job['id'],)).fetchone()['state'] == 'delivered'
        texts = {r['id']: r['text'] for r in conn.execute(
            "SELECT id,text FROM messages WHERE kind='video_copy' ORDER BY created_at").fetchall()}
    assert texts[copy['delivery_message_id']].startswith('그래서, 오늘장용 영상 준비 완료 · 아침 브리핑\n')
    assert '뭐든story 영상과 같은 대본·음성, 채널 표시만 바꿈 · 자동 검사 통과' in texts[copy['delivery_message_id']]
    assert '그래서, 오늘장 시작 인사 음성을 이번에 처음 만들었습니다' in texts[copy['delivery_message_id']]
    assert texts[cut['delivery_message_id']].startswith('그래서, 오늘장용 쇼츠 준비 완료 · 아침 브리핑\n')
    assert "'관련 동영상'을 그래서, 오늘장에 올린 오늘 본편으로" in texts[cut['delivery_message_id']]
    # In the thread, with the channel's tag in every file name.
    with store.db.transaction() as conn:
        conn.execute("UPDATE outbox SET status='delivered',sent_ts='100.000' WHERE status='pending' AND id<>ALL(%s)",
                     ([copy['delivery_message_id'], cut['delivery_message_id']],))
    uploaded = {}
    for _ in range(2):
        slack = FakeSlack()
        assert await send(store, slack)
        assert slack.completed['thread_ts'] == '100.000' and '그래서, 오늘장용' in slack.completed['initial_comment']
        # Ready files wait for the owner's upload: the owner is tagged (2026-10-19 tag rule).
        assert slack.completed['initial_comment'].startswith('<@UHUMAN>\n그래서, 오늘장용')
        heading = slack.completed['initial_comment'].split('\n')[1].split(' 준비 완료')[0]
        uploaded[heading] = [f['name'] for f in slack.uploaded.values()]
    assert uploaded == {
        '그래서, 오늘장용 영상': ['아침브리핑_20260922_그래서오늘장.mp4', '아침브리핑_20260922_그래서오늘장_썸네일.png',
                           '아침브리핑_20260922_그래서오늘장.srt', '아침브리핑_20260922_그래서오늘장_업로드문안.txt'],
        '그래서, 오늘장용 쇼츠': ['아침브리핑_20260922_그래서오늘장_쇼츠.mp4', '아침브리핑_20260922_그래서오늘장_쇼츠.srt',
                           '아침브리핑_20260922_그래서오늘장_쇼츠_업로드문안.txt']}
    assert [CopyStore(store.company).get(r['id'])['state'] for r in rows] == ['delivered', 'delivered']
    # Made once: a later tick starts nothing again.
    runs = len(ecs.runs)
    await VideoRunner(store.company, provider, speech).tick()
    assert len(ecs.runs) == runs and len(speech.calls) == recorded + 1


async def test_a_copy_that_cannot_render_is_given_up_without_touching_the_episode(brief, video, tmp_path, monkeypatch):  # noqa: F811
    store, clock = video
    job, provider, speech = await delivered_with_shorts(store, clock, tmp_path, monkeypatch, brief)
    settings = remote_settings(store, tmp_path)
    settings.video_render_attempts = 1
    settings.video_copy_channel = 'sotodaysmarket'
    s3, ecs = FakeS3(), FakeECS()
    monkeypatch.setattr(remote_module, 'boto3_clients', lambda s: (s3, ecs))
    for _ in range(30):
        await VideoRunner(store.company, provider, speech).tick()
        with store.db.transaction() as conn:
            conn.execute('UPDATE video_copies SET lease_until=NULL')
        for arn, state in list(ecs.states.items()):
            if state['lastStatus'] == 'PENDING':
                ecs.finish(arn, code=1, reason='Essential container exited')
        with store.db.transaction() as conn:
            rows = conn.execute('SELECT * FROM video_copies ORDER BY kind').fetchall()
        if len(rows) == 2 and all(r['state'] == 'skipped' for r in rows):
            break
    assert [(r['kind'], r['state']) for r in rows] == [('episode', 'skipped'), ('shorts', 'skipped')]
    # A render on the worker would hold the next episode: never tried.
    assert all(r['error'].startswith('copy_failed:ValueError') for r in rows)
    with store.db.transaction() as conn:
        notes = [r['text'] for r in conn.execute("SELECT text FROM messages WHERE kind='video_status' AND text LIKE '%%오늘장%%'")]
    assert sorted(notes) == ['그래서, 오늘장용 쇼츠를 만들지 못했습니다(ValueError). 뭐든story 쇼츠는 영향이 없습니다.',
                             '그래서, 오늘장용 영상을 만들지 못했습니다(ValueError). 뭐든story 영상은 영향이 없습니다.']
    assert store.get(job['id'])['state'] == 'delivered'


def test_the_delivery_text_says_what_is_left_and_what_to_do():
    job = {'source': {'edition_kind': 'close'}}
    row = {'channel': 'sotodaysmarket', 'kind': 'episode',
           'qa': {'render_findings': ['Render image code 000 differs'], 'brand_skipped': 'ReadTimeout: x'}}
    text = delivery_text(job, row, {'title': 'T | 12월 9일 마감 · 그래서, 오늘장', 'duration': 301, 'findings': ['photo: overlap'],
                                    'generated_images': ['gen-1']})
    assert text.startswith('그래서, 오늘장용 영상 준비 완료 · 마감 브리핑\nT | 12월 9일 마감 · 그래서, 오늘장\n길이 5분 01초')
    assert '자동 검사 지적 2건' in text and '• 렌더: Render image code 000 differs' in text and '• 화면·음성: photo: overlap' in text
    assert '시작·마무리 장면 없이 만들었습니다(ReadTimeout: x)' in text and "'변경되었거나 합성된 콘텐츠'" in text
    assert text.endswith('그래서, 오늘장 채널에 직접 업로드해 주세요.')
