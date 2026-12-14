"""Remote (ECS Fargate) rendering against in-memory S3/ECS fakes: no AWS account, no Chromium."""

import io
import json

import pytest
from psycopg.types.json import Jsonb

from quant_company.video import remote as remote_module
from quant_company.video.contracts import VisualReview
from quant_company.video.remote import Storage, Syncer, render_task
from quant_company.video.runner import after_failed_speech
from quant_company.video.runway import SpeechFailed

from .test_briefing import brief  # noqa: F401
from .test_video import SimulatedSpeech, new_job, video  # noqa: F401
from .test_video_motion import InspectedRenderer, InspectingProvider, episode


class FakeS3:
    def __init__(self):
        self.objects, self.puts = {}, []

    def put_object(self, Bucket, Key, Body):  # noqa: N803 - boto3 keyword names
        self.objects[(Bucket, Key)] = bytes(Body)
        self.puts.append(Key)

    def get_object(self, Bucket, Key):  # noqa: N803
        return {'Body': io.BytesIO(self.objects[(Bucket, Key)])}

    def head_object(self, Bucket, Key):  # noqa: N803
        if (Bucket, Key) not in self.objects:
            raise KeyError(Key)
        return {}

    def list_objects_v2(self, Bucket, Prefix, **_):  # noqa: N803
        return {'Contents': [{'Key': k} for b, k in sorted(self.objects) if b == Bucket and k.startswith(Prefix)],
                'IsTruncated': False}


class FakeECS:
    """run_task records the call and, like ECS, starts one task per client token; the test decides how it stops."""

    def __init__(self):
        self.runs, self.states, self.tokens, self.stopped, self.fail = [], {}, {}, [], []

    def run_task(self, **request):
        self.runs.append(request)
        if request['clientToken'] not in self.tokens:
            self.tokens[request['clientToken']] = arn = f"arn:aws:ecs:task/{len(self.tokens) + 1}"
            self.states[arn] = {'lastStatus': 'PENDING', 'containers': [{}]}
        if self.fail:
            raise self.fail.pop(0)  # the call may have reached ECS without an answer
        return {'tasks': [{'taskArn': self.tokens[request['clientToken']]}], 'failures': []}

    def describe_tasks(self, cluster, tasks):
        if self.fail:
            raise self.fail.pop(0)
        return {'tasks': [self.states[arn] for arn in tasks if arn in self.states]}

    def stop_task(self, cluster, task, reason):
        self.stopped.append((task, reason))
        self.finish(task, code=137, reason=reason)

    def finish(self, arn, code=0, reason='', status='STOPPED'):
        self.states[arn] = {'lastStatus': status, 'stoppedReason': reason, 'containers': [{'exitCode': code}]}


def remote_settings(store, tmp_path):
    settings = store.settings
    settings.video_template = 'motion-v2'
    settings.video_render_backend = 'remote'
    settings.video_render_bucket = 'render-bucket'
    settings.video_render_cluster = 'render-cluster'
    settings.video_render_task_definition = 'render-task:1'
    settings.video_render_subnets = ['subnet-a']
    settings.video_render_security_group = 'sg-render'
    settings.video_asset_dir = tmp_path / 'assets'
    (tmp_path / 'assets').mkdir(exist_ok=True)
    (tmp_path / 'assets' / 'manifest.json').write_text(json.dumps({'fixture-photo': {'tags': [], 'kind': '자료사진'},
                                                                   'fixture-illustration': {'tags': [], 'kind': '일러스트'}}))
    return settings


def simulate_task(s3, settings, run, renderer):
    """What the Fargate container does: render_task against the same S3 objects."""
    uri = run['overrides']['containerOverrides'][0]['command'][-1]
    return render_task(settings, uri, s3=s3, renderer=renderer)


async def ticks(store, provider, speech, renderer, until, limit=40):
    from quant_company.video.runner import VideoRunner

    for _ in range(limit):
        runner = VideoRunner(store.company, provider, speech, renderer)
        await runner.tick()
        current = store.get(until['job'])
        with store.db.transaction() as conn:
            conn.execute('UPDATE video_jobs SET lease_until=NULL WHERE id=%s', (until['job'],))
        if until['stop'](current):
            return current
    return store.get(until['job'])


async def test_remote_render_runs_on_fargate_and_is_collected(brief, video, tmp_path, monkeypatch):  # noqa: F811
    store, _ = video
    settings = remote_settings(store, tmp_path)
    s3, ecs = FakeS3(), FakeECS()
    monkeypatch.setattr(remote_module, 'boto3_clients', lambda s: (s3, ecs))
    monkeypatch.setattr('quant_company.video.runner.download_audio', lambda url, path: path.write_bytes(b'speech'))
    job = new_job(brief, video)
    provider = InspectingProvider(visual=[VisualReview(passed=True, issues=[])])
    speech, renderer = SimulatedSpeech(), InspectedRenderer()
    current = await ticks(store, provider, speech, renderer, {'job': job['id'], 'stop': lambda j: ecs.runs})
    assert current['state'] == 'rendering' and current['error'] == 'render_remote' and renderer.renders == 0
    run = ecs.runs[0]
    assert run['capacityProviderStrategy'] == [{'capacityProvider': 'FARGATE_SPOT', 'weight': 1}]
    assert run['clientToken'].endswith('-1') and run['networkConfiguration']['awsvpcConfiguration']['assignPublicIp'] == 'ENABLED'
    prefix = run['overrides']['containerOverrides'][0]['command'][-1].split('render-bucket/', 1)[1]
    assert ('render-bucket', prefix + '/in/ready.json') in s3.objects
    # The task renders with the shared code and writes the manifest last; the worker collects and inspects.
    result = simulate_task(s3, settings, run, InspectedRenderer())
    assert result['manifest'].endswith('/out/manifest.json')
    arn = current['qa']['render']['attempts'][-1]['task']
    ecs.states[arn] = {'lastStatus': 'STOPPING', 'containers': [{}]}  # exited, exit code not reported yet: wait
    current = await ticks(store, provider, speech, renderer, {'job': job['id'], 'stop': lambda j: True})
    assert current['error'] == 'render_remote_stopping' and 'outcome' not in current['qa']['render']['attempts'][-1]
    ecs.finish(arn, status='DEPROVISIONING')  # observed live: exit code 0 arrives before STOPPED
    current = await ticks(store, provider, speech, renderer, {'job': job['id'],
                                                              'stop': lambda j: j['state'] not in {'rendering', 'inspecting'}})
    assert current['state'] == 'uploading', current['error']
    assert renderer.renders == 0 and current['qa']['render']['attempts'][0]['outcome'] == 'completed'


class FailingSpeech(SimulatedSpeech):
    """Runway answers that the task of the take asked for `nth` failed, `times` times in a row (2026-12-14 AM: "Third-party
    call failed due to a connection error. Please try again later.")."""

    def __init__(self, nth=2, times=1, calls=()):
        super().__init__()
        self.calls.extend(calls)  # task IDs go on after an earlier speaker's
        self.nth, self.times, self.text, self.failing = nth, times, None, set()

    async def submit(self, **request):
        receipt = await super().submit(**request)
        if len(self.calls) == self.nth:
            self.text = request['text']
        if request['text'] == self.text and len(self.failing) < self.times:
            self.failing.add(receipt['taskId'])
        return receipt

    async def completed(self, identity):
        if identity in self.failing:
            raise SpeechFailed('Third-party call failed due to a connection error. Please try again later.')
        return await super().completed(identity)


def speech_effects(store, job):
    with store.db.transaction() as conn:
        return {r['id'].split(':', 1)[1]: r for r in conn.execute(
            "SELECT id,state,receipt FROM video_effects WHERE job_id=%s AND kind='speech'", (job['id'],))}


async def test_an_episode_held_by_a_failed_narration_is_retried_and_asks_for_that_take_again(
        brief, video, tmp_path, monkeypatch):  # noqa: F811
    """2026-12-03 and 12-14 AM: one take's Runway task failed. The render asked the same task 15 times, the worker once
    more, and the episode stopped; video retry did the same. Now that take is asked for again and the render goes on."""
    from quant_company.video.recovery import retry

    store, _ = video
    settings = remote_settings(store, tmp_path)
    s3, ecs = FakeS3(), FakeECS()
    monkeypatch.setattr(remote_module, 'boto3_clients', lambda s: (s3, ecs))
    monkeypatch.setattr('quant_company.video.runner.download_audio', lambda url, path: path.write_bytes(b'speech'))
    job = new_job(brief, video)
    provider = InspectingProvider(visual=[VisualReview(passed=True, issues=[])])
    speech, renderer = FailingSpeech(), InspectedRenderer()
    current = await ticks(store, provider, speech, renderer, {'job': job['id'], 'stop': lambda j: j['state'] == 'rendering'})
    asked = len(speech.calls)
    # As production left it at 08:33: three attempts that never launched, the worker's fallback, then blocked.
    qa = {**current['qa'], 'render_local': True, 'render': {'key': 'render-old', 'attempts': [
        {'task': None, 'errors': 5, 'outcome': 'error', 'reason': 'ValueError: Runway speech task failed; receipts retained',
         'launched_at': '2026-12-13T23:13:02+00:00'}] * 3}}
    with store.db.transaction() as conn:
        conn.execute("UPDATE video_jobs SET state='blocked',error='video_stage_failed:rendering',qa=%s WHERE id=%s",
                     (Jsonb(qa), job['id']))
    assert retry(store, job['id'], 'Runway failed one narration task; ask for it again (test)') == {'state': 'rendering'}
    current = await ticks(store, provider, speech, renderer, {'job': job['id'], 'stop': lambda j: ecs.runs})
    # The failed take alone was asked for again, once, and its first receipt kept; the render went back to Fargate.
    assert speech.calls[asked:] == [speech.calls[1]] and renderer.renders == 0
    effects = speech_effects(store, job)
    assert effects['speech-1~failed-1']['state'] == 'failed' and effects['speech-1~failed-1']['receipt']['taskId'] == 'fixture-task-2'
    assert 'connection error' in effects['speech-1~failed-1']['receipt']['failed']
    assert effects['speech-1']['state'] == 'completed' and effects['speech-1']['receipt']['taskId'] == f'fixture-task-{asked + 1}'
    assert 'render_local' not in current['qa'] and len(current['qa']['render']['attempts']) == 1
    assert ecs.runs[0]['clientToken'].endswith('-1')
    simulate_task(s3, settings, ecs.runs[0], InspectedRenderer())
    ecs.finish(current['qa']['render']['attempts'][0]['task'])
    current = await ticks(store, provider, speech, renderer, {'job': job['id'],
                                                              'stop': lambda j: j['state'] not in {'rendering', 'inspecting'}})
    assert current['state'] == 'uploading', current['error']


async def test_a_narration_runway_fails_three_times_stops_the_episode_without_a_render(
        brief, video, tmp_path, monkeypatch):  # noqa: F811
    store, _ = video
    remote_settings(store, tmp_path)
    s3, ecs = FakeS3(), FakeECS()
    monkeypatch.setattr(remote_module, 'boto3_clients', lambda s: (s3, ecs))
    monkeypatch.setattr('quant_company.video.runner.download_audio', lambda url, path: path.write_bytes(b'speech'))
    job = new_job(brief, video)
    provider = InspectingProvider(visual=[VisualReview(passed=True, issues=[])])
    speech, renderer = FailingSpeech(times=3), InspectedRenderer()
    current = await ticks(store, provider, speech, renderer, {'job': job['id'], 'stop': lambda j: j['state'] == 'blocked'})
    assert current['state'] == 'blocked' and current['error'] == 'runway_speech_failed'
    assert [c['text'] for c in speech.calls].count(speech.text) == 3 and not ecs.runs and renderer.renders == 0
    effects = speech_effects(store, job)
    assert {k for k, e in effects.items() if e['state'] == 'failed'} == {'speech-1~failed-1', 'speech-1~failed-2'}


def test_a_render_sent_back_for_a_narration_forgets_only_the_attempts_that_never_launched():
    qa = {'render': {'key': 'k', 'attempts': [{'task': None, 'outcome': 'error'}, {'task': 'arn:1', 'outcome': 'failed'}]},
          'render_local': True, 'retake': ['s1']}
    assert after_failed_speech(qa) == {'render': {'key': 'k', 'attempts': [{'task': 'arn:1', 'outcome': 'failed'}]},
                                       'retake': ['s1']}
    assert qa['render_local'] is True and len(qa['render']['attempts']) == 2  # the job's own qa is left as it was


async def test_spot_reclaims_resume_and_the_episode_falls_back_to_a_local_render(brief, video, tmp_path, monkeypatch):  # noqa: F811
    store, _ = video
    remote_settings(store, tmp_path)
    store.settings.video_render_attempts = 2
    s3, ecs = FakeS3(), FakeECS()
    monkeypatch.setattr(remote_module, 'boto3_clients', lambda s: (s3, ecs))
    monkeypatch.setattr('quant_company.video.runner.download_audio', lambda url, path: path.write_bytes(b'speech'))
    job = new_job(brief, video)
    provider = InspectingProvider(visual=[VisualReview(passed=True, issues=[])])
    speech, renderer = SimulatedSpeech(), InspectedRenderer()
    await ticks(store, provider, speech, renderer, {'job': job['id'], 'stop': lambda j: ecs.runs})
    ecs.finish('arn:aws:ecs:task/1', code=143, reason='Your Spot Task was interrupted.')
    current = await ticks(store, provider, speech, renderer, {'job': job['id'], 'stop': lambda j: len(ecs.runs) > 1})
    assert ecs.runs[1]['capacityProviderStrategy'] == [{'capacityProvider': 'FARGATE', 'weight': 1}]  # last attempt
    assert ecs.runs[1]['clientToken'].endswith('-2') and current['qa']['render']['attempts'][0]['outcome'] == 'failed'
    ecs.finish('arn:aws:ecs:task/2', code=1, reason='Essential container exited')
    current = await ticks(store, provider, speech, renderer, {'job': job['id'],
                                                              'stop': lambda j: j['state'] not in {'rendering', 'inspecting'}})
    assert current['state'] == 'uploading', current['error']
    assert current['qa']['render_local'] is True and renderer.renders == 1  # always produced, here


async def test_an_unanswered_launch_is_asked_again_with_the_same_token_and_status_errors_do_not_relaunch(
        brief, video, tmp_path, monkeypatch):  # noqa: F811
    store, _ = video
    remote_settings(store, tmp_path)
    s3, ecs = FakeS3(), FakeECS()
    monkeypatch.setattr(remote_module, 'boto3_clients', lambda s: (s3, ecs))
    monkeypatch.setattr('quant_company.video.runner.download_audio', lambda url, path: path.write_bytes(b'speech'))
    job = new_job(brief, video)
    provider = InspectingProvider(visual=[VisualReview(passed=True, issues=[])])
    speech, renderer = SimulatedSpeech(), InspectedRenderer()
    ecs.fail.append(ConnectionError('read timed out'))  # RunTask reached ECS; the answer was lost
    current = await ticks(store, provider, speech, renderer, {'job': job['id'], 'stop': lambda j: len(ecs.runs) > 1})
    assert ecs.runs[0]['clientToken'] == ecs.runs[1]['clientToken'] and len(ecs.tokens) == 1  # one paid task
    assert current['qa']['render']['attempts'] == [{**current['qa']['render']['attempts'][0], 'task': 'arn:aws:ecs:task/1'}]
    ecs.fail += [ConnectionError('unreachable')] * 3  # describe_tasks fails: wait, never launch a second task
    current = await ticks(store, provider, speech, renderer, {'job': job['id'], 'stop': lambda j: not ecs.fail})
    assert len(ecs.tokens) == 1 and current['qa']['render']['attempts'][0]['errors'] == 4
    assert current['state'] == 'rendering' and 'outcome' not in current['qa']['render']['attempts'][0]


async def test_a_task_past_its_time_limit_is_stopped_and_the_next_attempt_resumes(brief, video, tmp_path, monkeypatch):  # noqa: F811
    from datetime import UTC, datetime, timedelta

    store, _ = video
    remote_settings(store, tmp_path)
    s3, ecs = FakeS3(), FakeECS()
    monkeypatch.setattr(remote_module, 'boto3_clients', lambda s: (s3, ecs))
    monkeypatch.setattr('quant_company.video.runner.download_audio', lambda url, path: path.write_bytes(b'speech'))
    job = new_job(brief, video)
    provider = InspectingProvider(visual=[VisualReview(passed=True, issues=[])])
    speech, renderer = SimulatedSpeech(), InspectedRenderer()
    current = await ticks(store, provider, speech, renderer, {'job': job['id'], 'stop': lambda j: ecs.runs})
    ecs.states['arn:aws:ecs:task/1']['lastStatus'] = 'RUNNING'
    qa = current['qa']
    qa['render']['attempts'][0]['launched_at'] = (datetime.now(UTC) - timedelta(minutes=101)).isoformat()
    store.update_qa(current, qa)
    current = await ticks(store, provider, speech, renderer, {'job': job['id'], 'stop': lambda j: len(ecs.runs) > 1})
    assert ecs.stopped == [('arn:aws:ecs:task/1', 'render time limit')]
    assert current['qa']['render']['attempts'][0]['outcome'] == 'timeout' and ecs.runs[1]['clientToken'].endswith('-2')


def test_render_task_resumes_finished_segments_and_writes_the_manifest_last(tmp_path):
    import tarfile

    from quant_company.config import Settings

    s3 = FakeS3()
    storage = Storage(s3, 'render-bucket')
    prefix = 'render/job-1/render-abc'
    plan = episode()
    storage.put(prefix + '/in/job.json', json.dumps({'id': 'job-1', 'source': {}, 'policy': {'template': 'motion-v2'}}).encode())
    storage.put(prefix + '/in/plan.json', plan.model_dump_json().encode())
    storage.put(prefix + '/in/texts.json', b'null')
    for i in range(len(plan.scenes)):
        storage.put(prefix + f'/in/speech-{i:02}.mp3', b'speech')
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode='w:gz') as archive:
        data = b'{}'
        info = tarfile.TarInfo('manifest.json')
        info.size = len(data)
        archive.addfile(info, io.BytesIO(data))
    storage.put(prefix + '/in/assets.tar.gz', buffer.getvalue())
    storage.put(prefix + '/out/seg-00-00.mp4', b'finished-by-the-reclaimed-task')
    storage.put(prefix + '/out/seg-00-00.json', b'{"start": 0}')
    settings = Settings(_env_file=None, video_artifact_dir=tmp_path / 'video', video_asset_dir=tmp_path / 'assets')
    seen = {}

    class Renderer:
        def render(self, job, plan, directory, audio, texts):
            seen['resumed'] = (directory / 'seg-00-00.mp4').read_bytes()
            (directory / 'seg-00-01.mp4').write_bytes(b'new')
            (directory / 'video.mp4').write_bytes(b'video')
            return {'directory': str(directory), 'files': {'video.mp4': 'x'}, 'duration': 1.0}

    s3.puts.clear()
    result = render_task(settings, 's3://render-bucket/' + prefix, s3=s3, renderer=Renderer())
    assert seen['resumed'] == b'finished-by-the-reclaimed-task'
    assert prefix + '/out/seg-00-00.mp4' not in s3.puts  # resumed progress is not uploaded again
    assert (result['resumed_segments'], result['rendered_segments']) == (1, 1)
    assert storage.get(prefix + '/out/seg-00-01.mp4') == b'new' and storage.get(prefix + '/out/video.mp4') == b'video'
    assert json.loads(storage.get(prefix + '/out/manifest.json'))['duration'] == 1.0
    assert result['manifest'] == prefix + '/out/manifest.json'


def test_the_fixed_opening_and_closing_travel_with_the_render_inputs(tmp_path):
    from quant_company.config import Settings
    from quant_company.video.remote import RemoteRender

    s3 = FakeS3()
    settings = Settings(_env_file=None, video_artifact_dir=tmp_path / 'video', video_asset_dir=tmp_path / 'assets',
                        video_render_bucket='render-bucket')
    (tmp_path / 'assets').mkdir()
    (tmp_path / 'assets' / 'manifest.json').write_text('{}')
    plan = episode()
    audio = []
    for i in range(len(plan.scenes)):
        audio.append(tmp_path / f's{i}.mp3')
        audio[-1].write_bytes(b'speech')
    brand = {'sting': tmp_path / 'sting.mp3', 'endcard': tmp_path / 'endcard.mp3'}
    for name, path in brand.items():
        path.write_bytes(name.encode())
    job = {'id': 'job-1', 'source': {}, 'policy': {'template': 'motion-v2'}, 'qa': {}}
    remote = RemoteRender(settings, s3=s3, ecs=FakeECS())
    remote.upload_inputs(job, plan, audio, None, 'render-abc', brand)
    seen = {}

    class Renderer:
        def render(self, job, plan, directory, audio, texts, brand=None):
            seen['brand'] = {name: path.read_bytes() for name, path in brand.items()}
            (directory / 'video.mp4').write_bytes(b'video')
            return {'directory': str(directory), 'files': {'video.mp4': 'x'}, 'duration': 1.0}

    render_task(settings, 's3://render-bucket/render/job-1/render-abc', s3=s3, renderer=Renderer())
    assert seen['brand'] == {'sting': b'sting', 'endcard': b'endcard'}


def test_the_music_bed_travels_with_the_render_inputs(tmp_path):
    """The render image has no music folder: the worker's chosen track goes in the inputs, alone (the library copy
    leaves the folder out), and the task renders with it; without one the task is given none."""
    import tarfile
    from datetime import date

    from quant_company.config import Settings
    from quant_company.video.remote import RemoteRender

    s3 = FakeS3()
    settings = Settings(_env_file=None, video_artifact_dir=tmp_path / 'video', video_asset_dir=tmp_path / 'assets',
                        video_render_bucket='render-bucket')
    (tmp_path / 'assets' / 'music').mkdir(parents=True)
    (tmp_path / 'assets' / 'manifest.json').write_text('{}')
    for name in ('a.mp3', 'b.mp3'):
        (tmp_path / 'assets' / 'music' / name).write_bytes(name.encode())
    plan = episode()
    audio = []
    for i in range(len(plan.scenes)):
        audio.append(tmp_path / f's{i}.mp3')
        audio[-1].write_bytes(b'speech')
    job = {'id': 'job-1', 'source': {'day': '2026-10-20'}, 'policy': {'template': 'motion-v2'}, 'qa': {}}
    remote = RemoteRender(settings, s3=s3, ecs=FakeECS())
    remote.upload_inputs(job, plan, audio, None, 'render-abc')
    chosen = ['a.mp3', 'b.mp3'][date(2026, 10, 20).toordinal() % 2]
    inputs = Storage(s3, 'render-bucket')
    assert json.loads(inputs.get('render/job-1/render-abc/in/music.json')) == chosen
    with tarfile.open(fileobj=io.BytesIO(inputs.get('render/job-1/render-abc/in/assets.tar.gz')), mode='r:gz') as archive:
        assert './manifest.json' in archive.getnames() and not any('music' in n for n in archive.getnames())
    # The task, with its own empty folders as in the render image.
    task = Settings(_env_file=None, video_artifact_dir=tmp_path / 'task', video_asset_dir=tmp_path / 'task-assets')
    seen = {}

    class Renderer:
        def render(self, job, plan, directory, audio, texts, music=None):
            seen['music'] = (music.name, music.read_bytes())
            (directory / 'video.mp4').write_bytes(b'video')
            return {'directory': str(directory), 'files': {'video.mp4': 'x'}, 'duration': 1.0}

    render_task(task, 's3://render-bucket/render/job-1/render-abc', s3=s3, renderer=Renderer())
    assert seen['music'] == (chosen, chosen.encode()) and not (tmp_path / 'task-assets' / 'music').exists()
    # No track on the worker: none in the inputs and none given (a renderer without the argument still renders).
    for name in ('a.mp3', 'b.mp3'):
        (tmp_path / 'assets' / 'music' / name).unlink()
    remote.upload_inputs(job, plan, audio, None, 'render-def')
    assert json.loads(inputs.get('render/job-1/render-def/in/music.json')) is None

    class Plain:
        def render(self, job, plan, directory, audio, texts):
            (directory / 'video.mp4').write_bytes(b'video')
            return {'directory': str(directory), 'files': {'video.mp4': 'x'}, 'duration': 1.0}

    render_task(task, 's3://render-bucket/render/job-1/render-def', s3=s3, renderer=Plain())


def test_syncer_uploads_only_progress_and_artifacts(tmp_path):
    s3 = FakeS3()
    (tmp_path / 'review').mkdir()
    for name in ('seg-01-00.mp4', 'seg-01-00.partial.mp4', 'speech-00.mp3', 'align-00.json', 'review/00-a.jpg', 'notes.txt'):
        (tmp_path / name).write_bytes(b'x')
    syncer = Syncer(Storage(s3, 'b'), tmp_path, 'out/')
    syncer.once()
    syncer.once()  # unchanged files are not uploaded twice
    assert sorted(k for _, k in s3.objects) == ['out/align-00.json', 'out/review/00-a.jpg', 'out/seg-01-00.mp4']
    assert len(syncer.sent) == 3


def test_remote_backend_requires_its_aws_settings():
    from quant_company.config import Settings

    with pytest.raises(ValueError, match='Remote rendering requires'):
        Settings(_env_file=None, video_render_backend='remote', video_render_bucket='b')


async def test_a_render_made_by_other_renderer_code_is_reported(brief, video, tmp_path, monkeypatch):  # noqa: F811
    """2026-10-13: the Fargate task ran the 10/12 render image while the worker had newer code; nothing said so."""
    from quant_company.video.motion import RENDERER_DIGEST
    from quant_company.video.store import delivery_text

    store, _ = video
    settings = remote_settings(store, tmp_path)
    s3, ecs = FakeS3(), FakeECS()
    monkeypatch.setattr(remote_module, 'boto3_clients', lambda s: (s3, ecs))
    monkeypatch.setattr('quant_company.video.runner.download_audio', lambda url, path: path.write_bytes(b'speech'))
    job = new_job(brief, video)
    provider = InspectingProvider(visual=[VisualReview(passed=True, issues=[])])
    speech, renderer = SimulatedSpeech(), InspectedRenderer()
    current = await ticks(store, provider, speech, renderer, {'job': job['id'], 'stop': lambda j: ecs.runs})
    simulate_task(s3, settings, ecs.runs[0], InspectedRenderer(renderer_code='0' * 64))
    ecs.finish(current['qa']['render']['attempts'][-1]['task'])
    current = await ticks(store, provider, speech, renderer, {'job': job['id'],
                                                              'stop': lambda j: j['state'] not in {'rendering', 'inspecting'}})
    assert current['state'] == 'uploading', current['error']
    assert current['qa']['render_findings'] == [
        f"Render image code 000000000000 differs from the worker's {RENDERER_DIGEST[:12]}: rebuild the render image"]
    assert "렌더: Render image code" in delivery_text(current, current['artifacts'])


# ---- Shorts on Fargate (owner, 2026-11-05: the 13-minute render on the worker, twice, made the Shorts 45 minutes) ----

class TaskShortsRenderer:
    """The Shorts renderer inside the task: records what it was given and writes the cut's files like ShortsRenderer."""

    def __init__(self, renderer_code=None):
        from quant_company.video.shorts import SHORTS_RENDERER_DIGEST

        self.code, self.seen = renderer_code or SHORTS_RENDERER_DIGEST, {}

    def render(self, job, plan, episode, directory, paths, stop=None, texts=None, music=None, workers=1):
        from .test_video_shorts import ShortsFileRenderer

        self.seen.update(job=job, plan=plan, episode=episode, paths=[p.read_bytes() for p in paths], stop=stop,
                         texts=texts, music=(music.name, music.read_bytes()) if music else None, workers=workers,
                         directory=directory)
        manifest = ShortsFileRenderer().render(job, plan, episode, directory, paths, texts=texts)
        manifest = {k: v for k, v in manifest.items() if k != 'digest'} | {'renderer': self.code}
        from quant_company.video.contracts import digest

        manifest['digest'] = digest(manifest)
        (directory / 'manifest.json').write_text(json.dumps(manifest))
        return manifest


def test_a_shorts_travels_with_its_episode_pictures_and_music_and_renders_in_the_task(tmp_path):
    import hashlib
    from datetime import date

    from quant_company.config import Settings
    from quant_company.video.remote import RemoteRender
    from quant_company.video.shorts import ShortsPlan

    from .test_video_shorts import shorts

    s3 = FakeS3()
    settings = Settings(_env_file=None, video_artifact_dir=tmp_path / 'video', video_asset_dir=tmp_path / 'assets',
                        video_render_bucket='render-bucket')
    (tmp_path / 'assets' / 'music').mkdir(parents=True)
    (tmp_path / 'assets' / 'photos').mkdir()
    (tmp_path / 'assets' / 'photos' / 'lib.jpg').write_bytes(b'library-photo')
    (tmp_path / 'assets' / 'manifest.json').write_text(json.dumps({'lib': {'file': 'photos/lib.jpg', 'kind': '자료사진'}}))
    for name in ('a.mp3', 'b.mp3'):
        (tmp_path / 'assets' / 'music' / name).write_bytes(name.encode())
    # The episode's own photo, found and checked for this episode (video/photos.py): the Shorts shows the same file.
    folder = tmp_path / 'video' / 'job-1' / 'illustrations'
    folder.mkdir(parents=True)
    (folder / 'gen-1.jpg').write_bytes(b'episode-photo')
    made = {'gen-1': {'file': 'gen-1.jpg', 'sha256': hashlib.sha256(b'episode-photo').hexdigest(), 'kind': '자료사진',
                      'author': 'A', 'license': 'CC BY 4.0'}}
    job = {'id': 'job-1', 'source': {'day': '2026-10-20', 'edition_kind': 'am'}, 'policy': {'template': 'motion-v2'},
           'qa': {'illustrations': made}, 'plan': episode().model_dump(mode='json')}
    plan = shorts()
    audio = []
    for i in range(4):
        audio.append(tmp_path / f's{i}.mp3')
        audio[-1].write_bytes(f'take-{i}'.encode())
    texts = [f'말 {i}' for i in range(4)]
    remote = RemoteRender(settings, s3=s3, ecs=FakeECS())
    assert remote.upload_shorts_inputs(job, plan, job['plan'], audio, texts, 'shorts-abc') is True
    assert remote.upload_shorts_inputs(job, plan, job['plan'], audio, texts, 'shorts-abc') is False  # same key, same inputs
    assert remote.inputs_ready(job, 'shorts-abc')
    # The task, with its own empty folders as in the render image and the image's 16 capture workers.
    task = Settings(_env_file=None, video_artifact_dir=tmp_path / 'task', video_asset_dir=tmp_path / 'task-assets',
                    video_render_workers=16)
    renderer = TaskShortsRenderer()
    s3.puts.clear()
    result = render_task(task, 's3://render-bucket/render/job-1/shorts-abc', s3=s3, renderer=renderer)
    seen = renderer.seen
    assert isinstance(seen['plan'], ShortsPlan) and seen['plan'] == plan and seen['episode'] == job['plan']
    assert seen['paths'] == [f'take-{i}'.encode() for i in range(4)] and seen['texts'] == texts
    assert seen['stop'] is None and seen['workers'] == 16
    chosen = ['a.mp3', 'b.mp3'][date(2026, 10, 20).toordinal() % 2]
    assert seen['music'] == (chosen, chosen.encode())
    # The episode's picture lands where the worker keeps it, checksum and all, and the library is the worker's.
    assert seen['job']['illustrations'] == made and seen['directory'] == tmp_path / 'task' / 'job-1' / 'shorts-abc'
    assert (tmp_path / 'task' / 'job-1' / 'illustrations' / 'gen-1.jpg').read_bytes() == b'episode-photo'
    assert (tmp_path / 'task-assets' / 'photos' / 'lib.jpg').read_bytes() == b'library-photo'
    assert not (tmp_path / 'task-assets' / 'music').exists()
    # Every delivered file and review frame goes up, the manifest last.
    out = 'render/job-1/shorts-abc/out/'
    manifest = json.loads(Storage(s3, 'render-bucket').get(out + 'manifest.json'))
    assert s3.puts[-1] == out + 'manifest.json' and result['manifest'] == out + 'manifest.json'
    assert {out + n for n in manifest['files']} | {out + f['file'] for f in manifest['review']['frames']} <= set(s3.puts)


async def shorts_on_fargate(brief, video, tmp_path, monkeypatch):  # noqa: F811
    from .test_video_shorts import delivered_episode

    store, clock = video
    job, provider, speech = await delivered_episode(store, tmp_path, monkeypatch, brief, clock)
    settings = remote_settings(store, tmp_path)
    settings.video_shorts_enabled = True
    s3, ecs = FakeS3(), FakeECS()
    monkeypatch.setattr(remote_module, 'boto3_clients', lambda s: (s3, ecs))
    monkeypatch.setattr('quant_company.video.runner.download_audio', lambda url, path: path.write_bytes(b'speech'))
    return store, settings, job, provider, speech, s3, ecs


async def test_a_shorts_renders_on_fargate_and_is_collected(brief, video, tmp_path, monkeypatch):  # noqa: F811
    from .test_video_shorts import ShortsFileRenderer, shorts_ticks

    store, settings, job, provider, speech, s3, ecs = await shorts_on_fargate(brief, video, tmp_path, monkeypatch)
    local = ShortsFileRenderer()
    row = await shorts_ticks(store, provider, speech, local, job)
    assert row['state'] == 'rendering' and row['error'] == 'render_remote' and local.calls == []
    assert len(ecs.runs) == 1  # one task, watched on later ticks
    run = ecs.runs[0]
    prefix = run['overrides']['containerOverrides'][0]['command'][-1].split('render-bucket/', 1)[1]
    assert prefix.startswith(f"render/{job['id']}/shorts-") and ('render-bucket', prefix + '/in/shorts.json') in s3.objects
    assert run['capacityProviderStrategy'] == [{'capacityProvider': 'FARGATE_SPOT', 'weight': 1}]
    task = TaskShortsRenderer()
    simulate_task(s3, settings, run, task)
    assert task.seen['workers'] == settings.video_render_workers
    ecs.finish(row['qa']['render']['attempts'][-1]['task'])
    row = await shorts_ticks(store, provider, speech, local, job)
    assert row['state'] == 'delivering', row['error']
    assert local.calls == [] and row['qa']['render']['attempts'][0]['outcome'] == 'completed'
    assert row['artifacts']['renderer'] == task.code and row['qa']['inspection_findings'] == []


async def test_a_shorts_take_runway_failed_is_asked_again_and_the_cut_is_delivered(
        brief, video, tmp_path, monkeypatch):  # noqa: F811
    from .test_video_shorts import ShortsFileRenderer, shorts_ticks

    store, settings, job, provider, episode_speech, s3, ecs = await shorts_on_fargate(brief, video, tmp_path, monkeypatch)
    speech, local = FailingSpeech(nth=len(episode_speech.calls) + 2, calls=episode_speech.calls), ShortsFileRenderer()
    row = await shorts_ticks(store, provider, speech, local, job)
    assert row['state'] == 'rendering' and len(ecs.runs) == 1 and len(row['qa']['render']['attempts']) == 1
    assert [c['text'] for c in speech.calls].count(speech.text) == 2
    failed = [k for k, e in speech_effects(store, job).items() if e['state'] == 'failed']
    assert len(failed) == 1 and failed[0].startswith('shorts-speech-1-') and failed[0].endswith('~failed-1')
    simulate_task(s3, settings, ecs.runs[0], TaskShortsRenderer())
    ecs.finish(row['qa']['render']['attempts'][-1]['task'])
    row = await shorts_ticks(store, provider, speech, local, job)
    assert row['state'] == 'delivering', row['error']


async def test_a_shorts_falls_back_to_the_worker_after_its_last_attempt(brief, video, tmp_path, monkeypatch):  # noqa: F811
    from .test_video_shorts import ShortsFileRenderer, shorts_ticks

    store, settings, job, provider, speech, s3, ecs = await shorts_on_fargate(brief, video, tmp_path, monkeypatch)
    settings.video_render_attempts = 1
    local = ShortsFileRenderer()
    row = await shorts_ticks(store, provider, speech, local, job)
    ecs.finish(row['qa']['render']['attempts'][-1]['task'], code=1, reason='Essential container exited')
    row = await shorts_ticks(store, provider, speech, local, job)
    # Always produced: after the last attempt the cut renders on the worker as before.
    assert row['state'] == 'delivering', row['error']
    assert len(local.calls) == 1 and row['qa']['render_local'] is True
    assert row['qa']['render']['attempts'][0]['outcome'] == 'failed'


async def test_a_shorts_rendered_by_other_shorts_code_says_so_in_the_thread(brief, video, tmp_path, monkeypatch):  # noqa: F811
    """2026-10-13 for the episode: the Fargate image ran older code than the worker and nothing said so."""
    from .test_video_shorts import ShortsFileRenderer, shorts_ticks

    store, settings, job, provider, speech, s3, ecs = await shorts_on_fargate(brief, video, tmp_path, monkeypatch)
    local = ShortsFileRenderer()
    row = await shorts_ticks(store, provider, speech, local, job)
    simulate_task(s3, settings, ecs.runs[0], TaskShortsRenderer(renderer_code='0' * 64))
    ecs.finish(row['qa']['render']['attempts'][-1]['task'])
    row = await shorts_ticks(store, provider, speech, local, job)
    assert row['state'] == 'delivering', row['error']
    assert row['qa']['inspection_findings'][0].startswith('Render image code 000000000000 differs')
