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

    async def run(self, request):
        self.ids.append(request.request_id)
        self.prompts.append(request.prompt)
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
async def test_worker_rejects_mismatched_request_digest():
    mailbox = LIBRARY_MAILBOX
    storage, provider = Storage(), Provider()
    put_request(storage, mailbox, "review")
    job = json.loads(storage.objects[mailbox.request_key])
    storage.objects[mailbox.request_key] = json.dumps({**job, "input": "{}"}).encode()
    worker = ResearchFallback(SimpleNamespace(), provider, mailbox, storage=storage)
    with pytest.raises(ValueError, match="Invalid research fallback request"):
        await worker.tick()
    assert not provider.ids


@pytest.mark.asyncio
async def test_the_mailbox_carries_whole_document_jobs():
    storage, provider = Storage(), Provider()
    document = '{"text": "' + "x" * 999_988 + '"}'
    assert len(document) == 1_000_000
    key = put_request(storage, INSTITUTION_MAILBOX, "extract", input=document)
    worker = ResearchFallback(SimpleNamespace(), provider, INSTITUTION_MAILBOX, storage=storage)
    assert await worker.tick() == {"state": "complete"}
    assert provider.ids == ["inst-sub-" + key] and document in provider.prompts[0]
