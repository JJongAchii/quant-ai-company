import fcntl
import json
import os
from dataclasses import replace

import httpx
import pytest

from quant_company.contracts import ProviderAttachment, ProviderFault
from quant_company.providers.client import RuntimeClient
from quant_company.providers.codex_runner import CodexRunner
from quant_company.providers.codex_runtime import MAX_VIDEO_REQUEST_BYTES, create_app
from quant_company.providers.video_contracts import VIDEO_CODEX_HANDOFF, VIDEO_CODEX_MODEL, VideoModelRequest
from quant_company.video.contracts import VisualReview
from quant_company.video.runner import VideoRunner
from quant_company.video.shorts import ShortsPlan
from quant_company.video.store import codex_delivery_note

from .test_codex_runtime import fake_codex  # noqa: F401
from .test_video import brief, new_job, video, video_plan  # noqa: F401
from .test_video_shorts import shorts


@pytest.mark.integration
@pytest.mark.parametrize("shorts", [False, True])
async def test_video_handoff_polls_one_codex_id_after_a_worker_restart(brief, video, fake_codex, shorts):  # noqa: F811
    store, _ = video
    job = new_job(brief, video)
    with store.db.transaction() as conn:
        before = conn.execute("SELECT reserved FROM daily_usage WHERE day=CURRENT_DATE").fetchone()["reserved"]
    key = "shorts-visual-1" if shorts else "visual"
    claude_ids = []

    def refused(request):
        claude_ids.append(json.loads(request.content)["request_id"])
        return httpx.Response(409, json={"code": VIDEO_CODEX_HANDOFF})

    claude = RuntimeClient("http://claude-runtime", "fixture-token", expected_provider="claude",
                           transport=httpx.MockTransport(refused))

    config, configure, calls = fake_codex
    configure(direct={"passed": True, "issues": []})
    runtime = CodexRunner(replace(config, api_enabled=True), environment={"PATH": os.environ["PATH"]})
    app = create_app(runner=runtime, token="fixture-token", request_model=VideoModelRequest,
                     max_video_request_bytes=MAX_VIDEO_REQUEST_BYTES)
    codex = RuntimeClient("http://codex-runtime", "fixture-token", transport=httpx.ASGITransport(app=app))
    frame = ProviderAttachment(name="frame.jpg", media_type="image/jpeg", data="AAAA" * 150_000)

    async def look():
        worker = VideoRunner(store.company, provider=claude, codex_provider=codex)
        return await worker.model(job, key, "Inspect the frozen frame", VisualReview, attachments=[frame],
                                  contract="video_visual_review_v1", effort="max", beside=shorts)

    config.jobs_dir.mkdir()
    with (config.jobs_dir / ".runtime-video.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(ProviderFault) as pending:
            await look()
        assert pending.value.code == "pending"
    assert store.effect_receipt(job, key, "rejected") == {"code": VIDEO_CODEX_HANDOFF, "executed": False}

    with (config.jobs_dir / ".runtime-brief.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert (await look()).passed
    assert (await look()).passed
    assert len(claude_ids) == len(calls()) == 1
    receipt = store.effect_receipt(job, key + "-codex", "completed")
    assert receipt["request_id"] == claude_ids[0] + "-codex"
    assert receipt["usage"]["billing_mode"] == "subscription"
    assert receipt["usage"]["requested_model"] == VIDEO_CODEX_MODEL
    assert "--image" in calls()[0]["args"] and 'model_reasoning_effort="xhigh"' in calls()[0]["args"]
    with store.db.transaction() as conn:
        assert bool(codex_delivery_note(conn, job["id"], shorts=shorts))
        assert not codex_delivery_note(conn, job["id"], shorts=not shorts)
        assert conn.execute("SELECT reserved FROM daily_usage WHERE day=CURRENT_DATE").fetchone()["reserved"] == before + 1


@pytest.mark.integration
async def test_an_ambiguous_claude_result_cannot_create_the_codex_effect(brief, video):  # noqa: F811
    store, _ = video
    job = new_job(brief, video)

    def lost(_):
        raise httpx.ReadError("simulated lost Claude response")

    def never_called(_):
        pytest.fail("The Codex runtime was called after an ambiguous Claude result.")

    claude = RuntimeClient("http://claude-runtime", "fixture-token", expected_provider="claude",
                           transport=httpx.MockTransport(lost))
    codex = RuntimeClient("http://codex-runtime", "fixture-token", transport=httpx.MockTransport(never_called))
    worker = VideoRunner(store.company, provider=claude, codex_provider=codex)
    assert (await worker.tick())["job_id"] == str(job["id"])
    assert store.effect_digest(job, "plan-codex") is None


@pytest.mark.integration
async def test_an_ambiguous_codex_result_holds_the_original_job(brief, video):  # noqa: F811
    store, _ = video
    job = new_job(brief, video)
    codex_ids = []

    def refused(_):
        return httpx.Response(409, json={"code": VIDEO_CODEX_HANDOFF})

    def uncertain(request):
        codex_ids.append(json.loads(request.content)["request_id"])
        return httpx.Response(409, json={"code": "uncertain"})

    claude = RuntimeClient("http://claude-runtime", "fixture-token", expected_provider="claude",
                           transport=httpx.MockTransport(refused))
    codex = RuntimeClient("http://codex-runtime", "fixture-token", transport=httpx.MockTransport(uncertain))
    worker = VideoRunner(store.company, provider=claude, codex_provider=codex)
    assert (await worker.tick())["state"] == "uncertain"
    assert (await worker.tick())["state"] == "idle"
    assert codex_ids == [f"video-{job['id']}-plan-codex"]


@pytest.mark.integration
def test_the_next_revision_reads_the_completed_codex_draft(brief, video):  # noqa: F811
    store, _ = video
    job = new_job(brief, video)
    worker = VideoRunner(store.company)
    episode = video_plan().model_dump(mode="json")
    short = ShortsPlan.model_validate(shorts()).model_dump(mode="json")
    for key, output in (("plan", episode), ("shorts-1", short)):
        store.begin_effect(job, key, {"prompt": "frozen"}, "model")
        store.reject_busy_model(job, key, VIDEO_CODEX_HANDOFF)
        store.begin_effect(job, key + "-codex", {"prompt": "frozen"}, "model")
        store.finish_effect(job, key + "-codex", {"output": output, "provider": "codex"})

    assert worker.last_version(job, [{"key": "plan", "outcome": "check_failed"}]) == episode
    assert worker.shorts_previous(job, [{"outcome": "check_failed"}]) == short
