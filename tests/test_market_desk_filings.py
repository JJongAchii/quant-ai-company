"""The desk's filings from the official OpenDART API (docs/adr/0057)."""

import io
import logging
import traceback
import zipfile
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest

from quant_company.briefing.schedule import KST
from quant_company.market_desk import disclosures, editor, store
from quant_company.market_desk.runner import MarketDesk

pytestmark = pytest.mark.integration
KEY = "0123456789abcdef0123456789abcdef01234567"
AT = datetime(2026, 12, 30, 1, 5, tzinfo=UTC)  # 10:05 KST on a trading day
FIVE = timedelta(minutes=5)
# The exchange's originals declare EUC-KR and arrive as UTF-8.
ORIGINAL = """<html><head><meta content="text/html; charset=euc-kr" http-equiv="Content-Type"><style>.xforms{}</style></head>
<body><p>단일판매ㆍ공급계약 체결</p><table><tr><td>계약금액(원)</td><td>12,300,000,000</td></tr>
<tr><td>매출액 대비(%)</td><td>65.3</td></tr></table></body></html>"""


def packed(receipt, html=ORIGINAL):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(f"{receipt}_00760.xml", "<DOCUMENT><BODY>첨부 감사보고서</BODY></DOCUMENT>")
        archive.writestr(f"{receipt}.xml", html.encode())
    return buffer.getvalue()


class Dart:
    """OpenDART as it answered on 2026-12-30: newest first, a hundred a page, refusals and gaps with HTTP 200."""

    def __init__(self):
        self.rows, self.originals, self.lists, self.reads = [], {}, [], []
        self.refusal, self.waited = None, lambda: None

    def file(self, receipt, company="한전산업", report="단일판매ㆍ공급계약체결", market="Y", original=None):
        self.rows.insert(0, {"corp_code": "00159616", "corp_name": company, "stock_code": "130660", "corp_cls": market,
                             "report_nm": report, "rcept_no": receipt, "flr_nm": company, "rcept_dt": receipt[:8], "rm": "유"})
        self.originals[receipt] = original or httpx.Response(200, content=packed(receipt))

    def __call__(self, request):
        asked = dict(request.url.params)
        assert request.url.host == "opendart.fss.or.kr" and asked.pop("crtfc_key") == KEY
        if self.refusal:
            return self.refusal
        if request.url.path == "/api/document.xml":
            self.reads.append(asked["rcept_no"])
            self.waited()
            answer = self.originals[asked["rcept_no"]]
            if isinstance(answer, Exception):
                raise answer
            return answer
        assert request.url.path == "/api/list.json" and asked["page_count"] == "100"
        self.lists.append(asked)
        rows = [r for r in self.rows if r["corp_cls"] == asked["corp_cls"]
                and asked["bgn_de"] <= r["rcept_dt"] <= asked["end_de"]]
        if not rows:
            return httpx.Response(200, json={"status": "013", "message": "조회된 데이타가 없습니다."})
        page = int(asked["page_no"])
        return httpx.Response(200, json={
            "status": "000", "message": "정상", "page_no": page, "page_count": 100, "total_count": len(rows),
            "total_page": (len(rows) + 99) // 100, "list": rows[(page - 1) * 100:page * 100]})


def missing():
    return httpx.Response(200, text='<?xml version="1.0" encoding="UTF-8"?><result><status>014</status>'
                                    "<message>파일이 존재하지 않습니다.</message></result>")


@pytest.fixture
def dart():
    return Dart()


@pytest.fixture
def filings(company, tmp_path, dart):
    company.settings.dart_api_key_file = tmp_path / "dart_api_key"
    company.settings.dart_api_key_file.write_text(KEY + "\n")
    return lambda at: disclosures.Filings(company, transport=httpx.MockTransport(dart)).recent(at)


def receipts(docs):
    return [d["id"].removeprefix("dart-") for d in docs]


def test_a_filing_keeps_the_form_the_desk_has_always_read(filings, dart):
    dart.file("20261230800182", report="[기재정정]단일판매ㆍ공급계약체결              (자회사의 주요경영사항)")
    [doc] = filings(AT)
    assert datetime.fromisoformat(doc.pop("published_at")) == AT
    assert doc == {
        "id": "dart-20261230800182", "kind": "filing", "publisher": "금융감독원 DART", "company": "한전산업",
        "title": "(유가)한전산업 - [기재정정]단일판매ㆍ공급계약체결 (자회사의 주요경영사항)",
        "url": "https://dart.fss.or.kr/dsaf001/main.do?rcpNo=20261230800182",
        "content": "단일판매ㆍ공급계약 체결 계약금액(원) 12,300,000,000 매출액 대비(%) 65.3"}


@pytest.mark.parametrize(("report", "news"), [
    ("단일판매ㆍ공급계약체결(자율공시)", True),
    ("[기재정정]단일판매ㆍ공급계약체결", False),
    ("[첨부정정]단일판매ㆍ공급계약체결(자회사의 주요경영사항)", False),
    ("[기재정정]생산중단", True),
])
def test_a_corrected_supply_contract_is_not_news(filings, dart, report, news):
    dart.file("20261230800182", report=report)
    [doc] = filings(AT)
    assert editor.material_filing(doc, []) is news
    assert editor.material_filing(doc, [doc["company"]]) is news  # a large company makes no exception


def test_only_material_filings_of_kospi_and_kosdaq_companies_are_read(filings, dart):
    dart.file("20261230800001", report="주식등의대량보유상황보고서(일반)")
    dart.file("20261230000002", company="비상장사", market="E")
    dart.file("20261230900003", company="스코넥", report="주권매매거래정지", market="K")
    [doc] = filings(AT)
    assert doc["title"] == "(코스닥)스코넥 - 주권매매거래정지"
    assert {asked["corp_cls"] for asked in dart.lists} == {"Y", "K"} and dart.reads == ["20261230900003"]


def test_every_page_of_the_day_is_read(filings, dart):
    dart.file("20261230800001")
    for number in range(2, 252):
        dart.file(f"20261230800{number:03}", report="임원ㆍ주요주주특정증권등소유상황보고서")
    assert receipts(filings(AT)) == ["20261230800001"]
    assert [asked["page_no"] for asked in dart.lists if asked["corp_cls"] == "Y"] == ["1", "2", "3"]
    assert {(asked["bgn_de"], asked["end_de"]) for asked in dart.lists} == {("20261230", "20261230")}


def test_a_filing_keeps_the_time_it_was_first_seen_and_its_original_is_read_once(filings, dart):
    dart.file("20261230800001")
    filings(AT)
    dart.file("20261230800002")
    docs = filings(AT + FIVE)  # a new reader each time, as after a release
    assert {d["id"][5:]: datetime.fromisoformat(d["published_at"]) for d in docs} == {
        "20261230800002": AT + FIVE, "20261230800001": AT}
    assert dart.reads == ["20261230800001", "20261230800002"]


def test_a_filing_is_recent_for_two_hours(filings, dart):
    dart.file("20261230800001")
    filings(AT)
    assert receipts(filings(AT + timedelta(hours=2))) == ["20261230800001"]
    assert filings(AT + timedelta(hours=2, minutes=5)) == []


def test_an_original_that_is_not_there_yet_is_asked_for_again(filings, dart):
    dart.file("20261230800001", original=missing())
    assert [d["content"] for d in filings(AT)] == [""]
    dart.originals["20261230800001"] = httpx.Response(200, content=packed("20261230800001"))
    [doc] = filings(AT + FIVE)
    assert "65.3" in doc["content"] and datetime.fromisoformat(doc["published_at"]) == AT


@pytest.mark.parametrize("answer", [
    httpx.ReadTimeout("slow"), httpx.Response(500), httpx.Response(200, content=b"PK\x03\x04 cut short"),
    httpx.Response(200, content=packed("1", "가" * 600_000)),
], ids=["timeout", "server error", "broken archive", "oversize"])
def test_one_unreadable_original_does_not_hide_the_others(filings, dart, answer):
    dart.file("20261230800001")
    dart.file("20261230800002", original=answer)
    dart.file("20261230800003")
    assert {d["id"][5:]: bool(d["content"]) for d in filings(AT)} == {
        "20261230800003": True, "20261230800002": False, "20261230800001": True}


def test_slow_originals_cannot_hold_up_the_board(filings, dart, monkeypatch):
    clock = [0]
    monkeypatch.setattr(disclosures, "monotonic", lambda: clock[0])
    dart.waited = lambda: clock.__setitem__(0, clock[0] + 6)
    for number in range(12):
        dart.file(f"202612308000{number:02}")
    first = filings(AT)
    assert len(first) == 12 and clock[0] <= 36
    assert 0 < sum(bool(d["content"]) for d in first) < 12
    filings(AT + FIVE)
    assert all(d["content"] for d in filings(AT + 2 * FIVE)) and len(dart.reads) == 12


def test_a_day_without_filings_is_a_successful_read(filings):
    assert filings(AT) == []


@pytest.mark.parametrize("refusal,reason", [
    (httpx.Response(200, json={"status": "010", "message": "등록되지 않은 인증키입니다."}), "010"),
    (httpx.Response(200, json={"status": "020", "message": "요청 제한을 초과하였습니다."}), "020"),
    (httpx.Response(302, headers={"location": "https://opendart.fss.or.kr/error1.html"}), "302"),
    (httpx.Response(503), "503"), (httpx.Response(200, text="<html>점검 중입니다</html>"), "list"),
])
def test_a_refused_list_fails_the_read_and_never_shows_the_key(filings, dart, refusal, reason, caplog):
    dart.file("20261230800001")
    dart.refusal = refusal
    with caplog.at_level(logging.DEBUG), pytest.raises(disclosures.Unavailable, match=reason) as failure:
        filings(AT)
    assert KEY not in "".join(traceback.format_exception(failure.value)) and KEY not in caplog.text


def test_a_successful_read_never_logs_the_key(filings, dart, caplog):
    dart.file("20261230800001")
    with caplog.at_level(logging.DEBUG):
        assert filings(AT)
    assert KEY not in caplog.text


@pytest.mark.parametrize("content", [None, "", "\n"])
def test_without_a_key_nothing_is_asked(company, tmp_path, content):
    def refuse(request):
        raise AssertionError("asked without a key")

    if content is not None:
        company.settings.dart_api_key_file = tmp_path / "dart_api_key"
        company.settings.dart_api_key_file.write_text(content)
    with pytest.raises(disclosures.Unavailable, match="key"):
        disclosures.Filings(company, transport=httpx.MockTransport(refuse)).recent(AT)


def test_filings_are_kept_for_a_week(company, filings, dart):
    def kept():
        with company.db.transaction() as conn:
            return conn.execute("SELECT count(*) AS n FROM market_desk_filings").fetchone()["n"]

    dart.file("20261230800001")
    filings(AT)
    filings(AT + timedelta(days=6))
    assert kept() == 1
    filings(AT + timedelta(days=8))
    assert kept() == 0


class Board:
    def __init__(self):
        self.value = None

    def market(self):
        return {"version": 1, "trade_date": "2026-12-30", "observed_at": AT.isoformat(), "quote_delay_minutes": 20,
                "large_companies": [], "moves": []}

    def write(self, value, name="board.json"):
        self.value = value


@pytest.fixture
def desk(company, filings):
    clock, board = [AT], Board()
    desk = MarketDesk(company, AsyncMock(), board, filings=filings, clock=lambda: clock[0])

    async def tick(hour, minute=0, day=30):
        clock[0] = datetime(2026, 12, day, hour, minute, tzinfo=KST)
        await desk.tick()
        return board.value

    return tick


async def test_a_filing_before_the_open_is_listed_at_the_open_with_the_time_it_came(desk, dart):
    dart.file("20261230800001")
    assert (await desk(6, 55))["filings_at"] is None and not dart.lists
    early = await desk(8, 10)
    assert early["issues"] == [] and early["news"] == []
    assert datetime.fromisoformat(early["filings_at"]).astimezone(KST).strftime("%H:%M") == "08:10"
    [issue] = (await desk(9, 0))["news"]
    assert issue["headline"].startswith("(유가)한전산업 - ")
    assert datetime.fromisoformat(issue["sources"][0]["published_at"]).astimezone(KST).strftime("%H:%M") == "08:10"


async def test_a_filing_pushed_out_of_the_newest_news_stays_for_a_day(desk, dart, monkeypatch):
    def companies(board):
        return [item["headline"].removeprefix("(유가)").split(" - ")[0] for item in board["news"]]

    monkeypatch.setattr(store, "NEWS_LIMIT", 1)
    dart.file("20261230800001", company="먼저전자")
    await desk(10, 0)
    dart.file("20261230800002", company="나중전자")
    assert companies(await desk(11, 0)) == ["나중전자", "먼저전자"]
    assert companies(await desk(9, 55, day=31)) == ["나중전자", "먼저전자"]
    assert companies(await desk(10, 5, day=31)) == ["나중전자"]


def test_only_the_last_days_filings_stay_behind_the_newest_news():
    def item(hours, kind="filing", report="단일판매ㆍ공급계약체결"):
        return {"kind": kind, "headline": "(유가)한전산업 - " + report, "published_at": (AT - timedelta(hours=hours)).isoformat()}

    front, filing = [item(1, "news")] * store.NEWS_LIMIT, item(23)
    behind = [item(2, "news"), filing, item(23, report="[기재정정]단일판매ㆍ공급계약체결"), item(25)]
    assert store.newest(front + behind, AT) == front + [filing]


async def test_the_board_tells_the_last_read_from_the_last_try(desk, dart, caplog):
    def told(board):
        return [board[k] and datetime.fromisoformat(board[k]).astimezone(KST).strftime("%H:%M")
                for k in ("filings_at", "filings_tried_at")]

    assert told(await desk(10, 0)) == ["10:00", "10:00"]
    dart.refusal = httpx.Response(200, json={"status": "020", "message": "요청 제한을 초과하였습니다."})
    assert told(await desk(10, 5)) == ["10:00", "10:05"]
    assert "020" in caplog.text
    # Nothing is read after the close, so an evening round changes neither.
    assert told(await desk(19, 0)) == ["10:00", "10:05"]


async def test_a_desk_without_a_key_still_publishes_the_rest(company):
    board = Board()
    await MarketDesk(company, AsyncMock(), board, clock=lambda: AT).tick()
    assert board.value["filings_at"] is None and datetime.fromisoformat(board.value["filings_tried_at"]) == AT
