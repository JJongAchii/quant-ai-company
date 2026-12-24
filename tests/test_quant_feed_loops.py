"""Quant feed loops (ADR 0049): cadence, the quant-feed worker's two loops and a frozen request across a retry."""

import asyncio
from types import SimpleNamespace

import httpx
import pytest

from quant_company.loops import attempt
from quant_company.quant_feed.runner import (
    COLLECTION_DELAY_SECONDS,
    QuantFeedCollector,
    QuantFeedEditor,
    editorial_delay,
)
from quant_company.research.library import sync_library
from quant_company.runtime import quant_feed_loops
from quant_company.slack import SlackOutbox

from .test_quant_feed import brief, original, publish, quant, response  # noqa: F401


def test_quant_editorial_cadence_finishes_one_document_then_paces_candidates():
    assert editorial_delay({"state": "completed", "document_state": "ready"}) == 20
    assert editorial_delay({"state": "idle"}) == 300
    assert editorial_delay({"state": "defer"}) == 300
    assert editorial_delay({"state": "completed", "document_state": "held"}) == 1800
    assert editorial_delay({"state": "blocked"}) == 1800
    assert editorial_delay({"state": "held", "reason": "quant_context_limit"}) == 20


def test_a_disabled_quant_feed_has_no_loop():
    assert quant_feed_loops(SimpleNamespace(settings=SimpleNamespace(quant_feed_enabled=False))) == []


@pytest.mark.integration
async def test_pause_stops_quant_automation_and_preserves_reviewed_originals(quant):  # noqa: F811
    document = original(quant)
    publish(quant)
    company = quant.company
    with quant.db.transaction() as conn:
        conn.execute("UPDATE outbox SET next_at=now()-interval '1 minute'")
        project = conn.execute("SELECT * FROM projects WHERE title='quant-feeds'").fetchone()

    company.settings.quant_feed_automation_enabled = False
    assert quant_feed_loops(company) == []

    def unexpected_external_call(*args):
        pytest.fail("Paused quant feed attempted an external call")

    collector = QuantFeedCollector(company, unexpected_external_call, unexpected_external_call)
    assert await collector.tick() == {"state": "paused"}
    editor = QuantFeedEditor(company, SimpleNamespace(run=unexpected_external_call))
    assert await editor.tick() == {"state": "paused"}
    credentials = {"quant_scout": {"app_id": "AQ", "bot_user_id": "UQ", "bot_token": "synthetic"}}
    outbox = SlackOutbox(company, credentials, httpx.MockTransport(unexpected_external_call))
    assert not await outbox.send_one()
    assert quant.status()["deliveries"][0]["status"] == "stale"

    with quant.db.transaction() as conn:
        sync_library(company, conn, project)
        source = conn.execute("SELECT state FROM research_literature WHERE document_id=%s AND project_id=%s",
                              (document["document_id"], project["id"])).fetchone()
        assert source["state"] == "current"


@pytest.mark.integration
def test_quant_feed_worker_collects_and_edits_on_its_own_cadence(quant):  # noqa: F811
    collection, editorial = quant_feed_loops(quant.company, provider=object())
    assert (collection.name, collection.timeout, collection.attempts) == ("quant-collection", 480, 3)
    assert collection.wait({"state": "collected"}) == COLLECTION_DELAY_SECONDS == 300
    assert (editorial.name, editorial.timeout, editorial.attempts) == ("quant-editorial", 1080, 3)
    assert editorial.wait({"state": "completed", "document_state": "ready"}) == 20
    # Every attempt failed: the editor waits like a finished candidate, never in a tight loop.
    assert editorial.wait(None) == 1800
    assert collection.lane is None and editorial.lane is None


@pytest.mark.integration
async def test_quant_frozen_request_survives_retry_and_restart(quant):  # noqa: F811
    original(quant)
    calls = []

    async def review():
        ready = await asyncio.to_thread(quant.prepare)
        calls.append(ready)
        if len(calls) == 1:
            raise RuntimeError("Simulated crash after model request persisted")
        return await asyncio.to_thread(quant.commit, response(ready, brief()))

    editorial = quant_feed_loops(quant.company, provider=object())[1]
    assert await attempt(editorial.name, review, timeout=editorial.timeout, attempts=editorial.attempts,
                         retry_seconds=0) is not None
    assert calls[0] == calls[1]
    with quant.db.transaction() as conn:
        assert conn.execute("SELECT reserved FROM daily_usage").fetchone()["reserved"] == 1
        assert conn.execute("SELECT count(*) AS n FROM outbox").fetchone()["n"] == 0
    # A restarted process consumes the next durable stage, not another editorial call.
    started = asyncio.Event()

    class Critic:
        async def run(self, request):
            from .test_quant_feed import critique

            assert "offered draft afresh" in request.prompt
            started.set()
            return response({"request": request.model_dump()}, critique())

    restarted = QuantFeedEditor(quant.company, Critic())
    async with asyncio.timeout(10):
        while not quant.status()["deliveries"]:
            await restarted.tick()
    assert started.is_set() and len(quant.status()["deliveries"]) == 1
