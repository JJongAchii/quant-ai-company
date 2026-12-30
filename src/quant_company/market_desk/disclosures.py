"""Read material KOSPI·KOSDAQ filings from the official OpenDART API (docs/adr/0057)."""

import io
import json
import logging
import re
import zipfile
from datetime import timedelta
from html.parser import HTMLParser
from time import monotonic

import httpx

from ..briefing.schedule import KST

LOG = logging.getLogger(__name__)
# OpenDART takes its key in the address, and httpx writes the address of every request at INFO.
logging.getLogger("httpx").setLevel(logging.WARNING)

API = "https://opendart.fss.or.kr/api/"
MARKETS = {"Y": "유가", "K": "코스닥"}
MATERIAL = re.compile(r"공급계약|영업정지|거래정지|잠정.*실적|영업.*잠정실적|회사합병|유상증자|생산중단|회생절차|상장폐지")
RECENT = timedelta(hours=2)
KEPT = timedelta(days=7)
MAX_BYTES = 1_500_000
ORIGINALS_SECONDS = 30


class Unavailable(Exception):
    """OpenDART gave no usable answer. The text is safe to log: it never holds the key or an address."""


class Body(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.in_body = False
        self.hidden = False

    def handle_starttag(self, tag, attrs):
        if tag == "body":
            self.in_body = True
        elif tag in {"style", "script"}:
            self.hidden = True

    def handle_endtag(self, tag):
        if tag == "body":
            self.in_body = False
        elif tag in {"style", "script"}:
            self.hidden = False

    def handle_data(self, data):
        if self.in_body and not self.hidden and data.strip():
            self.parts.append(data.strip())


def get(client, name, **params):
    with client.stream("GET", name, params=params) as reply:
        if reply.status_code != 200:
            raise Unavailable(f"{name} answered HTTP {reply.status_code}")
        buf = bytearray()
        for chunk in reply.iter_bytes():
            buf.extend(chunk)
            if len(buf) > MAX_BYTES:
                raise Unavailable(f"{name} is oversize")
    return bytes(buf)


def listed(client, day):
    """The day's material filings by receipt number, each as the company and the title DART's own feed gives it."""
    found = {}
    for market, label in MARKETS.items():
        page = pages = 1
        while page <= pages:
            raw = get(client, "list.json", bgn_de=day, end_de=day, corp_cls=market, page_no=page, page_count=100)
            try:
                reply = json.loads(raw)
                status = reply["status"]
                if status == "013":  # nothing filed yet
                    break
                if status == "000":
                    pages = int(reply["total_page"])
                    for row in reply["list"]:
                        company, report = row["corp_name"].strip(), " ".join(row["report_nm"].split())
                        if MATERIAL.search(report):
                            found[row["rcept_no"]] = company, f"({label}){company} - {report}"
            except (ValueError, KeyError, TypeError, AttributeError):
                raise Unavailable("list.json is not in the documented form") from None
            if status != "000":
                raise Unavailable(f"list.json refused with status {status}")
            page += 1
    return found


def original(client, receipt):
    """The text of a filing, or nothing while DART has no file for it."""
    raw = get(client, "document.xml", rcept_no=receipt)
    if not raw.startswith(b"PK"):
        status = re.search(rb"<status>(\d+)</status>", raw)
        if status and status[1] == b"014":
            return ""
        raise Unavailable(f"document.xml refused with status {status[1].decode() if status else 'unknown'}")
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        entry = archive.getinfo(f"{receipt}.xml")  # attachments carry a suffix
        if entry.file_size > MAX_BYTES:
            raise Unavailable("the original is oversize")
        raw = archive.read(entry)
    try:
        text = raw.decode()  # the exchange's originals declare EUC-KR and still arrive as UTF-8
    except UnicodeDecodeError:
        text = raw.decode("cp949", "replace")
    parser = Body()
    parser.feed(text)
    return " ".join(" ".join(parser.parts).split())[:6500]


class Filings:
    """OpenDART gives a filing's day and no time. Each is dated by the round that first saw it, across restarts."""

    def __init__(self, company, transport=None):
        self.db, self.settings, self.transport = company.db, company.settings, transport

    def key(self):
        try:
            key = self.settings.dart_api_key_file.read_text().strip() if self.settings.dart_api_key_file else ""
        except OSError:
            key = ""
        if not key:
            raise Unavailable("no DART API key")
        return key

    def recent(self, at):
        """Material filings first seen in the last two hours, newest first. An original not read yet is empty."""
        with httpx.Client(base_url=API, params={"crtfc_key": self.key()}, timeout=7, follow_redirects=False,
                          transport=self.transport) as client:
            found = listed(client, f"{at.astimezone(KST):%Y%m%d}")
            texts = self.originals(client, self.record(found, at))
        with self.db.transaction() as conn:
            conn.cursor().executemany("UPDATE market_desk_filings SET content=%s WHERE receipt=%s", texts)
            rows = conn.execute("""SELECT * FROM market_desk_filings WHERE seen_at BETWEEN %s AND %s
                ORDER BY seen_at DESC,receipt DESC""", (at - RECENT, at)).fetchall()
        return [{"id": "dart-" + r["receipt"], "kind": "filing", "publisher": "금융감독원 DART", "title": r["title"],
                 "url": "https://dart.fss.or.kr/dsaf001/main.do?rcpNo=" + r["receipt"], "company": r["company"],
                 "published_at": r["seen_at"].isoformat(), "content": r["content"]} for r in rows]

    def record(self, found, at):
        """Keep each new filing with the time it was seen, and return the recent ones whose original is still unread."""
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM market_desk_filings WHERE seen_at<%s", (at - KEPT,))
            conn.cursor().executemany("""INSERT INTO market_desk_filings(receipt,company,title,seen_at)
                VALUES(%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                                      [(receipt, company, title, at) for receipt, (company, title) in found.items()])
            return [r["receipt"] for r in conn.execute("""SELECT receipt FROM market_desk_filings
                WHERE content='' AND seen_at>=%s ORDER BY seen_at DESC,receipt DESC""", (at - RECENT,)).fetchall()]

    def originals(self, client, receipts):
        """Read originals for a bounded time, so a slow DART delays them and not the board. The next round goes on."""
        texts, deadline = [], monotonic() + ORIGINALS_SECONDS
        for receipt in receipts:
            if monotonic() >= deadline:
                break
            try:
                texts.append((original(client, receipt), receipt))
            except Exception as exc:
                LOG.warning("DART original %s unavailable: %s", receipt, reason(exc))
        return texts


def reason(exc):
    return exc if isinstance(exc, Unavailable) else type(exc).__name__
