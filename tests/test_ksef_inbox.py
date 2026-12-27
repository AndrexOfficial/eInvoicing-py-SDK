"""Le fatture ricevute da KSeF, contro un KSeF finto che applica le regole scritte.

Il server finto è quello di ``test_ksef_transport``: qui in più tiene un archivio e
risponde come l'OpenAPI 2.11.1 (``/invoices/query/metadata`` e ``/invoices/ksef/{numero}``).
Rifiuta ciò che il Ministero rifiuterebbe: un periodo di più di 100 giorni, un istante
senza fuso, una pagina fuori misura.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
from datetime import UTC, date, datetime, timedelta

import httpx
import pytest

from einvoice.errors import ProviderError
from test_ksef_transport import KSEF_NUMBER, SAMPLES, FakeKsef, _rendered, _transport


def _hash(content: bytes) -> str:
    return base64.b64encode(hashlib.sha256(content).digest()).decode()


def _number(position: int) -> str:
    return f"5265877635-20260901-{position:012X}-00"


class Archive(FakeKsef):
    """KSeF con delle fatture dentro: ``dates`` sono i loro momenti di salvataggio."""

    def __init__(self, dates: list[datetime]):
        super().__init__()
        self.content = _rendered().content
        self.dates = sorted(dates)
        self.asked: list[tuple[dict, dict]] = []
        self.most = 10_000
        self.behind = timedelta(minutes=2)
        self.damaged = False
        self.missing: set[str] = set()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/v2")
        if path == "/invoices/query/metadata":
            return self._list(json.loads(request.content), dict(request.url.params))
        if path.startswith("/invoices/ksef/"):
            return self._file(path.rpartition("/")[2], request)
        return super().__call__(request)

    def _list(self, body: dict, query: dict) -> httpx.Response:
        self.asked.append((body, query))
        period, now = body["dateRange"], datetime.now(UTC)
        start = datetime.fromisoformat(period["from"])
        end = datetime.fromisoformat(period["to"]) if "to" in period else now
        size, page = int(query["pageSize"]), int(query["pageOffset"])
        assert start.tzinfo and end.tzinfo and end - start <= timedelta(days=100)
        assert 10 <= size <= 250 and query["sortOrder"] == "Asc" and period["dateType"] == "PermanentStorage"
        found = [n for n, at in enumerate(self.dates) if start <= at <= end]
        kept, seen = found[:self.most][page * size:(page + 1) * size], (page + 1) * size
        return httpx.Response(200, json={
            "hasMore": len(found) > min(seen, self.most), "isTruncated": len(found) > self.most <= seen,
            "permanentStorageHwmDate": min(end, now - self.behind).isoformat(),
            "invoices": [{
                "ksefNumber": _number(n), "invoiceNumber": f"FV/{n}", "issueDate": "2026-09-01",
                "invoicingDate": self.dates[n].isoformat(),
                "acquisitionDate": (self.dates[n] - timedelta(seconds=5)).isoformat(),
                "permanentStorageDate": self.dates[n].isoformat(),
                "seller": {"nip": "5265877635", "name": "Dostawca"},
                "buyer": {"identifier": {"type": "Nip", "value": "5260001246"}}} for n in kept]})

    def _file(self, number: str, request: httpx.Request) -> httpx.Response:
        assert request.headers["Accept"] == "application/xml"
        if number in self.missing:
            return httpx.Response(400, json={"exception": {"exceptionDetailList": [{
                "exceptionCode": 21165,
                "exceptionDescription": "Faktura o podanym numerze KSeF nie jest jeszcze dostępna."}]}})
        return httpx.Response(200, content=self.content[:-20] if self.damaged else self.content, headers={
            "Content-Type": "application/xml", "x-ms-meta-hash": _hash(self.content),
            "x-ms-meta-acquisition-date": "2026-09-01T10:00:00.1234567+02:00"})


def _back(**ago: float) -> datetime:
    return datetime.now(UTC) - timedelta(**ago)


async def _all(documents) -> list:
    return [document async for document in documents]


def _numbers(documents) -> list[str]:
    return [document.provider_id for document in documents]


def test_the_list_is_of_what_the_company_bought_from_the_oldest():
    server = Archive([_back(days=2), _back(days=5)])
    page = asyncio.run(_transport(server).list_received())
    body, query = server.asked[0]
    assert body["subjectType"] == "Subject2", "il compratore"
    assert "to" not in body["dateRange"], "fino ad adesso, sull'orologio di KSeF"
    assert query == {"sortOrder": "Asc", "pageOffset": "0", "pageSize": "100"}
    first = page.documents[0]
    assert _numbers(page) == [_number(0), _number(1)]
    assert (first.number, first.sender, first.issued_on) == ("FV/0", "5265877635", date(2026, 9, 1))
    assert first.received_at == server.dates[0] - timedelta(seconds=5), "quando ha avuto il numero"
    assert (first.sdi_id, first.filename) == (_number(0), f"{_number(0)}.xml")
    assert page.next is None and "30 giorni" in page.message
    assert _back(minutes=3) < page.complete_until < _back(minutes=1)


def test_another_role_is_asked_for_by_name():
    server = Archive([])
    asyncio.run(_transport(server, subject_type="Subject3", lookback_days=3).list_received())
    period = server.asked[0][0]
    assert period["subjectType"] == "Subject3"
    assert abs(datetime.fromisoformat(period["dateRange"]["from"]) - _back(days=3)) < timedelta(minutes=1)


def test_the_pages_keep_their_size():
    server = Archive([_back(hours=100 - n) for n in range(25)])
    transport = _transport(server)
    first = asyncio.run(transport.list_received(limit=3))
    second = asyncio.run(transport.list_received(after=first.next, limit=200))
    third = asyncio.run(transport.list_received(after=second.next))
    assert [len(page) for page in (first, second, third)] == [10, 10, 5], "dieci è il minimo di KSeF"
    assert [query["pageOffset"] for _body, query in server.asked] == ["0", "1", "2"]
    assert third.next is None
    assert len({body["dateRange"]["from"] for body, _query in server.asked}) == 1
    asyncio.run(transport.list_received(limit=5000))
    assert server.asked[-1][1]["pageSize"] == "250"


def test_a_list_cut_short_starts_again_from_the_last_one():
    server = Archive([_back(hours=100 - n) for n in range(35)])
    server.most = 20
    found = asyncio.run(_all(_transport(server).received(since=_back(days=20))))
    assert _numbers(found) == [_number(n) for n in range(35)], "tutte, e una volta sola"
    starts = [body["dateRange"]["from"] for body, _query in server.asked]
    assert server.dates[19].isoformat() in starts


def test_a_list_cut_short_without_a_date_is_an_error():
    server = Archive([_back(hours=100 - n) for n in range(15)])
    server.most = 10
    listed = server._list

    def without_dates(body, query):
        answer = listed(body, query).json()
        for item in answer["invoices"]:
            del item["permanentStorageDate"]
        return httpx.Response(200, json=answer)

    server._list = without_dates
    with pytest.raises(ProviderError, match=r"10\.000"):
        asyncio.run(_transport(server).list_received())


def test_a_long_period_is_asked_in_pieces_without_a_gap():
    server = Archive([_back(days=days) for days in (389, 299, 296, 200, 98, 1)])
    since = _back(days=390)
    found = asyncio.run(_all(_transport(server).received(since=since)))
    assert _numbers(found) == [_number(n) for n in range(6)]
    periods = [body["dateRange"] for body, _query in server.asked]
    assert len(periods) == 4 and datetime.fromisoformat(periods[0]["from"]) == since
    assert [one["to"] for one in periods[:-1]] == [one["from"] for one in periods[1:]]
    assert "to" not in periods[-1]


def test_a_day_begins_before_midnight_in_poland():
    server = Archive([])
    asyncio.run(_transport(server).list_received(since=date(2026, 12, 1)))
    start = datetime.fromisoformat(server.asked[0][0]["dateRange"]["from"])
    assert start <= datetime(2026, 11, 30, 23, 0, tzinfo=UTC)


@pytest.mark.parametrize("mark", ["2", "2026-12-01~0~100", "2026-12-01T00:00:00+00:00~-1~100", "a~b~c", "~~"])
def test_a_page_is_continued_with_its_own_mark(mark):
    with pytest.raises(ValueError, match="after"):
        asyncio.run(_transport(Archive([])).list_received(after=mark))


def test_a_list_that_promises_more_and_gives_nothing_ends():
    server = Archive([])
    server._list = lambda body, query: httpx.Response(200, json={
        "hasMore": True, "isTruncated": False, "invoices": []})
    assert asyncio.run(_all(_transport(server).received())) == []


@pytest.mark.parametrize("answer", [{}, {"invoices": None}, {"invoices": [{"id": 1}]}, []])
def test_an_answer_without_the_list_does_not_say_there_is_nothing(answer):
    server = Archive([])
    server._list = lambda body, query: httpx.Response(200, json=answer)
    with pytest.raises(ProviderError):
        asyncio.run(_transport(server).list_received())


def test_a_file_is_checked_against_its_hash():
    server = Archive([_back(days=1)])
    transport = _transport(server)
    found = asyncio.run(transport.fetch_received(_number(0)))
    assert found.content == server.content and found.invoices()[0].number
    assert found.received_at == datetime(2026, 9, 1, 8, 0, 0, 123456, tzinfo=UTC)
    server.damaged = True
    with pytest.raises(ProviderError, match="non è intero"):
        asyncio.run(transport.fetch_received(_number(0)))


def test_one_not_ready_yet_does_not_hide_the_others():
    server = Archive([_back(days=2), _back(days=1)])
    server.missing = {_number(0)}
    first, second = asyncio.run(_all(_transport(server).received()))
    assert first.content is None and "21165" in first.problem and first.number == "FV/0"
    assert second.content == server.content and not second.problem


def test_the_receipt_of_a_sent_invoice_is_its_upo():
    server = FakeKsef()
    transport = _transport(server)
    server.invoice_code = 150
    assert asyncio.run(transport.fetch_evidence("s/i")) == [], "non ha ancora il numero"
    server.invoice_code = 440
    assert asyncio.run(transport.fetch_evidence("s/i")) == [], "rifiutata"
    server.invoice_code = 200
    proof, = asyncio.run(transport.fetch_evidence("s/i"))
    assert proof.content == (SAMPLES / "upo-faktura-kontekst-id-nip.xml").read_bytes()
    assert (proof.kind, proof.provider_id, proof.filename) == ("receipt", "s/i", f"UPO-{KSEF_NUMBER}.xml")


def test_what_ksef_can_do():
    transport = _transport(FakeKsef())
    assert transport.operations == {"send", "status", "recover", "access", "receive", "evidence"}
