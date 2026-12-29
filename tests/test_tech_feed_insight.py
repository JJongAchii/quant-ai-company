"""The tech feed as Insight Invest reads it (ADR 0056): tech.json, written beside the board."""

import asyncio
import json
import time
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from quant_company.market_desk import runner
from quant_company.market_desk.runner import BoardStorage, MarketDesk
from quant_company.tech_feed.feeds import parse_feed
from quant_company.tech_feed.insight import edition

from .test_market_desk import market
from .test_tech_feed import ingest, rss, spec, tech  # noqa: F401

pytestmark = pytest.mark.integration


def post(at, title):
    return rss(at, title.replace(" ", "-"), title=title)


def published(store):
    return edition(store.db, store.clock[0])


def titles(value):
    return [item["title"] for item in value["items"]]


def at(stamp):
    return datetime.fromisoformat(stamp)


def catalogue(store, *specs):
    store.company.settings.tech_feed_sources_file.write_text(json.dumps([s.model_dump() for s in specs]))


def test_every_fresh_post_is_carried_whatever_slack_did_with_it(tech):  # noqa: F811
    now = tech.clock[0]
    ingest(tech, post(now, "first connection"))  # the baseline Slack never sends
    ingest(tech, post(now, "queued for Slack"))
    tech.company.settings.tech_feed_publish_enabled = False
    ingest(tech, post(now - timedelta(hours=2), "Slack switched off"))
    value = published(tech)
    assert sorted(titles(value)) == ["Slack switched off", "first connection", "queued for Slack"]
    item = next(i for i in value["items"] if i["title"] == "Slack switched off")
    assert at(item.pop("published_at")) == now - timedelta(hours=2) and at(item.pop("received_at")) == now
    assert item == {"source": "example", "title": "Slack switched off", "url": "https://example.org/Slack-switched-off",
                    "summary": "A short publisher description."}
    assert value["version"] == 1 and at(value["checked_at"]) == now
    assert json.loads(json.dumps(value)) == value


def test_a_post_takes_its_place_when_the_feed_delivers_it(tech):  # noqa: F811
    start = tech.clock[0]
    ingest(tech, post(start, "on time"))
    tech.clock[0] += timedelta(hours=5)
    # The publisher dates it six hours back, but the feed carries it only now: it is what is new.
    ingest(tech, post(start - timedelta(hours=1), "late in the feed"))
    value = published(tech)
    assert titles(value) == ["late in the feed", "on time"]
    assert at(value["items"][0]["received_at"]) == tech.clock[0]


def test_a_post_dated_ahead_waits_for_its_time(tech):  # noqa: F811
    ingest(tech, post(tech.clock[0], "now"))
    ingest(tech, post(tech.clock[0] + timedelta(hours=2), "scheduled"))
    assert titles(published(tech)) == ["now"]
    tech.clock[0] += timedelta(hours=2)
    value = published(tech)
    assert titles(value) == ["scheduled", "now"] and at(value["items"][0]["received_at"]) == tech.clock[0]


def test_back_catalogue_undated_and_week_old_posts_are_left_out(tech):  # noqa: F811
    start = tech.clock[0]
    ingest(tech, post(start - timedelta(hours=73), "back catalogue"))
    ingest(tech, b"<rss><channel><item><title>undated</title><link>https://example.org/undated</link></item></channel></rss>")
    ingest(tech, post(start - timedelta(hours=71), "fresh enough"))
    assert titles(published(tech)) == ["fresh enough"]
    tech.clock[0] = start + timedelta(days=7) - timedelta(seconds=1)
    assert titles(published(tech)) == ["fresh enough"]
    tech.clock[0] = start + timedelta(days=7, seconds=1)
    value = published(tech)
    # The collector stopped a week ago: the file says when it last read a feed instead of looking current.
    assert value["items"] == [] and at(value["checked_at"]) == start


def test_each_source_reports_its_own_last_success(tech):  # noqa: F811
    catalogue(tech, spec("alive"), spec("broken"), spec("never"), spec("retired"))
    assert published(tech) is None  # nothing has been read yet, so there is nothing to publish
    start = tech.clock[0]

    def collect(answers):
        with tech.db.transaction() as conn:
            conn.execute("UPDATE tech_feed_sources SET next_at=%s", (tech.clock[0],))
        for row in tech.claim_sources():
            body = answers.get(row["id"])
            tech.save(row, {"ok": True, "entries": parse_feed(body, spec(row["id"]))[0]} if body else {"ok": False})

    collect({name: post(start, name) for name in ("alive", "broken", "retired")})
    tech.clock[0] += timedelta(days=2)
    catalogue(tech, spec("alive"), spec("broken"), spec("never"), spec("retired", enabled=False))
    collect({"alive": post(tech.clock[0], "alive again")})
    value = published(tech)
    assert at(value["checked_at"]) == tech.clock[0]
    assert [(s["id"], s["publisher"], s["last_success"] and at(s["last_success"])) for s in value["sources"]] == [
        ("alive", "alive", tech.clock[0]), ("broken", "broken", start), ("never", "never", None)]
    assert titles(value)[0] == "alive again" and sorted(titles(value)[1:]) == ["alive", "broken"]


def test_one_url_in_two_feeds_is_one_post(tech):  # noqa: F811
    catalogue(tech, spec("first"), spec("second"))
    start = tech.clock[0]
    for row in sorted(tech.claim_sources(), key=lambda row: row["id"]):
        tech.save(row, {"ok": True, "entries": parse_feed(post(start, "shared"), spec(row["id"]))[0]})
        tech.clock[0] += timedelta(minutes=1)
    value = published(tech)
    assert [(i["title"], i["source"], at(i["received_at"])) for i in value["items"]] == [("shared", "first", start)]


def test_the_newest_posts_are_kept_when_a_week_holds_too_many(tech, monkeypatch):  # noqa: F811
    monkeypatch.setattr("quant_company.tech_feed.insight.LIMIT", 2)
    for title in ("one", "two", "three"):
        ingest(tech, post(tech.clock[0], title))
        tech.clock[0] += timedelta(minutes=10)
    assert titles(published(tech)) == ["three", "two"]


class Storage:
    """The two files as Insight would read them. A refused write is one missing from the publisher's permission."""

    def __init__(self, refused=()):
        self.files, self.refused = {}, refused

    def market(self):
        return market(False)

    def write(self, value, name="board.json"):
        if name in self.refused:
            raise PermissionError(name)
        self.files[name] = value


async def test_the_feed_is_written_beside_the_board_and_neither_stops_the_other(tech):  # noqa: F811
    def desk(storage):
        return MarketDesk(tech.company, AsyncMock(), storage, filings=lambda at: [], clock=lambda: tech.clock[0])

    storage = Storage()
    assert await desk(storage).publish_tech() == {"state": "waiting"} and storage.files == {}
    ingest(tech, post(tech.clock[0], "release"))
    assert await desk(storage).publish_tech() == {"state": "published", "items": 1}
    assert titles(storage.files["tech.json"]) == ["release"] and list(storage.files) == ["tech.json"]
    await desk(storage).tick()
    assert "issues" in storage.files["board.json"] and titles(storage.files["tech.json"]) == ["release"]
    refused = Storage(refused={"tech.json"})
    with pytest.raises(PermissionError):
        await desk(refused).publish_tech()
    await desk(refused).tick()
    assert list(refused.files) == ["board.json"]


async def test_both_publications_share_one_storage_client(tech, monkeypatch):  # noqa: F811
    opened = []

    def slow_storage(*settings):
        time.sleep(0.05)
        opened.append(Storage())
        return opened[-1]

    monkeypatch.setattr(runner, "BoardStorage", slow_storage)
    ingest(tech, post(tech.clock[0], "release"))
    desk = MarketDesk(tech.company, AsyncMock(), filings=lambda at: [], clock=lambda: tech.clock[0])
    await asyncio.gather(desk.tick(), desk.publish_tech())
    assert len(opened) == 1 and set(opened[0].files) == {"board.json", "tech.json"}


def test_each_file_has_its_own_key():
    sent = []

    class Client:
        def put_object(self, **request):
            sent.append(request)

    storage = object.__new__(BoardStorage)
    storage.s3, storage.bucket = Client(), "lake"
    storage.write({"title": "한글"})
    storage.write({"title": "한글"}, "tech.json")
    assert [r["Key"] for r in sent] == ["app/market_desk/board.json", "app/market_desk/tech.json"]
    assert {r["Bucket"] for r in sent} == {"lake"} and json.loads(sent[1]["Body"]) == {"title": "한글"}
