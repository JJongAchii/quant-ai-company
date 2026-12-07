"""Card-and-motion renderer (docs/DAILY_BRIEF_DESIGN_SPEC.md).

The fixed template in ./design draws every frame from an EpisodePlan via a deterministic seek(t); frames are
captured at 30 fps and encoded with the real narration. Layout, caption and audio checks gate the output."""

import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
from concurrent.futures import ProcessPoolExecutor
from datetime import date, datetime
from difflib import SequenceMatcher
from html import escape
from importlib.resources import files
from pathlib import Path
from zoneinfo import ZoneInfo

from .body import references as body_references
from .contracts import digest
from .illustrations import GENERATED, library_entries
from .render import (
    Aligner,
    RenderInProgress,
    checksum,
    mix_music,
    music_track,
    probe,
    quality_probe,
    run,
    spoken,
)
from .upload import SIGNUP_COMMENT, SIGNUP_LEAD
from .upload import compose as compose_upload

KST = ZoneInfo('Asia/Seoul')

FPS = 30
# Extra Chromium flags: the Fargate render image sets --disable-dev-shm-usage (its /dev/shm cannot be resized).
CHROMIUM_ARGS = os.environ.get('VIDEO_CHROMIUM_ARGS', '').split()
LEAD, TAIL = 0.5, 0.8
MIN_SCENE = {'map': 11.0, 'flow': 5.5, 'cold_open': 6.0, 'summary3': 6.0, 'counter': 6.0, 'signals': 5.0}
CHAPTER_TITLES = {'': '오프닝', '요약': '오늘 꼭 알아야 할 세 가지', '시장': '시장 한눈에', '핵심 이슈': '핵심 이슈',
                  '함께 볼 이슈': '함께 볼 이슈', '일정': '일정과 확인할 신호'}
WEEKDAYS = '월화수목금토일'
# The channel's name and mark in the fixed top bar, the opening and the closing. From 2026-11-04 the briefings had
# their own channel, '그래서, 오늘장'; the owner brought them back to 뭐든story on 2026-11-10, with its logo.
CHANNEL = {'name': '뭐든story', 'logo': 'logo_mark.png'}
# Caption box height above which a cue took three lines: two 40px lines at line-height 1.35, plus slack.
CAPTION_TWO_LINES = 2 * 40 * 1.35 + 20
# Edition label in the fixed top bar (spec §14): the source edition decides it, never the model.
EDITIONS = {'am': '아침 시장 브리핑', 'close': '마감 브리핑'}

# The template draws ▲/▼ from a direction field in front of these values (and after image labels). A sign the script
# also wrote is dropped so the screen shows exactly one arrow (2026-10-12 morning: "▲ ▲0.59%" on 18 values).
ARROWED = {'cold_open': ('stats', 'value', 'big_dir'), 'market_board': ('tiles', 'change', 'dir'),
           'headline': ('stats', 'change', 'dir'), 'compare': ('tiles', 'value', 'dir'), 'counter': ('blocks', 'value', 'dir'),
           'photo': ('rows', 'big', 'dir'), 'statement': ('facts', 'value', 'dir')}
SIGNS = {'up': '▲', 'dn': '▼'}
LEAD_SIGN, TRAIL_SIGN = re.compile(r'^\s*([▲▼])\s*'), re.compile(r'\s*([▲▼])\s*$')

# The channel's fixed opening and closing (owner, 2026-10-19): the same line, voice and picture in every episode. They
# are not part of the written plan; the renderer adds them around it. 'say' is what the speech model reads ('story' in
# Korean letters, so it is not read as English), 'show' is the caption. Back on 뭐든story (owner, 2026-11-10), the
# opening is its greeting again, with the series under the name.
BRAND = {'sting': {'say': '안녕하세요, 뭐든 스토리입니다.', 'show': '안녕하세요, 뭐든story입니다.', 'lead': 0.25, 'tail': 0.45,
                   'min': 2.0, 'data': {'title': CHANNEL['name'], 'series': '오늘의 증시story'}},
         'endcard': {'say': '오늘 영상이 도움이 되셨다면 구독과 좋아요, 알림 설정 부탁드려요.',
                     'show': '오늘 영상이 도움이 되셨다면 구독과 좋아요, 알림 설정 부탁드려요.', 'lead': 0.3, 'tail': 1.0,
                     'min': 4.5, 'data': {'title': CHANNEL['name']}}}


def renderer_digest(root):
    """SHA-256 over the code that turns a plan into frames: motion.py and every design file, by relative path."""
    root = Path(root)
    code = hashlib.sha256()
    for path in sorted([root / 'motion.py', *(p for p in (root / 'design').rglob('*') if p.is_file())]):
        code.update(str(path.relative_to(root)).encode() + b'\0' + path.read_bytes())
    return code.hexdigest()


# Render directories are named with it and every remote render reports it: the Fargate render image must be built from
# the worker's code (2026-10-13: the image was a day older than the worker and nothing said so).
RENDERER_DIGEST = renderer_digest(Path(__file__).parent)

def chapter_names(scenes):
    """Navigation pills for the chapters this episode has; an unused chapter would stay dark the whole video
    (2026-10-13 PM: '시장' without a market scene)."""
    used = {scene['chapter'] for scene in scenes}
    return [c for c in CHAPTER_TITLES if c and c in used]


# Ticker prices in one format: '29만3500원' beside '1,393,000' read as two kinds of number (11/04 PM, 11/05 PM).
MAN = re.compile(r'(\d+)만(\d{1,4})?(원?)')
PLAIN = re.compile(r'(\d{4,})(\.\d+)?(원|달러|엔|위안|유로|포인트)?')


def ticker_number(value):
    """'29만3500원' -> '293,500원', '4113.5' -> '4,113.5'; any other value is kept as written."""
    man = MAN.fullmatch(value.replace(',', ''))
    if man:
        return f"{int(man[1]) * 10000 + int(man[2] or 0):,}{man[3]}"
    plain = PLAIN.fullmatch(value)
    return f"{int(plain[1]):,}{plain[2] or ''}{plain[3] or ''}" if plain else value


# The Commons author field ends with its links' words: 'mattbuck (category)' (11/06 AM).
LINK_WORDS = re.compile(r'\s*\((?:category|talk|contribs|talk\s*[|·]\s*contribs|page does not exist)\)', re.I)


def credit_author(name):
    return LINK_WORDS.sub('', name or '').strip()


def single_arrows(kind, data, ticker=None):
    """Strips script-written signs where the template adds one; returns where a written sign contradicted the direction
    field (a finding: the screen follows the direction field)."""
    conflicts = []

    def bare(text, direction, where, pattern=LEAD_SIGN):
        found = pattern.search(text) if isinstance(text, str) and direction in SIGNS else None
        if not found:
            return text
        if found.group(1) != SIGNS[direction]:
            conflicts.append(where)
        return text[:found.start()] + text[found.end():]

    if kind in ARROWED:
        key, field, direction = ARROWED[kind]
        for item in data.get(key) or []:
            if isinstance(item, dict) and field in item:
                item[field] = bare(item[field], item.get(direction), f'{kind} {item.get(field)}')
    if kind == 'summary3':
        for card in data.get('cards') or []:
            for stat in (card.get('stats') or []) if isinstance(card, dict) else []:
                if isinstance(stat, list) and len(stat) > 2:
                    stat[1] = bare(stat[1], stat[2], f'summary3 {stat[1]}')
    if kind == 'flow':
        for node in data.get('nodes') or []:
            for row in (node.get('rows') or []) if isinstance(node, dict) else []:
                if isinstance(row, list) and len(row) > 2:
                    row[1] = bare(row[1], row[2], f'flow {row[1]}')
    for holder in (data, data.get('image') if isinstance(data.get('image'), dict) else {}):
        for label in holder.get('labels') or []:
            if isinstance(label, dict) and 'text' in label:
                label['text'] = bare(label['text'], label.get('dir'), f"label {label['text']}", TRAIL_SIGN)
    for item in (ticker or {}).get('items') or []:
        item['change'] = bare(item.get('change'), item.get('dir'), f"ticker {item.get('name')}")
    return conflicts


QA_JS = r"""() => {
 const out=[]; const scn=[...document.querySelectorAll('.scene')].find(s=>s.style.display==='block');
 if(!scn) return [['no-scene','']];
 const stage=(scn.classList.contains('full')?document.body:document.querySelector('#stage')).getBoundingClientRect();
 const walker=document.createTreeWalker(scn,NodeFilter.SHOW_TEXT); const boxes=[]; let n;
 while((n=walker.nextNode())){ if(!n.textContent.trim()) continue; const e=n.parentElement; const rg=document.createRange(); rg.selectNodeContents(n);
  const r=rg.getBoundingClientRect(); let o=1,q=e; while(q&&q!==scn){o*=+getComputedStyle(q).opacity; q=q.parentElement;}
  if(r.width>0&&r.height>0&&o>0.5) boxes.push({e,r,t:n.textContent.trim().slice(0,30)}); }
 for(const c of scn.querySelectorAll('.paper,.glass,.panel')){const r=c.getBoundingClientRect(); const inner=boxes.filter(b=>c.contains(b.e));
  if(inner.length && r.height>300){const bottom=Math.max(...inner.map(b=>b.r.bottom)); if((r.bottom-bottom)/r.height>0.25 && !c.querySelector('img,svg[viewBox]')) out.push(['empty-bottom',c.textContent.trim().slice(0,30)]);}
  if(c.scrollHeight>c.clientHeight+2 && !c.classList.contains('imgbox') && ![...c.querySelectorAll('svg[viewBox]')].some(s=>!s.closest('.ico'))) out.push(['card-overflow',c.textContent.trim().slice(0,30)]);}
 for(const b of boxes) if(b.r.right>stage.right+1||b.r.bottom>stage.bottom+1||b.r.left<stage.left-1) out.push(['outside-stage',b.t]);
 const t=boxes.filter(b=>!b.e.closest('svg')||b.e.tagName==='text');
 for(let i=0;i<t.length;i++)for(let j=i+1;j<t.length;j++){const a=t[i],b=t[j]; if(a.e===b.e) continue;
  const ix=Math.min(a.r.right,b.r.right)-Math.max(a.r.left,b.r.left), iy=Math.min(a.r.bottom,b.r.bottom)-Math.max(a.r.top,b.r.top);
  if(ix>3&&iy>3) out.push(['overlap',a.t,b.t]);}
 return out;}"""


def day_of(value):
    return date.fromisoformat(value[:10]) if isinstance(value, str) else value


def cutoff_of(value):
    from zoneinfo import ZoneInfo

    moment = datetime.fromisoformat(value) if isinstance(value, str) else value
    return moment.astimezone(ZoneInfo('Asia/Seoul')) if moment.tzinfo else moment


def norm(text):
    return re.sub(r'[^가-힣a-z0-9]', '', spoken(text).lower())


def word_times(script, words, end):
    """Map real ASR word timestamps back onto the approved script words (captions show the script, not ASR)."""
    tchars, ttimes = [], []
    for w in words:
        n = norm(w['word'])
        for k, ch in enumerate(n):
            tchars.append(ch)
            ttimes.append(w['start'] + (w['end'] - w['start']) * k / max(1, len(n)))
    tokens = script.split()
    schars, owner = [], []
    for wi, w in enumerate(tokens):
        for ch in norm(w):
            schars.append(ch)
            owner.append(wi)
    times = [None] * len(schars)
    for a, b, size in SequenceMatcher(None, schars, tchars, autojunk=False).get_matching_blocks():
        for k in range(size):
            times[a + k] = ttimes[b + k]
    known = [(i, t) for i, t in enumerate(times) if t is not None]
    for i in range(len(times)):
        if times[i] is None:
            prev = max((k for k in known if k[0] < i), default=(0, 0.0), key=lambda k: k[0])
            nxt = min((k for k in known if k[0] > i), default=(len(times), end), key=lambda k: k[0])
            times[i] = prev[1] + (nxt[1] - prev[1]) * (i - prev[0]) / max(1, nxt[0] - prev[0])
    result = []
    for wi, w in enumerate(tokens):
        idx = [i for i, o in enumerate(owner) if o == wi]
        result.append((w, times[idx[0]] if idx else (result[-1][1] if result else 0.0)))
    return result


def captions(words, offset, scene_end):
    """Sentence-first cues of at most two lines; a short sentence tail is never left on its own."""
    cues, cur = [], []
    for i, (w, _t) in enumerate(words):
        cur.append(words[i])
        text = ' '.join(x for x, _ in cur)
        nxt = words[i + 1][1] if i + 1 < len(words) else None
        rest = []
        for x, _ in words[i + 1:]:
            rest.append(x)
            if x.endswith(('.', '?')):
                break
        tail = len(' '.join(rest))
        if (nxt is None or w.endswith(('.', '?')) or (len(text) >= 30 and w.endswith(',') and tail >= 12)
                or (len(text) >= 44 and tail >= 12)):
            stop = nxt - 0.05 if nxt is not None else words[-1][1] + 1.2
            cues.append([round(offset + cur[0][1], 2), round(min(offset + stop, scene_end - 0.15), 2), text])
            cur = []
    for a, b in zip(cues, cues[1:], strict=False):
        a[1] = min(a[1], b[0] - 0.02)
    for c in cues:
        c[2] = re.sub(r'(?<![0-9A-Za-z가-힣&])(\d[\d,.]*(?:%|bp|조원|억원|억달러|달러|포인트|개월|편)?)(?![0-9A-Za-z])',
                      lambda m: '<em>' + escape(m.group(1)) + '</em>', escape(c[2]).replace('&amp;', '&'))
    return cues


# Long scenes are split so 16 vCPU stay busy and an interruption loses at most ten seconds of one scene.
SEGMENT_FRAMES = 300


def segment_done(directory, name, start, end, page_digest):
    record, video = directory / f'seg-{name}.json', directory / f'seg-{name}.mp4'
    try:
        done = json.loads(record.read_text())
    except (OSError, ValueError):
        return False
    return (done.get('start'), done.get('end'), done.get('page')) == (start, end, page_digest) and video.is_file() \
        and checksum(video) == done.get('sha256')


def render_segments(page, items, ffmpeg, page_digest):
    """items: [(segment name, first frame, end frame, segment path)]. A finished segment is renamed into place and
    recorded with its frame range, page digest and checksum, so an interrupted render resumes at the next scene."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        browser = pw.chromium.launch(args=CHROMIUM_ARGS)
        try:
            tab = browser.new_page(viewport={'width': 1920, 'height': 1080}, device_scale_factor=1)
            tab.route('http*://**/*', lambda route: route.abort())
            tab.goto(Path(page).as_uri())
            tab.evaluate('document.fonts.ready')
            tab.wait_for_timeout(300)
            for _name, start, end, out in items:
                out, partial = Path(out), Path(out).with_suffix('.partial.mp4')
                encoder = subprocess.Popen([ffmpeg, '-y', '-loglevel', 'error', '-f', 'image2pipe', '-framerate', str(FPS),
                                            '-c:v', 'mjpeg', '-i', '-', '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '18',
                                            '-pix_fmt', 'yuv420p', '-threads', '2', str(partial)], stdin=subprocess.PIPE)
                for i in range(start, end):
                    tab.evaluate(f'seek({i / FPS})')
                    # Intermediate frames only (the delivered video is x264 CRF 18): q80 halves capture and decode work.
                    encoder.stdin.write(tab.screenshot(type='jpeg', quality=80))
                encoder.stdin.close()
                if encoder.wait():
                    raise ValueError('Frame encoding failed')
                os.replace(partial, out)
                (out.with_suffix('.json')).write_text(json.dumps({'start': start, 'end': end, 'page': page_digest,
                                                                  'sha256': checksum(out)}))
        finally:
            browser.close()
    return len(items)


def render_range(page, start, end, out, ffmpeg):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        browser = pw.chromium.launch(args=CHROMIUM_ARGS)
        try:
            tab = browser.new_page(viewport={'width': 1920, 'height': 1080}, device_scale_factor=1)
            tab.route('http*://**/*', lambda route: route.abort())
            tab.goto(Path(page).as_uri())
            tab.evaluate('document.fonts.ready')
            tab.wait_for_timeout(300)
            encoder = subprocess.Popen([ffmpeg, '-y', '-loglevel', 'error', '-f', 'image2pipe', '-framerate', str(FPS), '-c:v', 'mjpeg',
                                        '-i', '-', '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '18', '-pix_fmt', 'yuv420p',
                                        '-threads', '2', str(out)], stdin=subprocess.PIPE)
            for i in range(start, end):
                tab.evaluate(f'seek({i / FPS})')
                encoder.stdin.write(tab.screenshot(type='jpeg', quality=80))
            encoder.stdin.close()
            if encoder.wait():
                raise ValueError('Frame encoding failed')
        finally:
            browser.close()
    return str(out)


def brand_scene(name, audio, duration, start, chapter):
    """A fixed opening or closing scene: no alignment (its line never changes), the caption timed over the speech."""
    line = BRAND[name]
    length = max(line['lead'] + duration + line['tail'], line['min'])
    tokens = line['show'].split()
    words = [(w, duration * i / len(tokens)) for i, w in enumerate(tokens)]
    scene = {'id': f'brand-{name}', 'chapter': chapter, 'type': name, 'narration': line['show'], 'brand': True,
             'data': dict(line['data']), 'lead': line['lead'], 't0': round(start, 3), 't1': round(start + length, 3),
             'audio': str(audio), 'duration': duration}
    return scene, captions(words, start + line['lead'], start + length)


def statement_text(data):
    """A statement card's sentence as plain words ('' for any other card)."""
    return ' '.join(str(word[0]) for line in data.get('lines') or [] for word in line if isinstance(word, list) and word)


def scene_timings(scenes):
    """Rendered start/end of every card, kept in the manifest (and so in video_jobs.artifacts after the files are
    pruned): the performance analysis maps the audience retention curve onto these scenes."""
    return [{'id': s['id'], 'type': s['type'],
             'heading': str(s['data'].get('title') or s['data'].get('question') or statement_text(s['data'])
                            or s['type'])[:80],
             't0': s['t0'], 't1': s['t1']} for s in scenes]


class MotionRenderer:
    def __init__(self, settings, aligner=None, library=None):
        self.settings = settings
        self.aligner = aligner or Aligner(settings.video_alignment_model, settings.video_alignment_threads)
        self._library = library
        self.episode_assets, self.generated_used, self.sign_conflicts = {}, set(), []

    @property
    def library(self):
        """Reviewed images only: {id: {file, kind, author, license, source, tags, ...}} from the asset manifest."""
        if self._library is None:
            path = Path(self.settings.video_asset_dir) / 'manifest.json'
            self._library = json.loads(path.read_text()) if path.exists() else {}
        return self._library

    def _page(self, job, plan, directory):
        page = directory / 'page'
        shutil.copytree(files('quant_company.video').joinpath('design'), page, dirs_exist_ok=True)
        (page / 'img').mkdir(exist_ok=True)
        scenes, used = [], {}
        for scene in plan.scenes:
            data = json.loads(json.dumps(scene.data))
            for holder in self._images(data):
                asset = self._asset(holder.pop('asset'))
                name = Path(asset['file']).name
                shutil.copy2(Path(self.settings.video_asset_dir) / asset['file'], page / 'img' / name)
                holder['file'] = 'img/' + name
                # Real photos keep their credit chip; generated pictures and illustrations carry none (spec §14; owner,
                # 2026-10-13: no 'AI 생성 이미지' text on screen). Only a real photo is drawn large; a card whose picture is
                # anything else shows its number on yellow (template v6, owner 2026-12-07).
                holder['credit'] = f"자료사진 · {credit_author(asset['author'])} · {asset['license']}" if asset['kind'] == '자료사진' else ''
                holder['photo'] = asset['kind'] == '자료사진'
                used[name] = asset
            data['id'] = scene.id
            self.sign_conflicts += single_arrows(scene.type, data)
            scenes.append({'id': scene.id, 'chapter': scene.chapter, 'type': scene.type, 'narration': scene.narration, 'data': data})
        return page, scenes, used

    def _images(self, value):
        if isinstance(value, dict):
            if 'asset' in value:
                yield value
            for v in value.values():
                yield from self._images(v)
        elif isinstance(value, list):
            for v in value:
                yield from self._images(v)

    def render(self, job, plan, directory, audio_paths, texts=None, brand=None, music=None):
        """brand: {'sting': audio, 'endcard': audio} adds the fixed opening and closing; without it the episode renders
        as written (an episode is never held for them). music: the bed's file (a remote render's, from its inputs);
        without it the bed is the Shorts' (render.music_track). No track, or a mix that fails, renders without music."""
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        # One render per directory: a thread left behind by an interrupted tick keeps the lock until it finishes.
        lock = os.open(directory / '.render.lock', os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(lock)
            raise RenderInProgress(str(directory)) from None
        try:
            return self._render(job, plan, directory, audio_paths, texts, brand, music)
        finally:
            os.close(lock)

    def _asset(self, asset_id):
        # gen-* IDs: this episode's checked picture or its library fallback (video/illustrations.py).
        asset = self.episode_assets.get(asset_id) or self.library[asset_id]
        if asset.get('kind') == GENERATED:
            self.generated_used.add(asset_id)
        return asset

    def _render(self, job, plan, directory, audio_paths, texts, brand=None, music=None):
        self.sign_conflicts, self.generated_used = [], set()
        self.episode_assets = library_entries(job, plan, self.settings, self.library)
        page, scenes, used = self._page(job, plan, directory)
        day = job['source']['day']
        day = day_of(day)
        t, changes, prev, alignment, all_captions, heard, misheard = 0.0, [], None, [], [], [], {}
        texts = texts or [spoken(scene['narration']) for scene in scenes]
        opening = closing = None
        if brand:
            # The opening shares the first chapter, so chapters still start at 00:00 and no wipe runs into the question.
            opening, cues = brand_scene('sting', brand['sting'], float(probe(brand['sting'], self.settings)['format']['duration']),
                                        t, scenes[0]['chapter'])
            all_captions += cues
            t, prev = opening['t1'], opening['chapter']
        for number, (scene, audio, said) in enumerate(zip(scenes, audio_paths, texts, strict=True)):
            duration = float(probe(audio, self.settings)['format']['duration'])
            if not 1 <= duration <= 150:
                raise ValueError('Narration scene duration outside limits')
            # Speech-to-text is the slowest preparation step; a resumed render reuses it for the same take.
            cache, key = directory / f'align-{number:02}.json', checksum(audio) + ':' + digest(said)
            try:
                kept = json.loads(cache.read_text())
                aligned = kept['aligned'] if kept.get('key') == key else None
            except (OSError, ValueError, KeyError):
                aligned = None
            if aligned is None:
                aligned = self.aligner.align(audio, said)
                cache.write_text(json.dumps({'key': key, 'aligned': aligned}, ensure_ascii=False))
            alignment.append(aligned)
            heard += [f"Scene {scene['id']}: {finding}" for finding in aligned.get('findings', [])]
            if aligned.get('findings'):
                misheard[scene['id']] = list(aligned['findings'])
            length = max(LEAD + duration + TAIL, MIN_SCENE.get(scene['type'], 4.5))
            scene.update(t0=round(t, 3), t1=round(t + length, 3), audio=str(audio), duration=duration)
            words = aligned.get('words') or [{'word': c['text'], 'start': c['start'], 'end': c['end']} for c in aligned['cues']]
            cues = captions(word_times(scene['narration'], words, duration), t + LEAD, t + length)
            all_captions += cues
            if scene['chapter'] != prev and t > 0:
                changes.append(round(t, 3))
            prev = scene['chapter']
            t += length
        if brand:
            # The closing stays in the last chapter: it opens no chapter of its own in the description.
            closing, cues = brand_scene('endcard', brand['endcard'],
                                        float(probe(brand['endcard'], self.settings)['format']['duration']), t, prev)
            all_captions += cues
            t = closing['t1']
        scenes = [s for s in (opening, *scenes, closing) if s]
        total = round(t, 3)
        if not 3 <= total <= 600:
            raise ValueError('Video duration outside production limit')
        # Files delivered to the owner in Slack are the final upload copy and carry no review mark. A private YouTube
        # copy awaiting the in-Slack public approval keeps it.
        review_copy = job.get('policy', {}).get('delivery') == 'youtube' and not self.settings.video_publish_enabled
        sample = '검토용 샘플' if review_copy else ''
        # No collection or article clock time on screen (spec §14); the description keeps the data basis.
        ticker = plan.ticker.model_dump(mode='json')
        self.sign_conflicts += single_arrows('', {}, ticker)
        for item in ticker['items']:
            item['value'] = ticker_number(item['value'])
        ep = {'date_label': f"{day:%m.%d} {WEEKDAYS[day.weekday()]}", 'asof': '',
              'sample_mark': sample, 'brand_name': CHANNEL['name'], 'logo': CHANNEL['logo'],
              'brand_label': EDITIONS.get(job['source'].get('edition_kind', 'am'), EDITIONS['am']), 'chapter_names': chapter_names(scenes),
              'ticker': ticker, 'scenes': scenes, 'total': total, 'changes': changes,
              'captions': all_captions}
        (page / 'episode.js').write_text('window.EP=' + json.dumps(ep, ensure_ascii=False) + ';')
        index = page / 'index.html'
        page_digest = digest({'episode': ep, 'plan': plan.model_dump(mode='json'), 'fps': FPS, 'renderer': RENDERER_DIGEST})
        issues, findings, stills = {}, list(heard), []
        if self.sign_conflicts:
            findings.append('Written arrow contradicts the direction field (screen follows the field): '
                            + ', '.join(self.sign_conflicts)[:300])
        (directory / 'review').mkdir(exist_ok=True)
        try:
            layout = json.loads((directory / 'layout.json').read_text())
            layout = layout if layout.get('page') == page_digest and (directory / 'thumbnail.png').is_file() else None
        except (OSError, ValueError):
            layout = None
        if layout:
            issues, stills = layout['issues'], layout['stills']
            findings += layout['thumbnail']
        else:
            issues, stills, thumbnail = self._layout(plan, page, index, ep, scenes, all_captions, directory)
            findings += thumbnail
            (directory / 'layout.json').write_text(json.dumps({'page': page_digest, 'issues': issues, 'stills': stills,
                                                               'thumbnail': thumbnail}, ensure_ascii=False))
        if issues:
            # A finding, not a stop: the episode is still produced and the owner sees exactly which scenes overflow.
            (directory / 'layout-qa.json').write_text(json.dumps(issues, ensure_ascii=False, indent=1))
            findings.append('Text exceeds safe screen area in scenes ' + ', '.join(issues))
        frames = int(total * FPS)
        # One segment per scene: a resumed render skips every finished scene. Workers take scenes by frame count.
        bounds = [round(scene['t0'] * FPS) for scene in scenes] + [frames]
        segments = [(f'{n:02}-{part:02}', first, min(first + SEGMENT_FRAMES, bounds[n + 1]),
                     str(directory / f'seg-{n:02}-{part:02}.mp4'))
                    for n in range(len(scenes))
                    for part, first in enumerate(range(bounds[n], bounds[n + 1], SEGMENT_FRAMES))]
        todo = [s for s in segments if not segment_done(directory, s[0], s[1], s[2], page_digest)]
        workers = max(1, min(self.settings.video_render_workers, len(todo) or 1))
        loads, plans = [0] * workers, [[] for _ in range(workers)]
        for segment in sorted(todo, key=lambda s: s[1] - s[2]):
            k = loads.index(min(loads))
            plans[k].append(segment)
            loads[k] += segment[2] - segment[1]
        work = [(str(index), sorted(items), self.settings.video_ffmpeg, page_digest) for items in plans if items]
        if len(work) == 1:
            render_segments(*work[0])
        elif work:
            with ProcessPoolExecutor(len(work)) as pool:
                list(pool.map(render_segments, *zip(*work, strict=True)))
        (directory / 'parts.txt').write_text(''.join(f"file '{Path(s[3]).name}'\n" for s in segments))
        silent = directory / 'silent.mp4'
        run([self.settings.video_ffmpeg, '-y', '-v', 'error', '-f', 'concat', '-safe', '0', '-i', str(directory / 'parts.txt'), '-c', 'copy', str(silent)])
        pieces = []
        for i, scene in enumerate(scenes):
            piece = directory / f'aud-{i:02}.wav'
            run([self.settings.video_ffmpeg, '-y', '-v', 'error', '-i', scene['audio'], '-af', f"adelay={int(scene.get('lead', LEAD) * 1000)}:all=1,apad",
                 '-t', f"{scene['t1'] - scene['t0']:.3f}", '-ar', '48000', '-ac', '2', str(piece)])
            pieces.append(piece)
        (directory / 'aud.txt').write_text(''.join(f"file '{p.name}'\n" for p in pieces))
        narration = directory / 'narration.wav'
        run([self.settings.video_ffmpeg, '-y', '-v', 'error', '-f', 'concat', '-safe', '0', '-i', str(directory / 'aud.txt'),
             '-af', 'loudnorm=I=-16:TP=-2.0:LRA=11,alimiter=limit=0.79:level=false', '-ar', '48000', str(narration)])
        # The Shorts' music bed under the whole episode (owner, 2026-10-20), mixed after the narration's loudness.
        sound, bed, track = narration, None, music or music_track(self.settings, job)
        if track is not None:
            sound, bed, found = mix_music(self.settings, directory, narration, total, track)
            findings += found
        output = directory / 'video.mp4'
        run([self.settings.video_ffmpeg, '-y', '-v', 'error', '-i', str(silent), '-i', str(sound), '-c:v', 'copy', '-c:a', 'aac',
             '-b:a', '192k', '-shortest', '-movflags', '+faststart', str(output)])
        media = probe(output, self.settings)
        video = next((s for s in media['streams'] if s['codec_type'] == 'video'), {})
        duration = float(media['format']['duration'])
        if (video.get('width'), video.get('height')) != (1920, 1080) or abs(duration - total) > 0.5:
            raise ValueError('Final video dimensions or audio duration mismatch')
        run([self.settings.video_ffmpeg, '-v', 'error', '-i', str(output), '-f', 'null', '-'], timeout=300)
        measured = quality_probe(output, self.settings, strict=False)
        findings += measured.pop('findings')
        if measured['true_peak_dbfs'] > -1.5:
            findings.append(f"True peak {measured['true_peak_dbfs']:.1f} dBTP above -1.5")
        manifest = self._package(job, plan, directory, scenes, all_captions, alignment, used, duration, measured, frames,
                                 findings, review={'frames': stills + [{'scene': 'thumbnail', 'file': 'thumbnail.png'}],
                                                   'audio': misheard}, music=bed)
        # Intermediates are not part of the reviewed artifact set (about 0.2 GB per episode).
        for path in [*directory.glob('part-*.mp4'), *directory.glob('aud-*.wav'), directory / 'silent.mp4',
                     directory / 'narration.wav', directory / 'mixed.wav', directory / 'parts.txt', directory / 'aud.txt']:
            path.unlink(missing_ok=True)
        shutil.rmtree(directory / 'page', ignore_errors=True)
        return manifest

    def _layout(self, plan, page, index, ep, scenes, all_captions, directory):
        from playwright.sync_api import sync_playwright

        issues, stills = {}, []
        with sync_playwright() as pw:
            browser = pw.chromium.launch(args=CHROMIUM_ARGS)
            try:
                tab = browser.new_page(viewport={'width': 1920, 'height': 1080})
                tab.route('http*://**/*', lambda route: route.abort())
                errors = []
                tab.on('pageerror', lambda e: errors.append(str(e)))
                tab.goto(index.as_uri())
                tab.evaluate('document.fonts.ready')
                if errors:
                    raise ValueError('Template failed to build the episode')
                for number, scene in enumerate(scenes):
                    tab.evaluate(f"seek({scene['t1'] - 0.6})")
                    found = tab.evaluate(QA_JS)
                    # The settled frame an editor would look at; reviewed by Claude before delivery. The fixed opening
                    # and closing are the same in every episode, so they are checked here but not sent for review.
                    name = f"review/{number:02}-{scene['id']}.jpg"
                    tab.screenshot(path=str(directory / name), type='jpeg', quality=60)
                    if not scene.get('brand'):
                        stills.append({'scene': scene['id'], 'file': name})
                    for a, b, _ in (c for c in all_captions if scene['t0'] <= c[0] < scene['t1']):
                        tab.evaluate(f'seek({(a + b) / 2})')
                        if tab.evaluate("document.querySelector('#capbox').getBoundingClientRect().height") > CAPTION_TWO_LINES:
                            found.append(['caption-3-lines', ''])
                    if found:
                        issues[scene['id']] = found
                thumbnail = self._thumbnail(browser, plan, page, ep, directory)
            finally:
                browser.close()
        return issues, stills, thumbnail

    def _thumbnail(self, browser, plan, page, ep, directory):
        image = ''
        if plan.thumbnail_image and (plan.thumbnail_image in self.library or plan.thumbnail_image in self.episode_assets):
            asset = self._asset(plan.thumbnail_image)
            image = 'img/' + Path(asset['file']).name
            shutil.copy2(Path(self.settings.video_asset_dir) / asset['file'], page / image)
        stat_dir = 'up' if '▲' in plan.thumbnail_stat else 'dn' if '▼' in plan.thumbnail_stat else ''
        html = (page / 'thumbnail.html').read_text()
        for k, v in {'date': ep['date_label'], 'question': escape(plan.thumbnail), 'stat': escape(plan.thumbnail_stat),
                     'stat_dir': stat_dir, 'image': image, 'mark': ep['sample_mark'], 'brand': ep['brand_label']}.items():
            html = html.replace('{{' + k + '}}', v)
        (page / 'thumbnail.render.html').write_text(html)
        tab = browser.new_page(viewport={'width': 1280, 'height': 720})
        tab.route('http*://**/*', lambda route: route.abort())
        tab.goto((page / 'thumbnail.render.html').as_uri())
        tab.evaluate('document.fonts.ready.then(() => fit())')
        # The question must end above the stat and the stat above the bar (10/14 AM: a third line covered the stat).
        found = [] if tab.evaluate("""(() => {const r = s => document.querySelector(s).getBoundingClientRect();
            return r('.q').bottom <= r('.n').top + 1 && r('.n').bottom <= r('.bar').top;})()""") \
            else ['Thumbnail text exceeds safe screen area']
        tab.screenshot(path=str(directory / 'thumbnail.png'))
        tab.close()
        return found

    def _package(self, job, plan, directory, scenes, all_captions, alignment, used, duration, measured, frames, findings=(),
                 review=None, music=None):
        def stamp(x):
            ms = round(x * 1000)
            return f'{ms // 3600000:02}:{ms // 60000 % 60:02}:{ms // 1000 % 60:02},{ms % 1000:03}'

        (directory / 'subtitles.srt').write_text('\n'.join(f'{i + 1}\n{stamp(a)} --> {stamp(b)}\n{re.sub("<[^>]+>", "", t)}\n'
                                                            for i, (a, b, t) in enumerate(all_captions)))
        (directory / 'script.txt').write_text('\n\n'.join(s.narration for s in plan.scenes))
        (directory / 'plan.json').write_text(plan.model_dump_json(indent=2))
        (directory / 'alignment.json').write_text(json.dumps(alignment, ensure_ascii=False, indent=2, default=str))
        cited = [c for s in plan.scenes for c in s.claim_ids]
        refs, _ = body_references(job['source'], cited)
        sources = [{'publisher': refs[i][2:].split(' / ')[0], 'url': refs[i + 1]} for i in range(0, len(refs), 2)]
        chapters, seen = [], set()
        for s in scenes:
            if s['chapter'] not in seen:
                seen.add(s['chapter'])
                chapters.append({'start': s['t0'], 'title': CHAPTER_TITLES[s['chapter']]})
        copy = compose_upload(plan.upload, day_of(job['source']['day']), cutoff_of(job['source']['cutoff']),
                              job['source'].get('edition_kind', 'am'),
                              [(c['start'], plan.thumbnail if i == 0 else c['title']) for i, c in enumerate(chapters)],
                              refs, self.settings.video_playlist_url, strict=False)
        findings = [*findings, *copy.pop('findings', [])]
        # The signup lines go on after the copy checks, in the copy YouTube is given too, while it fits the limit.
        description = SIGNUP_LEAD + copy['description']
        if len(description.encode()) > 5000:
            description = copy['description']
            findings.append('Upload copy: the mail signup lines would pass the YouTube description limit; left out')
        photos = [a for a in used.values() if a['kind'] == '자료사진']
        credits = ''.join(f"\n- {a['subject']} · {credit_author(a['author'])} · {a['license']}"
                          + (f" ({a['license_url']})" if a.get('license_url') else '')
                          + f"\n  원본: {a['source']}" + (f"\n  변경: {a['changes']}" if a.get('changes') else '')
                          for a in photos)
        publish = job['policy'].get('publish_at')
        when = f"[공개 시각]\n{datetime.fromisoformat(publish).astimezone(KST):%Y-%m-%d %H:%M} KST\n\n" if publish else ''
        (directory / 'upload.txt').write_text(when + f"[제목]\n{copy['title']}\n\n[설명]\n{description}\n\n[태그]\n{', '.join(copy['tags'])}\n\n"
                                              f"[고정 댓글]\n{plan.pinned_comment}\n\n{SIGNUP_COMMENT}\n"
                                              + (f"\n[자료사진 출처]{credits}\n" if photos else ''))
        (directory / 'sources.json').write_text(json.dumps(sources, ensure_ascii=False, indent=2))
        (directory / 'assets.json').write_text(json.dumps(used, ensure_ascii=False, indent=2))
        names = ['video.mp4', 'thumbnail.png', 'subtitles.srt', 'script.txt', 'plan.json', 'alignment.json', 'upload.txt',
                 'sources.json', 'assets.json']
        manifest = {'title': copy['title'], 'tags': copy['tags'], 'duration': duration, 'qa_passed': True, 'human_watched': False, 'template': 'motion-v2', 'fps': FPS, 'frames': frames,
                    'checks': ['source_numbers', 'layout_dom', 'caption_lines', 'real_speech_timestamps', 'transcription', 'dimensions',
                               'av_duration', 'full_decode', 'black_frames', 'silence', 'loudness', 'true_peak'],
                    'audio_quality': measured, 'findings': list(findings), 'review': review or {'frames': [], 'audio': {}},
                    'files': {n: checksum(directory / n) for n in names},
                    'generated_images': sorted(self.generated_used),
                    'chapters': chapters, 'scenes': scene_timings(scenes), 'description': description,
                    'brand': [s['type'] for s in scenes if s.get('brand')], 'music': music,
                    'directory': str(directory), 'renderer': RENDERER_DIGEST}
        manifest['digest'] = digest(manifest)
        (directory / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2))
        return manifest
