import asyncio
import base64
import contextlib
import io
import json
import math
import shutil
from datetime import UTC, datetime
from pathlib import Path

import httpx
from pydantic import ValidationError

from ..company import PolicyError
from ..contracts import PROMPT_MAX_CHARS, ProviderAttachment, ProviderFault, ProviderRequest
from ..providers.claude_runner import CLAUDE_ONLY, ClaudeRequest
from ..providers.client import RuntimeClient
from . import copies as copies_module
from . import shorts_review
from . import store as store_module
from . import thumbnail as thumbs
from .channels import CHANNELS, brand_lines
from .contracts import (
    VideoReview,
    VisualReview,
    digest,
    production_prompt,
    review_prompt,
    visual_review_prompt,
)
from .copies import HOLD as COPY_HOLD
from .copies import CopyStore
from .craft import craft_review, with_craft
from .episode import (
    ScreenFix,
    ScriptFix,
    apply_screen_fix,
    apply_script_fix,
    episode_prompt,
    fresh_library,
    plan_class,
    plan_findings,
    screen_fix_prompt,
    script_fix_prompt,
    template,
    tidy_tags,
)
from .lineup import coverage_findings, lineup
from .motion import BRAND, RENDERER_DIGEST, MotionRenderer
from .motion import FPS as MOTION_FPS
from .render import Renderer, RenderInProgress, korean_numbers, probe, spoken, verify_artifacts
from .runway import RETAKE_RESERVE, RunwaySpeech, SpeechFailed, download_audio, speech_credits
from .shorts import CHECKS as SHORTS_CHECKS
from .shorts import (
    SHORTS_RENDERER_DIGEST,
    ShortsPlan,
    ShortsRenderer,
    ShortsSuperseded,
    agenda_line,
    date_line,
    estimated_seconds,
    opener_line,
    outro_line,
    settle,
    shorts_prompt,
    shorts_violations,
)
from .shorts_store import HOLD as SHORTS_HOLD
from .shorts_store import SCRIPTED as SHORTS_SCRIPTED
from .shorts_store import ShortsStore
from .store import UncertainEffect, VideoStore
from .youtube import YouTube

# A tick waits this long for a turn, then checks back: claude-runtime keeps running it under the same request ID.
VIDEO_MODEL_WAIT_SECONDS = 120
# A Shorts turn beside its episode in production (shorts_store._beside) only hands the turn over and checks back on
# later ticks, so the worker returns to the episode's next step within seconds. claude-runtime gives it the API lane
# first and otherwise the Shorts' own subscription slot, never the episode's (claude_runner.LOCKS, owner 2026-11-18).
EARLY_WAIT_SECONDS = 5
# A turn refused there is asked again no sooner than this: a superseded cut's turn may hold the Shorts' slot up to the
# video process limit, the slot answers busy in seconds, and each ask is a new request.
SHORTS_BUSY_SECONDS = 60
# Like an editor in a Claude session: rewrite until the checks pass, then keep the best version and report the rest.
PLAN_ATTEMPTS = 6
REVIEW_ROUNDS = 2
# A turn the runtime lost (uncertain: the CLI exited or its result went missing; timeout: the process limit) says nothing
# about the script. It is asked again as a new request after a pause and uses none of the attempts or rounds above, up to
# these limits (2026-10-13 PM: five CLI exits in a row used five of six attempts, so fifteen review concerns never got a
# new version).
RUNTIME_OUTCOMES = frozenset({'uncertain', 'timeout'})
PLAN_RUNTIME_RETRIES = 8
REVIEW_RUNTIME_RETRIES = 4
REVIEW_CHECKS = ('facts', 'numbers', 'conditions', 'coverage', 'readability')
# Two looks at the rendered frames: one fix and re-render, then the files go out with what is left (11/01-11/06: all
# eleven episodes took three looks and two re-renders, about 13 minutes a round, and none passed), like the Shorts.
INSPECT_ROUNDS = 2
# The fixed opening and closing lines (motion.BRAND) are recorded once per voice and kept for every later episode. Raise
# the take to record them again when the owner rejects one: the kept file and its receipt keys carry it.
BRAND_TAKE = 1
# Shorts (video/shorts.py), like the episode, is never given up on its checks (owner, 10/20 PM): after this many written
# versions (lost turns not counted) the one with the fewest findings is produced and its findings travel with the files.
# With no version of the current shape at all, one more is asked for every SHORTS_RETRY seconds until the next episode
# starts. Its voice never takes the credits the next episodes need: SHORTS_CREDIT_RESERVE stay in the month's budget.
SHORTS_ATTEMPTS = 5
# Reviewed like the episode's script (REVIEW_ROUNDS): a lost review turn is asked again, up to these many times.
SHORTS_REVIEW_ROUNDS, SHORTS_REVIEW_RUNTIME_RETRIES = 2, 4
# One look at the frames, one fixed re-render, one more look (10/30 AM: three looks and two re-renders of about 12
# minutes each, mostly for problems of the template that screen text cannot change).
SHORTS_INSPECT_ROUNDS = 2
SHORTS_RETRY = 1800
# Shorts versions and reviews that wrote nothing: lost turns, and turns the runtime refused beside the episode.
SHORTS_UNWRITTEN = RUNTIME_OUTCOMES | {'lane_refused'}
SHORTS_CREDIT_RESERVE = 80
REVIEW_PHASES = frozenset({'review', 'visual'})
# How often a running step renews its claim (holding; store.LEASE).
RENEW_SECONDS = 60
# The company prompt limit: a previous script version that would not fit is left out of the revision request.
PROMPT_LIMIT = PROMPT_MAX_CHARS


@contextlib.asynccontextmanager
async def holding(store, row, hold):
    """Renews a claim's short lease (store.LEASE) while its step runs, so only a live worker keeps the job. A step that
    saves or waits sets its own; one that ends with neither keeps the job until hold after the claim."""
    keep, held, stop = datetime.now(UTC) + hold, row['lease_until'], asyncio.Event()

    async def renew():
        nonlocal held
        while True:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), RENEW_SECONDS)
                return
            until = datetime.now(UTC) + store_module.LEASE
            try:
                renewed = await asyncio.to_thread(store.renew, row, held, until)
            except Exception:  # noqa: BLE001 - the database briefly away: the lease still runs, the next round tries
                continue
            if not renewed:
                return
            held = until

    task = asyncio.create_task(renew())
    try:
        yield
    finally:
        stop.set()
        await task
        # Not kept (the database away): the job is only claimed again sooner.
        with contextlib.suppress(Exception):
            await asyncio.to_thread(store.renew, row, held, keep)


class BrandUnavailable(ValueError):
    """The fixed opening and closing lines cannot be used for this episode (video/motion.py BRAND)."""


class ModelRejected(ValueError):
    """An executed turn without a usable output (contract failure or process limit); the detail names the rule."""

    def __init__(self, code, detail):
        super().__init__(code)
        self.code, self.detail = code, detail


def written_attempts(qa):
    """Script attempts the model actually answered (a lost runtime turn is not one)."""
    return sum(a['outcome'] not in RUNTIME_OUTCOMES for a in qa.get('plan_attempts', []))


def render_key(job, takes, images, brand=None):
    """Render directories are named by what they render, so an interrupted render resumes scene by scene and a changed
    plan, take, picture or renderer code gets a new directory (a committed attempt is never overwritten)."""
    return 'render-' + digest({'plan': job['plan'], 'takes': list(takes), 'template': template(job), 'fps': MOTION_FPS,
                               'renderer': RENDERER_DIGEST, **({'images': images} if images else {}),
                               **({'brand': brand} if brand else {})})[:20]


def voice(job):
    """The speech request's voice fields. voice_id appears only when the job's policy froze one, so the takes and brand
    lines of jobs on a preset voice keep their keys."""
    policy = job['policy']
    return {'voice': policy['voice'], **({'voice_id': policy['voice_id']} if policy.get('voice_id') else {})}


def brand_requests(job, lines=None):
    """The speech requests of the fixed lines (lines: a channel's, channels.brand_lines; 뭐든story's by default)."""
    return {name: {'text': line['say'], **voice(job), 'model': job['policy']['speech_model']}
            for name, line in (lines or BRAND).items()}


def brand_name(name, request):
    return f"{name}-{digest({**request, 'take': BRAND_TAKE})[:16]}"


def brand_file(settings, name, request):
    return Path(settings.video_artifact_dir) / 'brand' / f'{brand_name(name, request)}.mp3'

def attempt_key(phase, number):
    return phase if number == 1 else f'{phase}-{number}'


def repair_feedback(base, findings):
    note = ('The previous version was rejected. Fix every item below and keep what already followed the rules:\n'
            + '\n'.join(f'- {f}' for f in findings[:50]))
    return f'{base}\n\n{note}' if base else note


def open_concerns(qa):
    """The reviewer's concerns on the last reviewed version; they travel with every later version until the next review
    (10/14 AM: a failed check replaced them in the feedback, so later versions never saw eleven concerns)."""
    rounds = [r for r in qa.get('review_rounds', []) if r.get('outcome') not in RUNTIME_OUTCOMES]
    return list(rounds[-1].get('concerns', [])) if rounds else []


def proposal(job, plan):
    # A motion script loses the tags its text does not carry instead of being rejected for them (episode.tidy_tags).
    return tidy_tags(plan) if template(job) == 'motion-v2' else plan


def contract_detail(error):
    return '; '.join('.'.join(map(str, e['loc'])) + ': ' + e['msg']
                     for e in error.errors(include_url=False, include_input=False))[:1500]


def single_artifact(response, request):
    """A claude-runtime answer to exactly this request on its model: one artifact and nothing a model could act on."""
    decision = response.decision
    return not (response.provider != "claude" or response.usage.get("actual_model") != request.model
                or response.request_id != request.request_id or len(decision.artifacts) != 1
                or decision.status != 'complete' or decision.tools or decision.delegations or decision.messages
                or decision.memories or decision.follow_up or response.web_searches)


class VideoFailure(ValueError):
    """A stage failure with an operator-facing reason code (store.REASONS); never carries URLs or secrets."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def after_failed_speech(qa):
    """The render state once a narration goes back to be asked again (store.fail_speech). An attempt that never
    launched spent nothing and is forgotten, so the render goes back to Fargate rather than the worker (2026-12-14 AM:
    three attempts ended on the same Runway answer and left render_local set)."""
    qa = dict(qa or {})
    if qa.get('render'):
        qa['render'] = {**qa['render'], 'attempts': [a for a in qa['render'].get('attempts', []) if a.get('task')]}
    qa.pop('render_local', None)
    return qa


def shorts_effort(policy):
    """The Shorts editors' effort: the episode script's (xhigh), not the episode review's max. Measured on the 10/27
    close preview with the same script, an xhigh review found max's findings in 5 minutes instead of 15 (34k output
    tokens instead of 106k); the owner left the choice to the measurement (2026-10-28: "너가 최적으로 진행해줘")."""
    return policy.get('effort', 'high')


def refused_wait(error):
    """Seconds before a Shorts turn refused beside its episode is asked again (SHORTS_BUSY_SECONDS at the soonest)."""
    return max(SHORTS_BUSY_SECONDS, error.retry_after_seconds or 0)


def cut_basis(row, job):
    """The episode a cut is written against: as it was when the cut began beside it (qa.episode, shorts_store._beside),
    so a turn asked again sends the identical prompt while the episode's final edits go on; the job itself otherwise."""
    frozen = (row['qa'] or {}).get('episode')
    if not frozen:
        return job
    return {**job, 'plan': frozen['plan'], 'qa': {**(job.get('qa') or {}), 'review_findings': frozen['concerns']}}


def fix_adds_findings(before, after):
    """True when a screen fix leaves any finding the cut did not have (trading one for another is not a fix)."""
    return bool(set(after) - set(before))


def free_gb(path):
    path = Path(path)
    while not path.exists() and path != path.parent:
        path = path.parent
    return shutil.disk_usage(path).free / 1e9


class VideoRunner:
    def __init__(self, company, provider=None, speech=None, renderer=None, youtube=None, images=None):
        self.store = VideoStore(company)
        self.settings = company.settings
        self._provider = self._early = provider
        self._images = images
        self.speech = speech or RunwaySpeech(self.settings.video_credentials_dir)
        self._renderer = renderer
        self._remote = None
        self.youtube = youtube or YouTube(self.settings)
        self.shorts, self.shorts_renderer = ShortsStore(company), None
        self.copies = CopyStore(company)

    @property
    def images(self):
        if self._images is None:
            from .illustrations import ImageClient

            self._images = ImageClient(self.settings.video_image_runtime_url,
                                       self.settings.model_runtime_token.get_secret_value())
        return self._images

    def find_photos(self, job, items, folder, skip=frozenset(), thumbnail=''):
        """Commons candidates for each photo request (network only); a failed lookup leaves that picture without one.
        skip: Commons titles and file hashes of earlier thumbnails, never offered again for this episode's thumbnail
        picture (owner, 2026-10-14); thumbnail: that picture's ID (every item when empty)."""
        import hashlib

        from . import photos

        folder.mkdir(parents=True, exist_ok=True)
        found = {}
        for item in items:
            rows = []
            try:
                avoid = skip if not thumbnail or item.id == thumbnail else frozenset()
                for row in photos.search(photos.query(item))[:8]:
                    if len(rows) >= photos.CANDIDATES:
                        break
                    if row.get('title') in avoid:
                        continue
                    try:
                        data = photos.download(row)
                    except Exception:  # noqa: BLE001 - one unreadable file: try the next candidate
                        continue
                    sha = hashlib.sha256(data).hexdigest()
                    if sha in avoid:
                        continue
                    name = f"{item.id}-photo{len(rows) + 1}-{sha[:10]}.jpg"
                    partial = folder / (name + '.partial')
                    partial.write_bytes(data)
                    partial.replace(folder / name)
                    rows.append({**row, 'file': name, 'sha256': sha, 'label': f"{item.id}-c{len(rows) + 1}"})
            except Exception as error:  # noqa: BLE001 - Commons unreachable: generated picture or library fallback
                rows = [{'error': f'{type(error).__name__}'[:80]}]
            found[item.id] = rows
        return found

    async def check_photos(self, job, items, found, folder, round_key):
        """Claude looks at every candidate in one call; the first suitable one per picture is used. No check, no photo."""
        from PIL import Image

        from . import photos
        from .illustrations import request_id

        rows = [(item, row) for item in items for row in found.get(item.id, []) if row.get('file')]
        if not rows:
            return {}
        attachments = []
        for n, (_, row) in enumerate(rows, 1):
            image = Image.open(folder / row['file'])
            image.thumbnail((1280, 720))
            buffer = io.BytesIO()
            image.save(buffer, format='JPEG', quality=80)
            attachments.append(ProviderAttachment(name=f"photo-{n:02}.jpg", media_type='image/jpeg',
                                                  data=base64.b64encode(buffer.getvalue()).decode()))
        prompt = photos.check_prompt([(row['label'], item.subject, photos.query(item)) for item, row in rows])
        try:
            review = await self.model(job, f'visual-photos-{round_key[:8]}', prompt, VisualReview,
                                      'video_visual_review_v1', attachments)
        except ModelRejected:
            return {}
        rejected = {issue.scene for issue in review.issues}
        made = {}
        for item, row in rows:
            if item.id not in made and row['label'] not in rejected:
                made[item.id] = {'request_id': request_id(job, item), 'file': row['file'], 'sha256': row['sha256'],
                                 'kind': photos.KIND, 'subject': item.subject, 'author': row['author'],
                                 'license': row['license'], 'license_url': row['license_url'], 'source': row['page'],
                                 'commons_title': row['title'], 'width': 1920, 'height': 1080}
        return made

    async def illustrate(self, job, plan):
        """Story pictures before speech (owner, 2026-10-12): photo requests get a real, free-licensed photo (one
        Commons lookup and one Claude check per plan). No picture is generated (owner, 2026-12-07: real photos only):
        one without a suitable photo is recorded as failed and shows its fallback, which a card draws only when it is
        a real library photo, else the card shows its number on yellow. True while photos are looked up or checked."""
        from . import photos
        from .illustrations import fresh_fallback, missing, request_id

        recent = (job.get('qa') or {}).get('recent_thumbnails') or []
        if not missing(job, plan):
            # Every picture is made or failed: a thumbnail without its picture never shows an earlier thumbnail's photo.
            used = await asyncio.to_thread(self.store.thumbnail_assets) | {r['library'] for r in recent if r.get('library')}
            fixed = fresh_fallback(plan, (job.get('qa') or {}).get('illustrations') or {},
                                   MotionRenderer(self.settings).library, used)
            if fixed is plan:
                return False
            await asyncio.to_thread(self.store.save, job, 'synthesizing', plan=fixed.model_dump(mode='json'))
            return True
        folder = self.settings.video_artifact_dir / str(job['id']) / 'illustrations'
        asked = [item for item in missing(job, plan) if photos.query(item)]
        # One lookup and one check per plan: keyed by every photo request, not by those still missing, so a picture
        # generated after a rejected photo does not start another round (2026-10-13 v2 ran three checks).
        round_key = digest([[i.id, i.subject, i.brief] for i in plan.illustrations if photos.query(i)]) if asked else None
        qa = dict(job.get('qa') or {})
        if asked and qa.get('photo_round') != round_key:
            skip = frozenset(v for r in recent for v in (r.get('commons_title'), r.get('sha256')) if v)
            found = await asyncio.to_thread(self.find_photos, job, asked, folder, skip, plan.thumbnail_image)
            qa.update(photo_round=round_key, photo_candidates=found, photo_checked=False)
            await asyncio.to_thread(self.store.update_qa, job, qa)
            await asyncio.to_thread(self.store.save, job, 'synthesizing')  # releases the lease for the next tick
            return True
        if asked and not qa.get('photo_checked'):
            chosen = await self.check_photos(job, asked, qa.get('photo_candidates') or {}, folder, round_key)
            qa.update(illustrations={**(qa.get('illustrations') or {}), **chosen}, photo_checked=True)
            await asyncio.to_thread(self.store.update_qa, job, qa)
            await asyncio.to_thread(self.store.save, job, 'synthesizing')
            return True
        made = dict(qa.get('illustrations') or {})
        for item in missing(job, plan):
            made[item.id] = {'request_id': request_id(job, item), 'failed': 'no_photo'}
        qa['illustrations'] = made
        await asyncio.to_thread(self.store.update_qa, job, qa)
        await asyncio.to_thread(self.store.save, job, 'synthesizing')
        return True

    async def design_thumbnail(self, job, plan):
        """The episode's own thumbnail (owner, 2026-11-06; video/thumbnail.py), one model turn per tick: a design is
        checked and drawn on this host, then looked at beside the latest thumbnails, and a finding gets another design.
        After the last design the one with the fewest findings goes out with them; none drawn keeps the template's.
        True while that work remains."""
        qa = dict(job.get('qa') or {})
        state = dict(qa.get('thumbnail') or {})
        if 'final' in state:
            return False
        attempts = [dict(a) for a in state.get('attempts', [])]
        folder = self.settings.video_artifact_dir / str(job['id']) / 'thumbnail'
        if 'recent' not in state:
            # Frozen and saved before any turn, so a turn asked again shows the same thumbnails; the clock starts.
            state.update(recent=await asyncio.to_thread(self.store.recent_thumbnail_files, job),
                         started=datetime.now(UTC).isoformat())
            qa['thumbnail'] = state
            await asyncio.to_thread(self.store.update_qa, job, qa)
        over = (datetime.now(UTC) - datetime.fromisoformat(state['started'])).total_seconds() > thumbs.DESIGN_MINUTES * 60
        current = attempts[-1] if attempts and not attempts[-1].get('done') else None
        if current is None and (len(attempts) >= thumbs.DESIGNS or over):
            state['final'] = thumbs.best(attempts)
        elif current is not None and over:
            # Out of time before the look: a design every check passed goes out, the skipped look noted.
            current['done'] = True
            state['final'] = thumbs.final(current, ['look skipped: the design time ran out'])
        elif current is None:
            number = len(attempts) + 1
            attempt = {'key': attempt_key('thumb', number)}
            try:
                offered = await asyncio.to_thread(self.thumbnail_pictures, job, plan)
                prompt, attachments = await asyncio.to_thread(thumbs.design_request, job, plan, offered, state['recent'],
                                                              attempts[-1] if attempts else None)
            except Exception as error:  # noqa: BLE001 - an unreadable picture: this design is lost, not the episode
                offered, prompt, attachments = [], None, []
                attempt['problems'] = [f'pictures unreadable: {type(error).__name__}: {error}'[:200]]
            if prompt is not None:
                try:
                    design = await self.model(job, attempt['key'], prompt, thumbs.ThumbnailDesign, thumbs.CONTRACT,
                                              attachments)
                except ModelRejected as rejected:
                    attempt['problems'] = [f'design unavailable: {rejected.code}']
                else:
                    texts, problems = thumbs.markup(design, offered)
                    attempt.update(design=design.model_dump(mode='json'), texts=texts, problems=problems)
                    if not problems:  # a page the checks refused is never drawn
                        folder.mkdir(parents=True, exist_ok=True)
                        try:
                            drawn = await asyncio.to_thread(self.draw_thumbnail, design, offered, folder, str(number),
                                                            thumbs.bar_label(job))
                        except Exception as error:  # noqa: BLE001 - Chromium failed: another design, then the template
                            attempt['problems'] = [f'drawing failed: {type(error).__name__}'[:200]]
                        else:
                            facts = thumbs.fact_problems(drawn['texts'], job['source'])
                            attempt.update(file=drawn['file'], sha256=drawn['sha256'], texts=drawn['texts'],
                                           facts=facts, problems=facts + drawn['problems'])
            # Only a drawn design without findings is looked at; any other is followed by the next design.
            attempt['done'] = bool(attempt.get('problems')) or not attempt.get('file')
            attempts.append(attempt)
        else:
            key = attempt_key('visual-thumb', len(attempts))
            try:
                prompt, attachments = await asyncio.to_thread(thumbs.check_request, job, plan, current, state['recent'])
                look = await self.model(job, key, prompt, VisualReview, 'video_visual_review_v1', attachments)
                current['issues'] = [f'{i.detail} → {i.fix}' for i in look.issues]
                passed = look.passed and not look.issues
            except ModelRejected as rejected:
                # Production never waits on the look: a design every check passed goes out, the missing look noted.
                current['issues'], passed = [f'look unavailable: {rejected.code}'], True
            except OSError as error:  # the drawn file cannot be shown: no look, so another design
                current['issues'], passed = [f'look unavailable: {type(error).__name__}'], False
            current['done'] = True
            if passed:
                state['final'] = thumbs.final(current)
        state['attempts'] = attempts
        qa['thumbnail'] = state
        await asyncio.to_thread(self.store.update_qa, job, qa)
        await asyncio.to_thread(self.store.save, job, 'synthesizing')  # releases the lease for the next tick
        return True

    def thumbnail_pictures(self, job, plan):
        return thumbs.pictures(job, plan, self.settings, MotionRenderer(self.settings).library)

    def draw_thumbnail(self, design, offered, folder, name, label=''):
        return thumbs.draw(design, offered, folder, name, label)

    def renderer_for(self, job):
        if self._renderer is not None:
            return self._renderer
        return MotionRenderer(self.settings) if template(job) == 'motion-v2' else Renderer(self.settings)

    @property
    def provider(self):
        # Created on first model call: speech, render and upload stages never need the runtime token.
        if self._provider is None:
            # Wait past the runtime's video process limit so a long plan returns instead of turning uncertain.
            self._provider = RuntimeClient(self.settings.video_model_runtime_url,
                self.settings.model_runtime_token.get_secret_value(), timeout_seconds=VIDEO_MODEL_WAIT_SECONDS,
                expected_provider="claude")
        return self._provider

    @property
    def early_provider(self):
        if self._early is None:
            self._early = RuntimeClient(self.settings.video_model_runtime_url,
                self.settings.model_runtime_token.get_secret_value(), timeout_seconds=EARLY_WAIT_SECONDS,
                expected_provider="claude")
        return self._early

    def asked_api_only(self, job, key, request):
        """Whether this turn was first asked of the API lane alone (beside its episode, before the Shorts had their own
        slot on 2026-11-18): asked again, it must be the identical request (claude-runtime and the effect receipt are
        keyed by its input), also once the episode beside it is out."""
        if not key.startswith('shorts-'):
            return False
        asked = self.store.effect_digest(job, key)
        if asked is None or asked == digest(request.model_dump(mode='json')):
            return False
        try:
            variant = ClaudeRequest.model_validate(request.model_dump() | {'api_only': True})
        except ValidationError:
            return False
        return asked == digest(variant.model_dump(mode='json'))

    async def effect(self, job, key, request, kind, operation, cost=0):
        old = await asyncio.to_thread(self.store.begin_effect, job, key, request, kind, cost)
        if old is not None:
            return old
        result = await operation()
        await asyncio.to_thread(self.store.finish_effect, job, key, result)
        return result

    async def model(self, job, key, prompt, cls, contract=None, attachments=(), effort=None, beside=False):
        """beside: a Shorts turn beside its episode in production, handed over at once (early_provider)."""
        phase = key.split('-')[0]
        policy = job["policy"]
        # Reviews may think longer than writing; jobs frozen before the split use their single effort for both.
        effort = effort or (policy.get("review_effort", policy.get("effort", "high")) if phase in REVIEW_PHASES
                            else policy.get("effort", "high"))
        contract = contract or f"video_{phase}_v1"
        # A contract only claude-runtime serves (the designed thumbnail) is asked as its ClaudeRequest.
        request = (ClaudeRequest if contract in CLAUDE_ONLY else ProviderRequest)(
            request_id=f"video-{job['id']}-{key}", model=policy["model"], reasoning_effort=effort, prompt=prompt,
            output_contract=contract, attachments=list(attachments))
        provider = self.early_provider if beside else self.provider
        if await asyncio.to_thread(self.asked_api_only, job, key, request):
            request = ClaudeRequest.model_validate(request.model_dump() | {'api_only': True})
        failed = await asyncio.to_thread(self.store.effect_receipt, job, key, 'failed')
        if failed:
            raise ModelRejected(failed.get('code', 'invalid_output'), failed.get('detail', ''))

        async def invoke():
            try:
                response = await provider.run(request)
            except ProviderFault as error:
                # All are reported before any inference: a shared lane, an exhausted subscription window or a lapsed
                # subscription login (2026-10-19 AM; the owner renews it by hand).
                if error.code in {'busy', 'quota', 'auth'}:
                    await asyncio.to_thread(self.store.reject_busy_model, job, key, error.code)
                # uncertain = the turn left no usable result (CLI exit, lost result, 2026-10-12 PM). Owner: production
                # never blocks and the call count does not matter, so it is a failed attempt; the next attempt uses a
                # new request ID and the runtime receipt of this one is kept as it is.
                elif error.code in {'invalid_output', 'timeout', 'uncertain'}:
                    detail = str(error.message)[:2000]
                    await asyncio.to_thread(self.store.fail_effect, job, key, {'code': error.code, 'detail': detail})
                    raise ModelRejected(error.code, detail) from None
                raise
            if not single_artifact(response, request):
                raise ValueError("Video model response identity mismatch")
            try:
                result = cls.model_validate_json(response.decision.artifacts[0].content)
            except ValidationError as error:
                detail = contract_detail(error)
                await asyncio.to_thread(self.store.fail_effect, job, key, {'code': 'invalid_output', 'detail': detail})
                raise ModelRejected('invalid_output', detail) from None
            return {"output": result.model_dump(mode="json"), "usage": response.usage,
                    "provider": response.provider, "request_id": response.request_id}

        result = await self.effect(job, key, request.model_dump(mode="json"), "model", invoke)
        return cls.model_validate(result["output"])

    async def tick(self):
        await asyncio.to_thread(self.store.prune)
        if self.store.enabled():
            await asyncio.to_thread(self.store.skip_notices)
            await asyncio.to_thread(self.store.sync_deliveries)
            await asyncio.to_thread(self.store.late_notices)
            free = free_gb(self.settings.video_artifact_dir)
            if free < self.settings.video_min_free_gb:
                await asyncio.to_thread(self.store.hold_for_disk, free)
                return {"state": "disk_low", "free_gb": round(free, 1)}
        for row in await asyncio.to_thread(self.store.pending_notices):
            if self.store.enabled():
                await asyncio.to_thread(self.store.notice, row)
        if self.store.enabled():
            await asyncio.to_thread(self.store.resume_login_blocks)
        job = await asyncio.to_thread(self.store.claim)
        if not job:
            # The episode always goes first: a copy or Shorts step runs only when no episode is in production. A copy's
            # steps are short (a render on Fargate watched once a minute), so it goes before the Shorts.
            if self.copies.enabled() and (stepped := await self.copy_tick()) is not None:
                return stepped
            return await self.shorts_tick() if self.shorts.enabled() else {"state": "idle"}
        try:
            if digest(job["source"]) != job["source_digest"]:
                raise ValueError("Frozen briefing source changed")
            if not self.store.allowed(job):
                raise PolicyError('Video production account or source policy changed')
            async with holding(self.store, job, store_module.HOLD):
                await self.step(job)
        except UncertainEffect:
            await asyncio.to_thread(self.store.save, job, "uncertain", error="external_effect_requires_reconciliation")
            await asyncio.to_thread(self.store.alert, job)
        except SpeechFailed:
            # A narration Runway answered as failed was kept aside (fetch_audio): the voice step asks for it again in a
            # minute. Before, the render asked the same failed task again and the episode stopped (12-03, 12-14 AM).
            await asyncio.to_thread(self.store.save, job, 'synthesizing', qa=after_failed_speech(job.get('qa')))
            await asyncio.to_thread(self.store.wait, {**job, 'state': 'synthesizing'}, 60, 'runway_speech_retake')
        except ProviderFault as error:
            if error.code in {'busy', 'quota', 'pending', 'unavailable'}:
                await asyncio.to_thread(self.store.defer, job, error.retry_after_seconds or 30, error.code)
            elif error.code == 'auth':
                # Production never blocks: the episode asks again every 5 minutes and continues once the login is renewed.
                await asyncio.to_thread(self.store.defer, job, 300, error.code)
                await asyncio.to_thread(self.store.alert, job)
            else:
                uncertain = error.code == 'uncertain' or await asyncio.to_thread(self.store.has_uncertain_effect, job)
                await asyncio.to_thread(self.store.save, job, 'uncertain' if uncertain else "blocked", error="model_" + error.code)
                await asyncio.to_thread(self.store.alert, job)
        except (ValueError, OSError, TimeoutError, httpx.HTTPError, PolicyError) as error:
            # Record a bounded diagnostic code. Exception strings may contain signed media URLs or credentials.
            uncertain = await asyncio.to_thread(self.store.has_uncertain_effect, job)
            code = error.code if isinstance(error, VideoFailure) else "video_stage_failed:" + job["state"]
            await asyncio.to_thread(self.store.save, job, 'uncertain' if uncertain else "blocked",
                                    error="external_effect_requires_reconciliation" if uncertain else code)
            await asyncio.to_thread(self.store.alert, job)
        return {"state": (await asyncio.to_thread(self.store.get, job["id"]))["state"], "job_id": str(job["id"])}

    async def shorts_tick(self):
        await asyncio.to_thread(self.shorts.sync_deliveries)
        row = await asyncio.to_thread(self.shorts.claim)
        if not row:
            return {"state": "idle"}
        job = await asyncio.to_thread(self.store.get, row['job_id'])
        try:
            if digest(job["source"]) != job["source_digest"] or not self.store.allowed(job):
                raise PolicyError('Video production account or source policy changed')
            async with holding(self.shorts, row, SHORTS_HOLD):
                await self.shorts_step(row, job)
        except ShortsSuperseded:
            # The next episode started mid-render: the next claim gives this cut up with its note.
            await asyncio.to_thread(self.shorts.wait, row, 5, 'superseded')
        except SpeechFailed:
            # As for the episode: the failed narration is asked again from the voice step, not given up with the cut.
            await asyncio.to_thread(self.shorts.save, row, 'synthesizing', qa=after_failed_speech(row['qa']))
            await asyncio.to_thread(self.shorts.wait, {**row, 'state': 'synthesizing'}, 60, 'runway_speech_retake')
        except ProviderFault as error:
            if error.code in {'busy', 'quota', 'pending', 'unavailable', 'auth'}:
                # Asked again later under the same request ID, like the episode's turns; the next episode still wins.
                await asyncio.to_thread(self.shorts.wait, row, max(30, error.retry_after_seconds or 300), 'model_' + error.code)
            else:
                await asyncio.to_thread(self.shorts.skip, row, 'model_' + error.code, '쇼츠는 대본 작성 실행기 오류로 만들지 않았습니다.')
        except UncertainEffect:
            await asyncio.to_thread(self.shorts.skip, row, 'external_effect_requires_reconciliation',
                                    '쇼츠는 음성 생성 결과를 확인할 수 없어 멈췄습니다. 같은 요청을 다시 보내지 않습니다.')
        except Exception as error:  # noqa: BLE001 - Runway and Chromium errors arrive in many shapes; none may hold the episode
            if await asyncio.to_thread(self.store.has_uncertain_effect, job):
                # A voice request may have been charged without its answer: kept as it is, never sent again.
                await asyncio.to_thread(self.shorts.skip, row, 'external_effect_requires_reconciliation',
                                        '쇼츠 음성 생성 결과를 확인할 수 없어 멈췄습니다(요금이 나갔을 수 있음). 같은 요청을 다시 보내지 않습니다.')
            else:
                await asyncio.to_thread(self.shorts.skip, row, f'shorts_failed:{row["state"]}:{type(error).__name__}',
                                        '쇼츠를 만들지 못했습니다. 본편은 영향이 없습니다.')
        current = await asyncio.to_thread(self.shorts.get, row['job_id'])
        return {"state": "shorts_" + current['state'], "job_id": str(row['job_id'])}

    # ---- Channel copies (video/copies.py) ---------------------------------------------------------------------

    async def copy_tick(self):
        """One step of another channel's copy of a delivered episode or Shorts; None when no copy is due."""
        await asyncio.to_thread(self.copies.sync_deliveries)
        row = await asyncio.to_thread(self.copies.claim)
        if not row:
            return None
        job = await asyncio.to_thread(self.store.get, row['job_id'])
        what = f"{CHANNELS[row['channel']]['name']}용 {copies_module.OBJECT[row['kind']]}"
        unaffected = f"뭐든story {copies_module.TOPIC[row['kind']]} 영향이 없습니다."
        try:
            if digest(job["source"]) != job["source_digest"] or not self.store.allowed(job):
                raise PolicyError('Video production account or source policy changed')
            async with holding(self.copies, row, COPY_HOLD):
                await self.copy_step(row, job)
        except UncertainEffect:
            await asyncio.to_thread(self.copies.skip, row, 'external_effect_requires_reconciliation',
                                    f'{what} 만들지 못했습니다: 음성 생성 결과를 확인할 수 없어 같은 요청을 다시 보내지 않습니다. {unaffected}')
        except Exception as error:  # noqa: BLE001 - Fargate, Chromium and Runway errors arrive in many shapes
            await asyncio.to_thread(self.copies.skip, row, f'copy_failed:{type(error).__name__}: {error}',
                                    f'{what} 만들지 못했습니다({type(error).__name__}). {unaffected}')
        current = await asyncio.to_thread(self.copies.get, row['id'])
        return {'state': 'copy_' + current['state'], 'job_id': str(row['job_id'])}

    async def copy_step(self, row, job):
        if row['kind'] == 'episode':
            await self.copy_episode(row, job)
        else:
            await self.copy_shorts(row, job)

    async def copy_audio(self, job, takes, source, directory):
        """The delivered render's own takes (speech-NN.mp3 beside its files: its directory is named by them), else
        fetched again from Runway."""
        paths = []
        for index in range(len(takes)):
            kept = Path(source) / f'speech-{index:02}.mp3'
            if not kept.is_file():
                return await self.fetch_audio(job, takes, directory)
            paths.append(directory / kept.name)
            await asyncio.to_thread(shutil.copyfile, kept, paths[-1])
        return paths

    async def copy_render(self, row, copy, directory, qa, upload, local):
        """The copy's artifacts from Fargate (None while it renders), or from this worker when renders are local. After
        the last failed Fargate attempt the copy is given up: a render here would hold the next episode."""
        if self.settings.video_render_backend != 'remote':
            try:
                return await local()
            except RenderInProgress:
                await asyncio.to_thread(self.copies.wait, row, 120, 'render_in_progress', qa)
                return None
        if qa.get('render_local'):
            raise ValueError('every Fargate render attempt failed')

        async def save():
            await asyncio.to_thread(self.copies.update_qa, row, qa)

        async def wait(seconds, reason):
            await asyncio.to_thread(self.copies.wait, row, seconds, reason, qa)

        return await self.fargate(copy, directory, qa, upload, save, wait)

    async def copy_episode(self, row, job):
        """The delivered episode for another channel: the same plan, takes and pictures, the channel's opening and
        closing (its greeting recorded once and kept), its name and mark on screen, its upload copy, and the delivered
        thumbnail with its bar."""
        channel, qa = row['channel'], dict(row['qa'] or {})
        source = job['artifacts']
        verify_artifacts(source, self.settings.video_artifact_dir)
        if 'brand' not in qa:
            # The delivered episode's opening and closing in this channel's lines; none when it went out without them.
            kept = None
            if source.get('brand'):
                try:
                    kept = {}
                    for name, request in brand_requests(job, brand_lines(channel)).items():
                        path, new = await self.brand_line(job, name, request)
                        if path is None:
                            await asyncio.to_thread(self.copies.wait, row, 30, 'brand_recording', qa)
                            return
                        kept[name] = path.name
                        if new:
                            qa['brand_new'] = sorted({*qa.get('brand_new', []), name})
                except Exception as error:  # noqa: BLE001 - like the episode, the copy then goes without them
                    kept, qa['brand_skipped'] = None, f'{type(error).__name__}: {error}'[:200]
            qa['brand'] = kept
            await asyncio.to_thread(self.copies.update_qa, row, qa)
        brand = None
        if qa['brand']:
            brand = {name: Path(self.settings.video_artifact_dir) / 'brand' / file for name, file in qa['brand'].items()}
            if not all(path.is_file() for path in brand.values()):
                brand, qa['brand_skipped'] = None, 'kept lines are gone from this host'
        plan = plan_class(job).model_validate(job['plan'])
        takes = await self.takes(job, plan)
        texts = [r['text'] for _, r in takes] if (job.get('qa') or {}).get('retake') else None
        copy = {**job, 'channel': channel}
        directory = self.settings.video_artifact_dir / str(job['id']) / ('copy-' + digest(
            {'channel': channel, 'source': source['digest'], 'brand': sorted(p.name for p in (brand or {}).values()),
             'renderer': RENDERER_DIGEST})[:16])
        directory.mkdir(parents=True, exist_ok=True)

        async def upload():
            paths = await self.copy_audio(job, takes, source['directory'], directory)
            await asyncio.to_thread(self.remote().upload_inputs, copy, plan, paths, texts, directory.name, brand)

        async def local():
            paths = await self.copy_audio(job, takes, source['directory'], directory)
            return await asyncio.to_thread(self.renderer_for(job).render, copy, plan, directory, paths,
                                           **({'texts': texts} if texts else {}), **({'brand': brand} if brand else {}))

        artifacts = await self.copy_render(row, copy, directory, qa, upload, local)
        if artifacts is None:
            return
        code = str(artifacts.get('renderer') or 'unknown')
        qa['render_findings'] = [] if code == RENDERER_DIGEST else [
            f"Render image code {code[:12]} differs from the worker's {RENDERER_DIGEST[:12]}: rebuild the render image"]
        artifacts = await asyncio.to_thread(thumbs.rebrand, artifacts, Path(source['directory']) / 'thumbnail.png',
                                            thumbs.bar_label(job), channel)
        await asyncio.to_thread(self.copies.deliver, row, job, artifacts, qa)

    async def copy_shorts(self, row, job):
        """The delivered Shorts for another channel: the same cut, takes and pictures, its name and mark in the top bar
        and its upload copy."""
        channel, qa = row['channel'], dict(row['qa'] or {})
        cut = await asyncio.to_thread(self.shorts.get, job['id'])
        source = cut['artifacts']
        verify_artifacts(source, self.settings.video_artifact_dir)
        plan = ShortsPlan.model_validate(cut['plan'])
        takes = self.shorts_takes(job, plan, (cut['qa'] or {}).get('retake', ()))
        texts = [r['text'] for _, r in takes]
        copy = {**job, 'channel': channel}
        directory = self.settings.video_artifact_dir / str(job['id']) / ('copy-shorts-' + digest(
            {'channel': channel, 'source': source['digest'], 'renderer': SHORTS_RENDERER_DIGEST})[:16])
        directory.mkdir(parents=True, exist_ok=True)

        async def upload():
            paths = await self.copy_audio(job, takes, source['directory'], directory)
            await asyncio.to_thread(self.remote().upload_shorts_inputs, copy, plan, job['plan'], paths, texts,
                                    directory.name)

        async def local():
            paths = await self.copy_audio(job, takes, source['directory'], directory)
            renderer = self.shorts_renderer or ShortsRenderer(self.settings)
            return await asyncio.to_thread(renderer.render, copy, plan, job['plan'], directory, paths, None, texts)

        artifacts = await self.copy_render(row, copy, directory, qa, upload, local)
        if artifacts is None:
            return
        code = str(artifacts.get('renderer') or 'unknown')
        qa['render_findings'] = [] if code == SHORTS_RENDERER_DIGEST else [
            f"Render image code {code[:12]} differs from the worker's {SHORTS_RENDERER_DIGEST[:12]}: "
            "rebuild the render image"]
        await asyncio.to_thread(self.copies.deliver, row, job, artifacts, qa)

    async def shorts_step(self, row, job):
        steps = {'writing': self.shorts_write, 'reviewing': self.shorts_review, 'synthesizing': self.shorts_synthesize,
                 'rendering': self.shorts_render, 'inspecting': self.shorts_inspect}
        await steps[row['state']](row, job)

    async def shorts_plan(self, row):
        """The stored cut, or None after sending a cut of an older plan shape (written before a release) back to be
        written again under the current one."""
        try:
            return ShortsPlan.model_validate(row['plan'])
        except ValidationError:
            await asyncio.to_thread(self.shorts.save, row, 'writing', qa={**(row['qa'] or {}), 'older_shape': True})
            return None

    async def shorts_write(self, row, job):
        """One written version per tick, revised from the last one with its findings and the open review concerns; a
        version that passes the checks goes to the review. After the last attempt the version with the fewest findings
        is reviewed and produced anyway, its findings in the thread (owner, 10/20 PM). Beside its episode in production
        the turn is handed over at once; one the runtime refuses ran nowhere and is asked again as a new request."""
        beside, job = job['state'] in SHORTS_SCRIPTED, cut_basis(row, job)
        qa = dict(row['qa'] or {})
        issues = lineup(job['source'], job['plan'])
        if not issues:  # a briefing with no numbered issue (a fact list): nothing to summarise, no turn is spent
            await asyncio.to_thread(self.shorts.skip, row, 'too_few_issues',
                                    '쇼츠는 브리핑에 번호 붙은 이슈가 없어 만들지 않았습니다.')
            return
        attempts = qa.setdefault('attempts', [])
        if qa.pop('recheck', False):
            # Given up on older checks: the versions already written are checked again, latest first (it carries
            # the most fixes), without a new turn.
            for number, attempt in reversed(list(enumerate(attempts, 1))):
                receipt = await asyncio.to_thread(self.store.effect_receipt, job, f'shorts-{number}', 'completed')
                if attempt['outcome'] != 'check_failed' or not receipt:
                    continue
                try:
                    plan, dropped = settle(ShortsPlan.model_validate(receipt['output']), job['source'])
                except ValidationError:  # written in an older plan shape: nothing to check it against
                    attempt['recheck'] = {'checks': SHORTS_CHECKS, 'findings': ['older plan shape']}
                    continue
                attempt['recheck'] = {'checks': SHORTS_CHECKS,
                                      'findings': shorts_violations(plan, job['source'], job['plan'], issues),
                                      **({'dropped': dropped} if dropped else {})}
                if not attempt['recheck']['findings']:
                    await asyncio.to_thread(self.shorts.save, row, 'reviewing', plan=plan.model_dump(mode='json'), qa=qa)
                    return
            # Nothing written passes (or nothing was written: 10/20 PM, every turn rejected by the old worker during
            # the release): the cut goes on writing under the rules below.
        if sum(a['outcome'] not in SHORTS_UNWRITTEN for a in attempts) >= SHORTS_ATTEMPTS:
            best = await asyncio.to_thread(self.shorts_fallback, job, attempts, issues)
            if best:
                plan, found, number = best
                qa.update(shipped_with_findings=found, shipped_attempt=number)
                await asyncio.to_thread(self.shorts.save, row, 'reviewing', plan=plan.model_dump(mode='json'), qa=qa)
                return
            if not qa.pop('retry_waited', False):
                qa['retry_waited'] = True
                await asyncio.to_thread(self.shorts.save, row, 'writing', qa=qa)
                await asyncio.to_thread(self.shorts.wait, row, SHORTS_RETRY, 'no_valid_version')
                return
        last = next((a.get('findings', []) for a in reversed(attempts) if a['outcome'] != 'lane_refused'), [])
        feedback = [*last[:30], *qa.get('review_concerns', [])]
        # The cut takes the shorts lessons frozen with its episode's job; the episode prompt never sees them.
        options = dict(concerns=(job.get('qa') or {}).get('review_findings', []),
                       feedback='\n'.join(f'- {f}' for f in feedback),
                       lessons=[x for x in job['policy'].get('lessons', ()) if x.get('scope') == 'shorts'],
                       outlook=(job['policy'].get('craft') or 0) >= 2)
        previous = await asyncio.to_thread(self.shorts_previous, job, attempts)
        prompt = shorts_prompt(job['source'], job['plan'], issues, previous=previous, **options)
        if len(prompt) > PROMPT_LIMIT:
            prompt = shorts_prompt(job['source'], job['plan'], issues, **options)
        try:
            # Written at the episode script's effort (owner, 2026-10-26: Shorts at the episode's level).
            plan = await self.model(job, f'shorts-{len(attempts) + 1}', prompt, ShortsPlan, contract='video_shorts_v1',
                                    beside=beside)
        except ProviderFault as error:
            if not (beside and error.code == 'busy'):
                raise
            attempts.append({'outcome': 'lane_refused'})
            await asyncio.to_thread(self.shorts.save, row, 'writing', qa=qa)
            await asyncio.to_thread(self.shorts.wait, row, refused_wait(error), 'lane_busy')
            return
        except ModelRejected as error:
            # A lost turn (uncertain, timeout) wrote nothing; like a rejected one, the next attempt is a new request.
            attempts.append({'outcome': error.code if error.code in RUNTIME_OUTCOMES else 'rejected', 'code': error.code,
                             'findings': [str(error.detail)[:300]]})
            await asyncio.to_thread(self.shorts.save, row, 'writing', qa=qa)
            if error.code in RUNTIME_OUTCOMES:  # not counted above: paced like the episode's lost turns
                lost = sum(a['outcome'] in RUNTIME_OUTCOMES for a in attempts)
                await asyncio.to_thread(self.shorts.wait, row, min(180, 30 * lost), 'model_retry')
            return
        plan, dropped = settle(plan, job['source'])
        found = shorts_violations(plan, job['source'], job['plan'], issues)
        attempts.append({'outcome': 'check_failed' if found else 'passed', 'findings': found,
                         **({'dropped': dropped} if dropped else {})})
        if found:
            await asyncio.to_thread(self.shorts.save, row, 'writing', qa=qa)
        else:
            await asyncio.to_thread(self.shorts.save, row, 'reviewing', plan=plan.model_dump(mode='json'), qa=qa)

    async def shorts_review(self, row, job):
        """The independent editor (owner, 2026-10-26: "본편수준으로 점검"; shorts_effort): concerns are fixed by another
        version, up to SHORTS_REVIEW_ROUNDS reviews; what is left travels with the files. Beside its episode, handed over
        at once like the writing."""
        plan = await self.shorts_plan(row)
        if plan is None:
            return
        beside, job = job['state'] in SHORTS_SCRIPTED, cut_basis(row, job)
        qa = dict(row['qa'] or {})
        rounds = qa.setdefault('review_rounds', [])
        key = f'shorts-review-{len(rounds) + 1}'
        policy = job['policy']
        prompt = shorts_review.review_prompt(job['source'], job['plan'], lineup(job['source'], job['plan']), plan,
                                             (job.get('qa') or {}).get('review_findings', []), estimated_seconds(plan))
        try:
            review = await self.model(job, key, prompt, VideoReview, contract='video_review_v1',
                                      effort=shorts_effort(policy), beside=beside)
            concerns = list(review.concerns) + [f'{name} check failed' for name in REVIEW_CHECKS if not getattr(review, name)]
        except ProviderFault as error:
            if not (beside and error.code == 'busy'):
                raise
            rounds.append({'key': key, 'passed': False, 'outcome': 'lane_refused', 'concerns': []})
            await asyncio.to_thread(self.shorts.save, row, 'reviewing', qa=qa)
            await asyncio.to_thread(self.shorts.wait, row, refused_wait(error), 'lane_busy')
            return
        except ModelRejected as rejected:
            lost = sum(r.get('outcome') in RUNTIME_OUTCOMES for r in rounds)
            if rejected.code in RUNTIME_OUTCOMES and lost < SHORTS_REVIEW_RUNTIME_RETRIES:
                # The runtime lost the review turn: the same cut is reviewed again, nothing is rewritten.
                rounds.append({'key': key, 'passed': False, 'outcome': rejected.code, 'concerns': []})
                await asyncio.to_thread(self.shorts.save, row, 'reviewing', qa=qa)
                await asyncio.to_thread(self.shorts.wait, row, min(180, 30 * (lost + 1)), 'model_retry')
                return
            concerns = [f'Review output contract: {rejected.detail or rejected.code}']
        rounds.append({'key': key, 'passed': not concerns, 'concerns': concerns[:20]})
        reviewed = sum(r.get('outcome') not in SHORTS_UNWRITTEN for r in rounds)
        written = sum(a['outcome'] not in SHORTS_UNWRITTEN for a in qa.get('attempts', []))
        if concerns and reviewed < SHORTS_REVIEW_ROUNDS and written < SHORTS_ATTEMPTS:
            qa['review_concerns'] = concerns
            await asyncio.to_thread(self.shorts.save, row, 'writing', qa=qa)
            return
        qa.pop('review_concerns', None)
        qa['review_findings'] = concerns
        await asyncio.to_thread(self.shorts.save, row, 'synthesizing', qa=qa)

    async def shorts_synthesize(self, row, job):
        plan = await self.shorts_plan(row)
        if plan is None or await self.shorts_recheck(row, job, plan):
            return
        takes = self.shorts_takes(job, plan, (row['qa'] or {}).get('retake', ()))
        pending = [(k, r) for k, r in takes if not await asyncio.to_thread(self.store.effect_receipt, job, k, 'completed')]
        cost = sum(speech_credits(r['text']) for _, r in pending)
        if pending and not await asyncio.to_thread(self.store.budget_available, job, cost, SHORTS_CREDIT_RESERVE):
            await asyncio.to_thread(self.shorts.skip, row, 'credit_reserve',
                                    '쇼츠는 다음 회차들의 음성 크레딧을 남기기 위해 만들지 않았습니다.')
            return
        if pending:
            account = await self.speech.account(job['policy']['workspace_id'])
            if cost > account['credits']['total']:
                await asyncio.to_thread(self.shorts.skip, row, 'runway_balance', '쇼츠는 음성 크레딧이 부족해 만들지 않았습니다.')
                return
            key, request = pending[0]  # one take per tick, its task ID kept before polling
            await self.effect(job, key, request, 'speech', lambda: self.speech.submit(**request),
                              cost=speech_credits(request['text']))
            await asyncio.to_thread(self.shorts.save, row, 'synthesizing')
            return
        await asyncio.to_thread(self.shorts.save, row, 'rendering')

    async def shorts_recheck(self, row, job, plan):
        """A cut written beside its episode meets the episode as it is before any voice (delivered, or still in
        production for a morning cut that goes first): it is written against that one from now on, and a rule the
        episode's edits broke (a number taken off its screens) sends it back to be written again with that finding.
        True when this step saved."""
        qa = dict(row['qa'] or {})
        frozen = qa.get('episode')
        if not frozen or digest(frozen['plan']) == digest(job['plan']):
            return False
        found = shorts_violations(plan, job['source'], job['plan'], lineup(job['source'], job['plan']))
        new = [f for f in found if f not in qa.get('shipped_with_findings', [])]
        qa['episode'] = {'plan': job['plan'], 'concerns': (job.get('qa') or {}).get('review_findings', [])}
        if new:
            qa['review_concerns'] = [f'Against the delivered episode: {f}' for f in new]
        await asyncio.to_thread(self.shorts.save, row, 'writing' if new else 'synthesizing', qa=qa)
        return True

    async def shorts_render(self, row, job):
        plan = await self.shorts_plan(row)
        # A morning cut renders beside its episode (shorts_store.FIRST): it meets the episode's latest edits first.
        if plan is None or await self.shorts_recheck(row, job, plan):
            return
        takes = self.shorts_takes(job, plan, (row['qa'] or {}).get('retake', ()))
        # A cut voiced before a release changed its fixed lines (10/21: the read list, the mail invitation) voices
        # the new ones first.
        if not all([await asyncio.to_thread(self.store.effect_receipt, job, k, 'completed') for k, _ in takes]):
            await asyncio.to_thread(self.shorts.save, row, 'synthesizing')
            return
        # A cut begun beside its episode renders against the episode it was checked with: an edited episode is a new
        # render, never the inputs a task already holds for the old one.
        basis = {'episode': digest(job['plan'])} if (row['qa'] or {}).get('episode') else {}
        directory = self.settings.video_artifact_dir / str(job['id']) / ('shorts-' + digest(
            {'plan': row['plan'], 'takes': [k for k, _ in takes], **basis})[:16])
        directory.mkdir(parents=True, exist_ok=True)
        qa = dict(row['qa'] or {})
        if job['state'] in SHORTS_SCRIPTED and (self.settings.video_render_backend != 'remote' or qa.get('render_local')):
            # A render on this worker would hold the episode in production for many minutes: the episode goes first.
            await asyncio.to_thread(self.shorts.wait, row, 120, 'episode_first')
            return
        if self.settings.video_render_backend == 'remote' and not qa.get('render_local'):
            artifacts = await self.shorts_render_remote(row, job, plan, takes, directory, [r['text'] for _, r in takes], qa)
            if artifacts is not None:
                await asyncio.to_thread(self.shorts.save, row, 'inspecting', artifacts=artifacts, qa=qa)
            return
        paths = await self.fetch_audio(job, takes, directory)
        try:
            renderer = self.shorts_renderer or ShortsRenderer(self.settings)
            artifacts = await asyncio.to_thread(renderer.render, job, plan, job['plan'], directory, paths,
                                                lambda: self.shorts.superseded(job['id']), [r['text'] for _, r in takes])
        except RenderInProgress:
            await asyncio.to_thread(self.shorts.wait, row, 120, 'render_in_progress')
            return
        await asyncio.to_thread(self.shorts.save, row, 'inspecting', artifacts=artifacts)

    async def shorts_inspect(self, row, job):
        """The final editor (shorts_effort) looks at the rendered frames and the speech-to-text findings, like the
        episode's (inspect_video): screen text is fixed without touching what is said, misread scenes are voiced again
        in Korean number words, up to SHORTS_INSPECT_ROUNDS looks; after the last the files go out with what is left."""
        plan = await self.shorts_plan(row)
        if plan is None:
            return
        qa, artifacts, policy = dict(row['qa'] or {}), row['artifacts'], job['policy']
        # A morning cut inspected beside its episode in production (shorts_store.FIRST) is handed over at once, and its
        # fix is written against the episode it was checked with (cut_basis), so a turn asked again is identical.
        beside, basis = job['state'] in SHORTS_SCRIPTED, cut_basis(row, job)
        rounds = qa.setdefault('inspections', [])
        directory = verify_artifacts(artifacts, self.settings.video_artifact_dir)
        review = artifacts.get('review') or {}
        frames = [f for f in review.get('frames', []) if (directory / f['file']).is_file()]
        heard = review.get('audio') or {}
        refused = qa.get('look_refused', 0)
        key = f'shorts-visual-{len(rounds) + 1}' + (f'-r{refused}' if refused else '')
        issues, visual = [], None
        if frames:
            attachments = [ProviderAttachment(name=f"frame-{n:02}" + Path(f['file']).suffix,
                                              media_type='image/png' if f['file'].endswith('.png') else 'image/jpeg',
                                              data=base64.b64encode((directory / f['file']).read_bytes()).decode())
                           for n, f in enumerate(frames, 1)]
            prompt = shorts_review.visual_prompt(job['source'], plan, [(f['scene'], f'image {n}') for n, f in enumerate(frames, 1)],
                                                 heard)
            try:
                visual = await self.model(job, key, prompt, VisualReview, 'video_visual_review_v1', attachments,
                                          effort=shorts_effort(policy), beside=beside)
                issues = [i.model_dump() for i in visual.issues]
            except ProviderFault as error:
                if not (beside and error.code == 'busy'):
                    raise
                # Nothing ran: the look is asked again as a new request.
                qa['look_refused'] = refused + 1
                await asyncio.to_thread(self.shorts.save, row, 'inspecting', qa=qa)
                await asyncio.to_thread(self.shorts.wait, row, refused_wait(error), 'lane_busy')
                return
            except ModelRejected as rejected:
                issues = [{'scene': 'opener', 'kind': 'other', 'detail': f'Visual review unavailable: {rejected.detail}',
                           'fix': 'none'}]
        retake = {i['scene'] for i in issues if i['kind'] == 'audio_text'} | (set(heard) if visual is None else set())
        retake -= set(qa.get('retake', []))  # a scene already voiced again in number words is not voiced a third time
        screen = [i for i in issues if i['kind'] != 'audio_text' and i['fix'] != 'none']
        rounds.append({'key': key, 'issues': issues, 'heard': heard, 'findings': artifacts.get('findings', [])})
        if (screen or retake) and len(rounds) < SHORTS_INSPECT_ROUNDS:
            fixed = plan
            if screen:
                episode = basis['plan']
                found = lineup(job['source'], episode)
                try:
                    patch = await self.model(job, f'shorts-fix-{len(rounds)}', shorts_review.fix_prompt(
                        job['source'], episode, found, plan, screen), ShortsPlan, contract='video_shorts_v1',
                                             beside=beside)
                    candidate, _ = settle(shorts_review.keep_spoken(plan, patch), job['source'])
                    # A fix that breaks a rule the cut kept is not taken: the screen stays as it was.
                    if fix_adds_findings(shorts_violations(plan, job['source'], episode, found),
                                         shorts_violations(candidate, job['source'], episode, found)):
                        rounds[-1]['fix_reverted'] = True
                    else:
                        fixed = candidate
                except ProviderFault as error:
                    if not (beside and error.code == 'busy'):
                        raise
                    rounds[-1]['fix_error'] = 'The runtime refused the fix beside the episode; the screen stays as it was.'
                except (ModelRejected, ValueError) as error:
                    rounds[-1]['fix_error'] = str(getattr(error, 'detail', error))[:500]
            qa['retake'] = sorted(set(qa.get('retake', [])) | retake)
            if fixed.model_dump(mode='json') != plan.model_dump(mode='json') or retake:
                qa['inspection_findings'] = []
                await asyncio.to_thread(self.shorts.save, row, 'synthesizing' if retake else 'rendering',
                                        plan=fixed.model_dump(mode='json'), qa=qa)
                return
        qa['inspection_findings'] = list(qa.get('render_findings', [])) + [f"{i['scene']}: {i['detail']}" for i in issues] + (
            [f'{scene}: speech-to-text mismatch' for scene in heard] if visual is None else [])
        await asyncio.to_thread(self.shorts.save, row, 'inspecting', qa=qa)
        if beside:
            # The episode may have been edited during the look: the cut goes out only against its latest version.
            row = await asyncio.to_thread(self.shorts.get, row['job_id'])
            job = await asyncio.to_thread(self.store.get, row['job_id'])
            if await self.shorts_recheck(row, job, plan):
                return
        await asyncio.to_thread(self.shorts.deliver, {**row, 'qa': qa}, job, artifacts)

    def shorts_fallback(self, job, attempts, issues):
        """(plan, findings, attempt number) of the written version with the fewest findings under the current checks, the
        latest on a tie; None when no attempt holds a version of the current plan shape."""
        best = None
        for number, attempt in enumerate(attempts, 1):
            receipt = self.store.effect_receipt(job, f'shorts-{number}', 'completed') if attempt['outcome'] == 'check_failed' else None
            if not receipt:
                continue
            try:
                plan, _ = settle(ShortsPlan.model_validate(receipt['output']), job['source'])
            except ValidationError:
                continue
            found = shorts_violations(plan, job['source'], job['plan'], issues)
            if best is None or len(found) <= len(best[1]):
                best = (plan, found, number)
        return best

    def shorts_previous(self, job, attempts):
        """The last version written (a lost or rejected turn wrote none) as JSON with sorted keys, so a re-asked turn
        sends the identical request; None before the first or for a version of an older plan shape."""
        for number in range(len(attempts), 0, -1):
            if attempts[number - 1]['outcome'] not in {'passed', 'check_failed'}:
                continue
            receipt = self.store.effect_receipt(job, f'shorts-{number}', 'completed')
            try:
                plan = ShortsPlan.model_validate(receipt['output']) if receipt else None
            except ValidationError:
                return None
            return json.loads(json.dumps(plan.model_dump(mode='json'), sort_keys=True)) if plan else None
        return None

    def shorts_takes(self, job, plan, retake=()):
        """(effect key, Runway request) per Shorts take, keyed apart from the episode's takes: the hook then the date,
        the issue count, each issue, then the answer, the signals and the closing tail. A scene in retake (misread, the
        final editor said) is voiced in Korean number words."""
        lines = [('opener', opener_line(date_line(job), plan.hook.narration)), ('agenda', agenda_line(len(plan.issues))),
                 *((i.id, i.narration) for i in plan.issues), ('outro', outro_line(plan.close))]
        texts = [korean_numbers(text) if scene in retake else spoken(text) for scene, text in lines]
        return [(f"shorts-speech-{i}-{digest(text)[:12]}",
                 {"text": text, **voice(job), "model": job["policy"]["speech_model"]})
                for i, text in enumerate(texts)]

    def last_version(self, job, attempts):
        """The last version the model wrote (a lost runtime turn wrote none), as it was checked, with sorted keys so a
        re-asked turn sends the identical request; None before the first."""
        written = [a for a in attempts if a['outcome'] in {'passed', 'check_failed'}]
        if not written:
            return None
        output = self.store.effect_receipt(job, written[-1]['key'], 'completed')['output']
        plan = proposal(job, plan_class(job).model_validate(output))
        return json.loads(json.dumps(plan.model_dump(mode='json'), sort_keys=True))

    async def write_plan(self, job):
        """One attempt per tick. A motion script that failed a check or a review is revised from its last version with
        the findings and the open review concerns; after the last attempt the version with the fewest findings is
        produced anyway and its remaining findings travel with the files."""
        qa = dict(job.get('qa') or {})
        if qa.get('revision') and job.get('plan') and template(job) == 'motion-v2':
            return await self.revise_plan(job, qa)
        attempts = list(qa.get('plan_attempts', []))
        number = len(attempts) + 1
        key = attempt_key('plan', number)
        feedback = qa.get('feedback', job['feedback'])
        library = None
        if template(job) == 'motion-v2':
            # Kept as ordered pairs: JSONB reorders object keys, and the shelf order is part of the frozen prompt.
            library = dict(qa['library']) if qa.get('library_key') == key else None
            if library is None:
                # Images shown (thumbnail or scene) in the last 7 days are not offered again. Frozen per attempt, so
                # asking claude-runtime again for a still-running turn sends the identical request.
                usage = await asyncio.to_thread(self.store.asset_usage)
                library = fresh_library(MotionRenderer(self.settings).library, usage, store_module.utcnow())
                qa['library'], qa['library_key'] = [[k, v] for k, v in library.items()], key
                # Story pictures are offered only while the image runtime is configured; frozen with the shelf.
                qa['illustrations_offered'] = bool(self.settings.video_image_runtime_url)
                if 'recent_thumbnails' not in qa:  # frozen once, so every attempt and re-ask sends the same list
                    qa['recent_thumbnails'] = await asyncio.to_thread(self.store.thumbnail_history, job)
                if 'recent_hooks' not in qa and (job['policy'].get('craft') or 0) >= 3:  # frozen once, likewise
                    qa['recent_hooks'] = await asyncio.to_thread(self.store.recent_hooks, job)
                await asyncio.to_thread(self.store.update_qa, job, qa)
            illustrations = qa.get('illustrations_offered', False)
            # shorts lessons belong to the cut (shorts_step): left out, an older job's prompt stays byte-identical.
            lessons = [x for x in job['policy'].get('lessons', ()) if x.get('scope') != 'shorts']
            recent = qa.get('recent_thumbnails') or []
            previous = await asyncio.to_thread(self.last_version, job, attempts)
            hooks = qa.get('recent_hooks') or ()
            prompt = with_craft(episode_prompt(job['source'], feedback, library, illustrations=illustrations,
                                               lessons=lessons, previous=previous, recent_thumbnails=recent),
                                job['policy'], hooks)
            if len(prompt) > PROMPT_LIMIT:
                prompt = with_craft(episode_prompt(job['source'], feedback, library, illustrations=illustrations,
                                                   lessons=lessons, recent_thumbnails=recent), job['policy'], hooks)
            contract = 'video_episode_v1'
        else:
            prompt, contract = production_prompt(job['source'], feedback), None
        try:
            plan = proposal(job, await self.model(job, key, prompt, plan_class(job), contract))
            findings = plan_findings(job, plan, library, photos=qa.get('illustrations_offered', False),
                                     recent=qa.get('recent_thumbnails') or [])
            if template(job) == 'motion-v2':
                # Every briefing issue gets an issue scene, so the Shorts can carry the same issues (owner, 2026-10-26).
                findings += coverage_findings(job['source'], plan.model_dump(mode='json'))
            attempts.append({'key': key, 'outcome': 'check_failed' if findings else 'passed', 'findings': findings[:30]})
        except ModelRejected as rejected:
            plan, findings = None, [f'Output contract: {rejected.detail}' if rejected.detail else f'Model {rejected.code}']
            attempts.append({'key': key, 'outcome': rejected.code, 'findings': findings})
        qa['plan_attempts'] = attempts
        if plan is not None and not findings:
            qa['plan_findings'] = []
            await asyncio.to_thread(self.store.save, job, 'reviewing', plan=plan.model_dump(mode='json'), qa=qa)
            return
        lost = sum(a['outcome'] in RUNTIME_OUTCOMES for a in attempts)
        if written_attempts(qa) < PLAN_ATTEMPTS and lost < PLAN_RUNTIME_RETRIES:
            if attempts[-1]['outcome'] in RUNTIME_OUTCOMES:
                # Same feedback as the lost turn; only the request is new.
                await asyncio.to_thread(self.store.save, job, 'queued', qa=qa)
                await asyncio.to_thread(self.store.wait, job, min(180, 30 * lost), 'model_retry')
                return
            qa['feedback'] = repair_feedback(job['feedback'], findings + open_concerns(qa))
            await asyncio.to_thread(self.store.save, job, 'queued', qa=qa)
            return
        usable = [a for a in attempts if a['outcome'] in {'passed', 'check_failed'}]
        if not usable:
            raise VideoFailure('plan_contract_failed')
        best = min(usable, key=lambda a: len(a['findings']))
        plan = proposal(job, plan_class(job).model_validate((await asyncio.to_thread(self.store.effect_receipt, job,
                                                                                     best['key'], 'completed'))['output']))
        qa['plan_findings'] = best['findings']
        await asyncio.to_thread(self.store.save, job, 'reviewing', plan=plan.model_dump(mode='json'), qa=qa)

    async def revise_plan(self, job, qa):
        """The reviewer's concerns fixed in place (ScriptFix): only the scenes they name change, the version goes back to
        the reviewer. A revision that fails the checks or cannot be applied leaves the concerns to a full rewrite
        (write_plan), as before 11/06."""
        attempts = list(qa.get('plan_attempts', []))
        key = attempt_key('revise', sum(a['key'].startswith('revise') for a in attempts) + 1)
        concerns = list(qa['revision'])
        plan = plan_class(job).model_validate(job['plan'])
        library = dict(qa['library']) if 'library' in qa else None
        prompt = with_craft(script_fix_prompt(job['source'], plan, concerns), job['policy'])
        revised, findings = None, []
        if len(prompt) > PROMPT_LIMIT:
            findings = ['The revision request exceeds the prompt limit']
        else:
            try:
                fix = await self.model(job, key, prompt, ScriptFix, 'video_script_fix_v1')
            except ModelRejected as rejected:
                lost = sum(a['outcome'] in RUNTIME_OUTCOMES for a in attempts)
                if rejected.code in RUNTIME_OUTCOMES and lost < PLAN_RUNTIME_RETRIES:
                    # The runtime lost the turn: the same revision is asked again as a new request after a pause.
                    qa['plan_attempts'] = attempts + [{'key': key, 'outcome': rejected.code, 'findings': []}]
                    await asyncio.to_thread(self.store.save, job, 'queued', qa=qa)
                    await asyncio.to_thread(self.store.wait, job, min(180, 30 * (lost + 1)), 'model_retry')
                    return
                findings = [f'Output contract: {rejected.detail}' if rejected.detail else f'Model {rejected.code}']
            else:
                try:
                    reverted = []
                    revised = proposal(job, apply_script_fix(plan, fix, library, reverted))
                    if revised.model_dump(mode='json') == plan.model_dump(mode='json'):
                        # A concern it cannot express (a new or reordered scene) comes back as no change at all.
                        findings = ['The revision changed nothing']
                    else:
                        findings = plan_findings(job, revised, library, photos=qa.get('illustrations_offered', False),
                                                 recent=qa.get('recent_thumbnails') or [])
                        findings += coverage_findings(job['source'], revised.model_dump(mode='json'))
                        findings += [f'Scene {scene}: image outside the library' for scene in reverted]
                except ValueError as error:
                    findings = [str(error)[:300]]
        outcome = 'revised' if revised is not None and not findings else 'revise_failed'
        qa['plan_attempts'] = attempts + [{'key': key, 'outcome': outcome, 'findings': findings[:30]}]
        qa.pop('revision')
        if outcome == 'revised':
            qa['plan_findings'] = []
            await asyncio.to_thread(self.store.save, job, 'reviewing', plan=revised.model_dump(mode='json'), qa=qa)
            return
        # qa['feedback'] already carries the concerns (review_plan): the next tick rewrites from the last full version.
        await asyncio.to_thread(self.store.save, job, 'queued', qa=qa)

    async def review_plan(self, job):
        """The reviewer's concerns are fixed by another script version; production continues either way."""
        qa = dict(job.get('qa') or {})
        rounds = list(qa.get('review_rounds', []))
        key = attempt_key('review', len(rounds) + 1)
        plan = plan_class(job).model_validate(job['plan'])
        try:
            review = await self.model(job, key, review_prompt(job['source'], plan)
                                      + craft_review(job['policy'], plan, qa.get('recent_hooks') or ()), VideoReview)
            concerns = list(review.concerns) + [f'{name} check failed' for name in REVIEW_CHECKS if not getattr(review, name)]
        except ModelRejected as rejected:
            lost = sum(r.get('outcome') in RUNTIME_OUTCOMES for r in rounds)
            if rejected.code in RUNTIME_OUTCOMES and lost < REVIEW_RUNTIME_RETRIES:
                # The runtime lost the review turn: the same script is reviewed again, nothing is rewritten.
                rounds.append({'key': key, 'passed': False, 'outcome': rejected.code, 'concerns': []})
                qa['review_rounds'] = rounds
                await asyncio.to_thread(self.store.save, job, 'reviewing', qa=qa)
                await asyncio.to_thread(self.store.wait, job, min(180, 30 * (lost + 1)), 'model_retry')
                return
            review, concerns = None, [f'Review output contract: {rejected.detail or rejected.code}']
        rounds.append({'key': key, 'passed': not concerns, 'concerns': concerns[:20]})
        qa['review_rounds'] = rounds
        reviewed = sum(r.get('outcome') not in RUNTIME_OUTCOMES for r in rounds)
        if concerns and reviewed < REVIEW_ROUNDS and written_attempts(qa) < PLAN_ATTEMPTS:
            qa['feedback'] = repair_feedback(job['feedback'], qa.get('plan_findings', []) + concerns)
            if template(job) == 'motion-v2' and review is not None:
                qa['revision'] = concerns  # revise_plan first; the feedback is for a rewrite if the revision fails
            await asyncio.to_thread(self.store.save, job, 'queued', qa=qa)
            return
        qa['review_findings'] = concerns
        await asyncio.to_thread(self.store.save, job, 'synthesizing',
                                review=review.model_dump(mode='json') if review else None, qa=qa)

    async def takes(self, job, plan):
        """(effect key, Runway request) per scene. A scene flagged as misread is re-recorded in Korean number words."""
        retake = set((job.get('qa') or {}).get('retake', []))
        result = []
        for index, scene in enumerate(plan.scenes):
            text = korean_numbers(scene.narration) if getattr(scene, 'id', None) in retake else spoken(scene.narration)
            request = {"text": text, **voice(job), "model": job["policy"]["speech_model"]}
            result.append((await asyncio.to_thread(self.store.take_key, job, index, request), request))
        return result

    async def record_brand(self, job):
        """Records a missing fixed line (one per tick, like a scene) and freezes the lines this episode renders with
        (qa['brand']); True once settled. Anything that stops them leaves this episode without them: it never waits.
        Their receipts are kind 'brand' and shared by every episode, so an uncertain recording is never sent again by a
        later episode and never makes the episode itself uncertain."""
        qa = dict(job.get('qa') or {})
        if 'brand' in qa:
            return True
        try:
            for name, request in brand_requests(job).items():
                path, new = await self.brand_line(job, name, request)
                if path is None:
                    await asyncio.to_thread(self.store.update_qa, job, qa)  # a line kept on an earlier tick
                    await asyncio.to_thread(self.store.save, job, 'synthesizing')
                    return False
                if new:
                    qa['brand_new'] = sorted({*qa.get('brand_new', []), name})
            qa['brand'] = {name: brand_file(self.settings, name, request).name
                           for name, request in brand_requests(job).items()}
        except Exception as error:  # noqa: BLE001 - Runway errors arrive as exception groups; none may hold the episode
            qa['brand'], qa['brand_skipped'] = None, f'{type(error).__name__}: {error}'[:200]
        await asyncio.to_thread(self.store.update_qa, job, qa)
        return True

    async def brand_line(self, job, name, request):
        """One fixed line's kept file, recording it when missing (receipts of kind 'brand', shared by every episode and
        copy): (path, True when kept just now), or (None, False) right after its recording was asked for (the caller
        comes back on a later tick). Raises BrandUnavailable when the line cannot be had."""
        path = brand_file(self.settings, name, request)
        if path.is_file():
            if not 0.5 <= float(probe(path, self.settings)['format']['duration']) <= 15:
                raise BrandUnavailable(f'kept {name} line is not usable speech: raise BRAND_TAKE')
            return path, False
        key = 'speech-brand-' + brand_name(name, request)
        kept = await asyncio.to_thread(self.store.brand_receipt, key)
        if kept and kept['state'] != 'completed':
            raise BrandUnavailable(f'earlier recording {kept["state"]}: reconcile {kept["id"]}')
        if kept is None:
            await self.effect(job, key, request, 'brand', lambda: self.speech.submit(**request),
                              cost=speech_credits(request['text']))
            return None, False
        url = await self.speech.completed(kept['receipt']['taskId'])
        path.parent.mkdir(parents=True, exist_ok=True)
        partial = path.with_suffix('.partial.mp3')
        await asyncio.to_thread(download_audio, url, partial)
        if not 0.5 <= float(probe(partial, self.settings)['format']['duration']) <= 15:
            partial.unlink(missing_ok=True)
            raise BrandUnavailable(f'recorded {name} line is not usable speech')
        partial.replace(path)
        return path, True

    def brand_audio(self, job):
        """{'sting': file, 'endcard': file} this episode was frozen with, while the kept files exist; else None."""
        names = (job.get('qa') or {}).get('brand') if template(job) == 'motion-v2' else None
        if not names:
            return None
        paths = {name: Path(self.settings.video_artifact_dir) / 'brand' / file for name, file in names.items()}
        return paths if all(p.is_file() for p in paths.values()) else None

    async def fetch_audio(self, job, takes, directory):
        """The takes' audio in order. Every take Runway answered as failed is found in one pass and kept aside
        (store.fail_speech), then SpeechFailed sends the episode or the cut back to its voice step to ask for them
        again; VideoFailure once a take failed store.SPEECH_TRIES times."""
        paths, failed = [], []
        for index, (key, _request) in enumerate(takes):
            receipt = await asyncio.to_thread(self.store.effect_receipt, job, key, 'completed')
            if not receipt:
                raise ValueError("Missing narration receipt")
            try:
                url = await self.speech.completed(receipt["taskId"])
            except SpeechFailed as error:
                failed.append((key, error))
                continue
            path = directory / f"speech-{index:02}.mp3"
            if not failed:
                await asyncio.to_thread(download_audio, url, path)
            paths.append(path)
        for key, error in failed:
            if not await asyncio.to_thread(self.store.fail_speech, job, key, error.detail):
                raise VideoFailure('runway_speech_failed')
        if failed:
            raise failed[0][1]
        return paths

    def remote(self):
        if self._remote is None:
            from .remote import RemoteRender

            self._remote = RemoteRender(self.settings)
        return self._remote

    async def render_remote(self, job, plan, takes, directory, texts, qa, brand=None):
        """One Fargate task per attempt, asked again on later ticks like a model turn. Spot reclaims resume from the
        scenes already in S3; after the last attempt the episode renders here (it is always produced)."""

        async def upload():
            paths = await self.fetch_audio(job, takes, directory)
            await asyncio.to_thread(self.remote().upload_inputs, job, plan, paths, texts, directory.name, brand)

        async def save():
            await asyncio.to_thread(self.store.update_qa, job, qa)

        async def wait(seconds, reason):
            await save()
            await asyncio.to_thread(self.store.wait, job, seconds, reason)

        artifacts = await self.fargate(job, directory, qa, upload, save, wait)
        if artifacts is not None:
            code = str(artifacts.get('renderer') or 'unknown')
            qa['render_findings'] = [] if code == RENDERER_DIGEST else [
                f"Render image code {code[:12]} differs from the worker's {RENDERER_DIGEST[:12]}: rebuild the render image"]
        return artifacts

    async def shorts_render_remote(self, row, job, plan, takes, directory, texts, qa):
        """The cut on Fargate (owner, 2026-11-05: on the worker it took 13 minutes a render), like the episode: a task
        per attempt watched on later ticks, the cut rendered here after the last. A newer episode stops it."""

        async def upload():
            paths = await self.fetch_audio(job, takes, directory)
            await asyncio.to_thread(self.remote().upload_shorts_inputs, job, plan, job['plan'], paths, texts,
                                    directory.name)

        async def save():
            await asyncio.to_thread(self.shorts.save, row, 'rendering', qa=qa)

        async def wait(seconds, reason):
            await save()
            await asyncio.to_thread(self.shorts.wait, row, seconds, reason)

        if await asyncio.to_thread(self.shorts.superseded, job['id']):
            current = next((a for a in (qa.get('render') or {}).get('attempts', []) if 'outcome' not in a), None)
            if current and current.get('task'):
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(self.remote().stop, current['task'], 'superseded by the next episode')
            raise ShortsSuperseded()
        artifacts = await self.fargate(job, directory, qa, upload, save, wait)
        if artifacts is not None:
            code = str(artifacts.get('renderer') or 'unknown')
            qa['render_findings'] = [] if code == SHORTS_RENDERER_DIGEST else [
                f"Render image code {code[:12]} differs from the worker's {SHORTS_RENDERER_DIGEST[:12]}: "
                "rebuild the render image"]
        return artifacts

    async def fargate(self, job, directory, qa, upload, save, wait):
        """The attempts of one render key in qa['render']: the artifacts once a task delivered them, else None (asked
        again later, or qa['render_local'] after the last attempt). upload() freezes the inputs once; save() and
        wait(seconds, reason) keep qa with the episode or the cut.

        The attempt is recorded before RunTask, so a launch whose answer was lost is asked again with the same client
        token (ECS starts at most one task per token) instead of being replayed as a new paid task."""
        from .remote import RUNNING, STOPPING, ambiguous

        state = dict(qa.get('render') or {})
        if state.get('key') != directory.name:
            state = {'key': directory.name, 'attempts': []}
        attempts = state['attempts'] = [dict(a) for a in state.get('attempts', [])]
        qa['render'] = state
        remote, limit = self.remote(), self.settings.video_render_attempts
        current = attempts[-1] if attempts and 'outcome' not in attempts[-1] else None

        if current and current.get('task'):
            try:
                status = await asyncio.to_thread(remote.status, current['task'])
            except Exception as error:  # noqa: BLE001 - AWS unreachable: the task keeps running; ask again later
                current['errors'] = current.get('errors', 0) + 1
                if current['errors'] < 10:
                    await wait(60, 'render_remote_status')
                    return None
                # Lost track of the task: it stops itself at its time limit; the next attempt resumes from S3.
                current.update(outcome='error', reason=f'status: {type(error).__name__}')
                status = None
            if status is None:
                pass
            elif status['status'] in STOPPING and status['exit'] is None:
                await wait(30, 'render_remote_stopping')
                return None
            elif status['status'] in RUNNING:
                started = datetime.fromisoformat(current['launched_at'])
                if (datetime.now(UTC) - started).total_seconds() < (self.settings.video_render_timeout_minutes + 10) * 60:
                    await wait(60, 'render_remote')
                    return None
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(remote.stop, current['task'], 'render time limit')
                current.update(outcome='timeout')
            elif status['exit'] == 0:  # STOPPED, or still deprovisioning after the render task exited cleanly
                try:
                    artifacts = await asyncio.to_thread(remote.collect, job, directory.name, directory)
                except Exception as error:  # noqa: BLE001 - missing or corrupt result: one failed attempt
                    current.update(outcome='failed', reason=f'collect: {type(error).__name__}: {error}'[:300])
                else:
                    current.update(outcome='completed', finished_at=datetime.now(UTC).isoformat())
                    return artifacts
            else:
                current.update(outcome='failed', stop_code=status.get('stop_code'), reason=status.get('reason'))
            current = None
        if current is None and len(attempts) < limit:
            current = {'task': None, 'launched_at': datetime.now(UTC).isoformat()}
            attempts.append(current)
        if current is not None:
            try:
                if not await asyncio.to_thread(remote.inputs_ready, job, directory.name):
                    await upload()
                await save()  # the receipt precedes the paid call
                current['task'] = await asyncio.to_thread(remote.launch, job, directory.name, len(attempts))
                current['launched_at'] = datetime.now(UTC).isoformat()
                await wait(60, 'render_remote')
                return None
            except (SpeechFailed, VideoFailure):
                raise  # a narration Runway failed, before any task: the voice step asks for it, not this attempt
            except Exception as error:  # noqa: BLE001 - refused (definitive) or unanswered (ask again, same token)
                current['errors'] = current.get('errors', 0) + 1
                if ambiguous(error) and current['errors'] < 5:
                    await wait(60, 'render_remote_launch')
                    return None
                current.update(outcome='error', reason=f'{type(error).__name__}: {error}'[:300])
        if len(attempts) >= limit and all('outcome' in a for a in attempts):
            qa['render_local'] = True
        await wait(5 if qa.get('render_local') else 30,
                   'render_local_fallback' if qa.get('render_local') else 'render_remote_retry')
        return None

    async def inspect_video(self, job):
        """The final editor: Claude looks at the rendered frames (and the speech-to-text findings), card-level
        problems are fixed and re-rendered, misread scenes re-recorded; after the last round the files go out anyway."""
        qa = dict(job.get('qa') or {})
        rounds = list(qa.get('inspections', []))
        artifacts = job['artifacts']
        directory = verify_artifacts(artifacts, self.settings.video_artifact_dir)
        review = artifacts.get('review') or {'frames': [], 'audio': {}}
        frames = [f for f in review['frames'] if (directory / f['file']).is_file()]
        if artifacts.get('thumbnail'):
            # The designed thumbnail was looked at when it was made (design_thumbnail); the screen fix cannot redraw it.
            frames = [f for f in frames if f['scene'] != 'thumbnail']
        plan = plan_class(job).model_validate(job['plan'])
        key = attempt_key('visual', len(rounds) + 1)
        issues, visual = [], None
        if frames and template(job) == 'motion-v2':
            attachments = [ProviderAttachment(name=f"frame-{n:02}" + Path(f['file']).suffix,
                                              media_type='image/png' if f['file'].endswith('.png') else 'image/jpeg',
                                              data=base64.b64encode((directory / f['file']).read_bytes()).decode())
                           for n, f in enumerate(frames, 1)]
            prompt = visual_review_prompt(job['source'], plan, [(f['scene'], f'image {n}') for n, f in enumerate(frames, 1)],
                                          review['audio'])
            try:
                visual = await self.model(job, key, prompt, VisualReview, 'video_visual_review_v1', attachments)
                issues = [i.model_dump() for i in visual.issues]
            except ModelRejected as rejected:
                issues = [{'scene': 'thumbnail', 'kind': 'other', 'detail': f'Visual review unavailable: {rejected.detail}',
                           'fix': 'none'}]
        heard = sorted(review['audio'])
        retake = sorted({i['scene'] for i in issues if i['kind'] == 'audio_text'} | (set(heard) if visual is None else set()))
        screen = [i for i in issues if i['kind'] != 'audio_text' and i['fix'] != 'none']
        rounds.append({'key': key, 'issues': issues, 'heard': review['audio'], 'findings': artifacts.get('findings', [])})
        qa['inspections'] = rounds
        if (screen or retake) and len(rounds) < INSPECT_ROUNDS:
            fixed = plan
            if screen and template(job) == 'motion-v2':
                fix_key = attempt_key('fix', len(rounds))
                try:
                    patch = await self.model(job, fix_key, screen_fix_prompt(job['source'], plan, screen), ScreenFix,
                                             'video_screen_fix_v1')
                    reverted = []
                    library = getattr(self.renderer_for(job), 'library', None)
                    library = library if isinstance(library, dict) else MotionRenderer(self.settings).library
                    fixed = apply_screen_fix(plan, patch, library, reverted)
                    if reverted:
                        rounds[-1]['fix_reverted'] = reverted  # an image outside the library: the scene stays
                except (ModelRejected, ValueError) as error:
                    rounds[-1]['fix_error'] = str(getattr(error, 'detail', error))[:500]
            qa['retake'] = sorted(set(qa.get('retake', [])) | set(retake))
            changed = fixed.model_dump(mode='json') != plan.model_dump(mode='json')
            if changed or retake:
                qa['inspection_findings'] = []
                await asyncio.to_thread(self.store.save, job, 'synthesizing' if retake else 'rendering',
                                        plan=fixed.model_dump(mode='json'), qa=qa)
                return
        qa['inspection_findings'] = list(qa.get('render_findings', [])) + [f"{i['scene']}: {i['detail']}" for i in issues] + (
            [f'{scene}: speech-to-text mismatch' for scene in heard] if visual is None else []) + list(
            ((qa.get('thumbnail') or {}).get('final') or {}).get('findings', []))
        await asyncio.to_thread(self.store.update_qa, job, qa)
        job = {**job, 'qa': qa}
        if job['policy'].get('delivery', 'youtube') == 'slack':
            # Default: the owner receives the files in the brief's thread and uploads them himself.
            await asyncio.to_thread(self.store.deliver, job, artifacts)
        else:
            await asyncio.to_thread(self.store.save, job, "uploading")

    async def step(self, job):
        state = job["state"]
        if state == "queued":
            await self.write_plan(job)
        elif state == "reviewing":
            await self.review_plan(job)
        elif state == "synthesizing":
            plan = plan_class(job).model_validate(job["plan"])
            if (template(job) == 'motion-v2' and getattr(plan, 'illustrations', None)
                    and self.settings.video_image_runtime_url and await self.illustrate(job, plan)):
                return
            if (template(job) == 'motion-v2' and job['policy'].get('thumbnail')
                    and await self.design_thumbnail(job, plan)):
                return
            # Account lookup does not spend credits. Check the entire expected episode before submission.
            # Runway unavailable or logged out stops here with an alert; there is no paid API fallback.
            try:
                account = await self.speech.account(job["policy"]["workspace_id"])
            except ValueError:
                raise VideoFailure('runway_account') from None
            except Exception:  # noqa: BLE001 - MCP/OAuth/transport errors all mean "no speech service"
                raise VideoFailure('runway_unavailable') from None
            takes = await self.takes(job, plan)
            pending = [speech_credits(request['text']) for key, request in takes if not await asyncio.to_thread(
                self.store.effect_receipt, job, key, 'completed')]
            expected = sum(pending) + math.ceil(len(pending) * RETAKE_RESERVE)
            if expected > account["credits"]["total"]:
                raise VideoFailure('runway_balance')
            if not await asyncio.to_thread(self.store.budget_available, job, expected):
                raise VideoFailure('credit_cap')
            # One scene per tick, retaining its task ID before polling or downloading.
            for key, request in takes:
                if await asyncio.to_thread(self.store.effect_receipt, job, key, 'completed'):
                    continue
                await self.effect(job, key, request, "speech", lambda request=request: self.speech.submit(**request),
                                  cost=speech_credits(request["text"]))
                await asyncio.to_thread(self.store.save, job, "synthesizing")
                return
            if template(job) == 'motion-v2' and not await self.record_brand(job):
                return
            await asyncio.to_thread(self.store.save, job, "rendering")
        elif state == "rendering":
            plan = plan_class(job).model_validate(job["plan"])
            takes = await self.takes(job, plan)
            # Made pictures are part of what is rendered: a remade or fallen-back picture renders afresh.
            images = {k: v.get('sha256') or v.get('failed') for k, v in
                      ((job.get('qa') or {}).get('illustrations') or {}).items()}
            brand = await asyncio.to_thread(self.brand_audio, job)
            directory = self.settings.video_artifact_dir / str(job["id"]) / render_key(
                job, [k for k, _ in takes], images, {n: p.name for n, p in brand.items()} if brand else None)
            directory.mkdir(parents=True, exist_ok=True)
            qa = dict(job.get('qa') or {})
            texts = [r['text'] for _, r in takes] if qa.get('retake') else None
            renderer = self.renderer_for(job)
            if (self.settings.video_render_backend == 'remote' and template(job) == 'motion-v2'
                    and not qa.get('render_local')):
                artifacts = await self.render_remote(job, plan, takes, directory, texts, qa, brand)
                if artifacts is None:
                    return
                library = MotionRenderer(self.settings).library
            else:
                paths = await self.fetch_audio(job, takes, directory)
                try:
                    artifacts = await asyncio.to_thread(renderer.render, job, plan, directory, paths,
                                                        **({'texts': texts} if texts else {}), **({'brand': brand} if brand else {}))
                except RenderInProgress:
                    await asyncio.to_thread(self.store.wait, job, 120, 'render_in_progress')
                    return
                library = getattr(renderer, 'library', None) or {}
            if job['policy'].get('thumbnail'):
                chosen = ((job.get('qa') or {}).get('thumbnail') or {}).get('final')
                artifacts = await asyncio.to_thread(thumbs.install, artifacts, chosen)
            await asyncio.to_thread(self.store.record_assets, job, plan, library)
            await asyncio.to_thread(self.store.save, job, 'inspecting', artifacts=artifacts,
                                    artifact_digest=artifacts['digest'], qa=qa)
        elif state == "inspecting":
            await self.inspect_video(job)
        elif state == "uploading":
            verify_artifacts(job["artifacts"], self.settings.video_artifact_dir)
            if not job["upload_session"]:
                async def initiate():
                    url = await self.youtube.initiate(job)
                    await asyncio.to_thread(self.store.checkpoint, job, upload_session=url)
                    return {"session": url}

                receipt = await self.effect(job, "upload-session", {"digest": job["artifact_digest"]}, "upload", initiate)
                await asyncio.to_thread(self.store.checkpoint, job, upload_session=receipt["session"])
                job["upload_session"] = receipt["session"]
            if not job["youtube_id"]:
                identity = await self.youtube.upload(job)
                await asyncio.to_thread(self.store.checkpoint, job, youtube_id=identity)
                job["youtube_id"] = identity
            current = await self.youtube.video(job['youtube_id'])
            if (current['status']['privacyStatus'] != 'private'
                    or current['snippet']['channelId'] != job['policy']['youtube_channel']):
                raise ValueError('Uploaded video visibility or channel differs from policy')
            processing = current.get('processingDetails', {}).get('processingStatus')
            if processing == 'processing':
                await asyncio.to_thread(self.store.save, job, 'uploading')
                return
            if processing != 'succeeded':
                raise ValueError('YouTube processing has not succeeded')
            await self.effect(job, "thumbnail", {"digest": job["artifact_digest"], "video": job["youtube_id"]},
                              "youtube-write", lambda: self.youtube.thumbnail(job))
            await self.effect(job, "captions", {"digest": job["artifact_digest"], "video": job["youtube_id"]},
                              "youtube-write", lambda: self.youtube.captions(job))
            await asyncio.to_thread(self.store.save, job, "awaiting_approval")
            await asyncio.to_thread(self.store.notice, job)
        elif state == "approved":
            if not job["approved_at"] or datetime.now(UTC) >= job["publish_deadline"]:
                await asyncio.to_thread(self.store.save, job, "expired")
                return
            if (self.settings.video_youtube_channel_id != job["policy"]["youtube_channel"]
                    or self.settings.video_runway_workspace_id != job["policy"]["workspace_id"]):
                raise ValueError("Production account policy changed")
            verify_artifacts(job["artifacts"], self.settings.video_artifact_dir)
            if job['artifact_digest'] != job['artifacts']['digest']:
                raise ValueError('Approval artifact binding changed')
            await self.effect(job, "publish", {"video": job["youtube_id"], "digest": job["artifact_digest"],
                              "approved_by": job["approved_by"]}, "youtube-write", lambda: self.youtube.publish(job))
            await asyncio.to_thread(self.store.save, job, "published")
