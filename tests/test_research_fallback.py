import asyncio
import hashlib
import io
import json
from types import SimpleNamespace

import pytest

from quant_company.contracts import AgentDecision, ArtifactDraft, ProviderFault, ProviderResponse
from quant_company.market_desk.research_fallback import INSTITUTION_MAILBOX, LIBRARY_MAILBOX, ResearchFallback


class StoreError(Exception):
    def __init__(self, code):
        self.response = {"Error": {"Code": code}}


class Storage:
    bucket = "insight-invest-datalake"

    def __init__(self):
        self.s3 = self
        self.objects = {}

    def get_object(self, **kwargs):
        try:
            return {"Body": io.BytesIO(self.objects[kwargs["Key"]])}
        except KeyError:
            raise StoreError("AccessDenied") from None

    def list_objects_v2(self, **kwargs):
        return {"Contents": [{"Key": key} for key in self.objects if key.startswith(kwargs["Prefix"])]}

    def put_object(self, **kwargs):
        assert kwargs["IfNoneMatch"] == "*"
        self.objects[kwargs["Key"]] = kwargs["Body"]


def put_request(storage, mailbox, stage, **changes):
    fields = {
        "version": 1, "document": "a" * 64, "analysis_key": "b" * 64 + ":v4", "stage": stage,
        "instructions": "Check the claims.", "input": '{"claims": []}', "schema": {"type": "object"},
    } | changes
    key = hashlib.sha256(json.dumps(fields, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    storage.objects[mailbox.request_key] = json.dumps({**fields, "id": key}).encode()
    return key


class Provider:
    def __init__(self):
        self.ids = []
        self.prompts = []
        self.fault = None
        self.delay = 0

    async def run(self, request):
        self.ids.append(request.request_id)
        self.prompts.append(request.prompt)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fault:
            raise self.fault
        return ProviderResponse(request_id=request.request_id, usage={"billing_mode": "subscription"},
            decision=AgentDecision(say="", status="complete",
                                   artifacts=[ArtifactDraft(title="Review", content='{"verdicts": []}')]))


@pytest.mark.asyncio
@pytest.mark.parametrize(("mailbox", "stage"), [(LIBRARY_MAILBOX, "draft"), (INSTITUTION_MAILBOX, "extract")])
async def test_worker_writes_one_bound_subscription_result(mailbox, stage):
    storage, provider = Storage(), Provider()
    worker = ResearchFallback(SimpleNamespace(), provider, mailbox, storage=storage)
    assert await worker.tick() == {"state": "idle"}
    key = put_request(storage, mailbox, stage)
    provider.fault = ProviderFault("quota", "Subscription quota", 120)
    assert await worker.tick() == {"state": "waiting", "retry_after": 120}
    provider.fault = None
    assert await worker.tick() == {"state": "complete"}
    assert await worker.tick() == {"state": "idle"}
    assert provider.ids == [mailbox.request_id_prefix + key] * 2
    saved = json.loads(storage.objects[mailbox.result_key(key)])
    assert saved["id"] == key and saved["output"] == {"verdicts": []}


@pytest.mark.asyncio
async def test_the_mailbox_carries_whole_document_jobs():
    storage, provider = Storage(), Provider()
    document = '{"text": "' + "x" * 999_988 + '"}'
    assert len(document) == 1_000_000
    key = put_request(storage, INSTITUTION_MAILBOX, "extract", input=document)
    worker = ResearchFallback(SimpleNamespace(), provider, INSTITUTION_MAILBOX, storage=storage)
    assert await worker.tick() == {"state": "complete"}
    assert provider.ids == ["inst-sub-" + key] and document in provider.prompts[0]


@pytest.mark.asyncio
async def test_a_job_without_attempt_or_revision_keeps_its_request_id():
    storage, provider = Storage(), Provider()
    key = put_request(storage, INSTITUTION_MAILBOX, "extract")
    # sha256 over the job without its id, sort_keys and separators=(",", ":"): the formula Insight Invest uses.
    assert key == "11e03069548c21e867b51c0257d576af96f584cdc0b58fa32012356fefef867f"
    worker = ResearchFallback(SimpleNamespace(), provider, INSTITUTION_MAILBOX, storage=storage)
    assert await worker.tick() == {"state": "complete"}
    assert provider.ids == ["inst-sub-" + key]


@pytest.mark.asyncio
async def test_attempt_and_revision_give_a_new_request_id():
    storage, provider = Storage(), Provider()
    worker = ResearchFallback(SimpleNamespace(), provider, INSTITUTION_MAILBOX, storage=storage)
    keys = []
    for changes in ({}, {"attempt": 1}, {"revision": 2}):
        keys.append(put_request(storage, INSTITUTION_MAILBOX, "extract", **changes))
        assert await worker.tick() == {"state": "complete"}
    assert len(set(keys)) == 3
    assert provider.ids == ["inst-sub-" + key for key in keys]


@pytest.mark.asyncio
@pytest.mark.parametrize(("stage", "changes", "keep_id"), [
    pytest.param("extract", {"input": "{}"}, True, id="digest-mismatch"),
    pytest.param("extract", {"extra": 1}, False, id="unknown-field"),
    pytest.param("extract", {"attempt": True}, False, id="attempt-bool"),
    pytest.param("extract", {"attempt": -1}, False, id="attempt-negative"),
    pytest.param("extract", {"revision": 1001}, False, id="revision-too-high"),
    pytest.param("summarize", {}, False, id="unknown-stage"),
    pytest.param(["extract"], {}, False, id="stage-list"),
    pytest.param("extract", {"input": "[" * 200_000 + "]" * 200_000}, False, id="deep-input"),
])
async def test_an_invalid_request_gets_a_failed_result_and_the_mailbox_moves_on(stage, changes, keep_id):
    storage, provider = Storage(), Provider()
    mailbox = INSTITUTION_MAILBOX
    if keep_id:
        key = put_request(storage, mailbox, stage)
        job = json.loads(storage.objects[mailbox.request_key])
        storage.objects[mailbox.request_key] = json.dumps({**job, **changes}).encode()
    else:
        key = put_request(storage, mailbox, stage, **changes)
    worker = ResearchFallback(SimpleNamespace(), provider, mailbox, storage=storage)
    assert await worker.tick() == {"state": "failed"}
    assert not provider.ids
    assert json.loads(storage.objects[mailbox.result_key(key)]) == {
        "version": 1, "id": key, "state": "failed", "reason": "invalid_request"}
    assert await worker.tick() == {"state": "idle"}


@pytest.mark.asyncio
async def test_an_oversize_request_gets_a_too_large_result(monkeypatch):
    from quant_company.market_desk import research_fallback

    monkeypatch.setattr(research_fallback, "MAX_BYTES", 2_000)
    storage, provider = Storage(), Provider()
    key = put_request(storage, INSTITUTION_MAILBOX, "extract", input=json.dumps({"text": "x" * 2_700}))
    assert 2_900 < len(storage.objects[INSTITUTION_MAILBOX.request_key]) < 3_100
    worker = ResearchFallback(SimpleNamespace(), provider, INSTITUTION_MAILBOX, storage=storage)
    assert await worker.tick() == {"state": "failed"}
    assert not provider.ids
    assert json.loads(storage.objects[INSTITUTION_MAILBOX.result_key(key)]) == {
        "version": 1, "id": key, "state": "failed", "reason": "too_large"}
    assert await worker.tick() == {"state": "idle"}


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [
    pytest.param(b"not json", id="not-json"),
    pytest.param(json.dumps({"version": 1, "stage": "extract"}).encode(), id="no-id"),
    pytest.param(json.dumps({"version": 1, "id": "../" + "a" * 61}).encode(), id="id-not-hex"),
])
async def test_an_unattributable_request_still_raises(body):
    storage, provider = Storage(), Provider()
    storage.objects[INSTITUTION_MAILBOX.request_key] = body
    worker = ResearchFallback(SimpleNamespace(), provider, INSTITUTION_MAILBOX, storage=storage)
    with pytest.raises(ValueError):
        await worker.tick()
    assert not provider.ids
    assert list(storage.objects) == [INSTITUTION_MAILBOX.request_key]


@pytest.mark.asyncio
async def test_a_run_longer_than_the_wait_returns_waiting_and_the_next_tick_collects_it(monkeypatch):
    from quant_company.market_desk import research_fallback

    monkeypatch.setattr(research_fallback, "WAIT_SECONDS", 0.05)
    storage, provider = Storage(), Provider()
    key = put_request(storage, INSTITUTION_MAILBOX, "extract")
    worker = ResearchFallback(SimpleNamespace(), provider, INSTITUTION_MAILBOX, storage=storage)
    provider.delay = 1
    assert await worker.tick() == {"state": "waiting", "retry_after": 60}
    assert INSTITUTION_MAILBOX.result_key(key) not in storage.objects
    provider.delay = 0
    assert await worker.tick() == {"state": "complete"}
    assert provider.ids == ["inst-sub-" + key] * 2
