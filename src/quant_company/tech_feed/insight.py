"""The collected feed as Insight Invest reads it: app/market_desk/tech.json (docs/adr/0056-tech-feed-read-in-insight.md)."""

from datetime import timedelta

KEEP = timedelta(days=7)
# As for Slack delivery: a post already older than this when the feed first shows it is back catalogue.
FRESH = timedelta(hours=72)
LIMIT = 600


def edition(db, at):
    """The week's posts, last delivered first, or None before any feed has been read.

    What Slack did with a post (its state) does not matter here. A post counts from when the feed delivered it, since
    publishers often date one hours before it appears; one dated ahead waits for its time."""
    with db.transaction() as conn:
        sources = conn.execute("""SELECT id, config->>'publisher' AS publisher, last_success
            FROM tech_feed_sources WHERE enabled ORDER BY id""").fetchall()
        read = [source["last_success"] for source in sources if source["last_success"]]
        if not read:
            return None
        items = conn.execute("""SELECT * FROM (
                SELECT DISTINCT ON (i.url) i.source_id AS source, i.title, i.description AS summary, i.url,
                    i.event_at AS published_at, GREATEST(i.collected_at, i.event_at) AS received_at
                FROM tech_feed_items i JOIN tech_feed_sources s ON s.id=i.source_id
                WHERE s.enabled AND i.event_at >= i.collected_at - %s ORDER BY i.url, i.collected_at) posts
            WHERE received_at > %s AND received_at <= %s ORDER BY received_at DESC, published_at DESC, url LIMIT %s""",
                             (FRESH, at - KEEP, at, LIMIT)).fetchall()
    return {"version": 1, "checked_at": max(read).isoformat(),
            "sources": [{**source, "last_success": source["last_success"] and source["last_success"].isoformat()}
                        for source in sources],
            "items": [{**item, "published_at": item["published_at"].isoformat(),
                       "received_at": item["received_at"].isoformat()} for item in items]}
