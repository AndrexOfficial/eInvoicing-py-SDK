"""Ciò che arriva: le fatture dei fornitori, le prove dell'autorità, le risposte.

Le richieste sono quelle che partirebbero e le risposte sono scritte a mano: qui si
prova come l'hub compone le une e legge le altre. Di fronte al simulatore, con le forme
dei fornitori, ci pensa ``simulator/test_sim_inbound.py``.
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import zipfile
import zlib
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest

from einvoice.errors import (
    CredentialsRejected,
    NotSupported,
    ProviderConfigError,
    ProviderError,
    ProviderUnreachable,
    ValidationError,
)
from einvoice.pdf import invoice_pdf
from einvoice.transport import PROVIDER_PRESETS, TransportConfig, transport_for_provider
from einvoice.transport._hub_inbound import document_bytes, filled_path, moment, on_day
from einvoice.transport.base import Transport
from einvoice.transport.generic_hub import GenericHubTransport
from einvoice.transport.inbound import (
    EVIDENCE_KINDS,
    OPERATIONS,
    RESPONSES,
    Evidence,
    ReceivedDocument,
    ReceivedPage,
    invoices_in,
)
from einvoice.transport.presets.facts import (
    EvidenceCalls,
    EvidenceShape,
    InboxCalls,
    InboxShape,
    ResponseCalls,
    ResponseShape,
)
from einvoice.transport.presets.model import _hub
from test_signer import PASSPHRASE, _make_p12
from wire_tools import ScriptedWire, lost, ok, sale

LIVE = "https://api.fornitore.example/v1"
READ = {"source": "https://docs.fornitore.example/api", "verified_on": "2026-12-26"}
INBOX = {"path": "/received?page={page}&size={limit}", "file_path": "/received/{id}/file"}
XML = sale()[0].content
UBL = sale(renderer="ubl")[0].content


def _hub_for(wire: Any, **extra: Any) -> GenericHubTransport:
    config = {name: extra.pop(name) for name in ("company_id", "api_key") if name in extra}
    return GenericHubTransport(TransportConfig(**{
        "name": "prova", "base_url": LIVE, "api_key": "chiave-api", "environment": "production",
        "wire": wire, "extra": extra, **config}))


def _run(work: Any) -> Any:
    return asyncio.run(work)


def _list(wire: ScriptedWire, inbox: dict[str, Any] | None = None, *, company_id: str | None = None,
          **asked: Any) -> ReceivedPage:
    return _run(_hub_for(wire, inbox={**INBOX, **(inbox or {})}, company_id=company_id).list_received(**asked))


def _query(wire: ScriptedWire, index: int = -1) -> dict[str, list[str]]:
    return parse_qs(wire.seen[index].url.query.decode(), keep_blank_values=True)


async def _all(documents: Any) -> list[ReceivedDocument]:
    return [document async for document in documents]


def _file(content: bytes = XML, name: str = "IT01234567897_00001.xml") -> httpx.Response:
    return httpx.Response(200, content=content, headers={
        "Content-Type": "application/xml", "Content-Disposition": f'attachment; filename="{name}"'})


def _zip(**files: bytes) -> bytes:
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w") as archive:
        for name, content in files.items():
            archive.writestr(name.replace("__", "."), content)
    return packed.getvalue()


# ── l'elenco ───────────────────────────────────────────────────────────────


def test_a_page_says_what_the_provider_says():
    wire = ScriptedWire(ok({"result": {"docs": [{
        "uuid": 7, "file": "../IT01234567897_00001.xml", "when": "2026-12-20T08:30:00+01:00",
        "from": "IT01234567897", "num": "12/A", "day": "2026-12-19", "sdi": 9001, "read": False}]}}))
    page = _list(wire, {
        "items": "result.docs", "id_field": "uuid", "filename_field": "file", "at_field": "when",
        "sender_field": "from", "number_field": "num", "date_field": "day", "sdi_id_field": "sdi",
        "confirmed_field": "read"})
    assert page.environment == "production" and page.next is None and len(page) == 1
    found = page.documents[0]
    assert (found.transport, found.provider_id, found.filename) == ("prova", "7", "IT01234567897_00001.xml")
    assert found.received_at == datetime(2026, 12, 20, 7, 30, tzinfo=UTC)
    assert (found.sender, found.number, found.issued_on, found.sdi_id) == (
        "IT01234567897", "12/A", date(2026, 12, 19), "9001")
    assert found.confirmed is False and found.content is None and found.real is True
    assert found.raw["uuid"] == 7
    assert _query(wire) == {"page": ["1"], "size": ["100"]}


def test_a_field_the_provider_does_not_give_is_not_invented():
    found = _list(ScriptedWire(ok([{"id": "A"}]))).documents[0]
    assert (found.filename, found.received_at, found.sender, found.number, found.issued_on, found.sdi_id,
            found.confirmed) == ("", None, None, None, None, None, None)


@pytest.mark.parametrize("answer", [{"message": "ok"}, {"items": 3}, {"items": {"altro": 1}, "data": []}])
def test_an_answer_without_the_list_is_not_an_empty_one(answer):
    """Un indirizzo sbagliato che risponde 200 direbbe «non è arrivato niente» per sempre."""
    if isinstance(answer.get("items"), dict):  # un oggetto solo vale per un elenco di uno: qui è senza id
        with pytest.raises(ProviderError, match="senza identificativo"):
            _list(ScriptedWire(ok(answer)), {"items": "items"})
        return
    with pytest.raises(ProviderError, match="non porta l'elenco"):
        _list(ScriptedWire(ok(answer)), {"items": "items"})


@pytest.mark.parametrize("reply", [
    httpx.Response(204), ok([]), ok({"data": []}), ok({"data": None})])
def test_nothing_arrived(reply):
    assert len(_list(ScriptedWire(reply))) == 0


def test_a_provider_that_says_in_words_that_there_is_nothing():
    shape = {"items": "messages", "empty_when": {"error": "no messages"}}
    assert len(_list(ScriptedWire(ok({"error": "there are no messages in 7 days"})), shape)) == 0
    with pytest.raises(ProviderError, match="non porta l'elenco"):
        _list(ScriptedWire(ok({"error": "wrong company"})), shape)


def test_only_the_documents_received_are_kept():
    wire = ScriptedWire(ok([{"id": "A", "type": "IN"}, {"id": "B", "type": "OUT"}, {"id": "C", "type": "IN"}]))
    assert [d.provider_id for d in _list(wire, {"only": {"type": "IN"}})] == ["A", "C"]


def test_a_document_without_identifier_is_an_error():
    with pytest.raises(ProviderError, match="senza identificativo"):
        _list(ScriptedWire(ok([{"number": "7"}])))


def test_a_list_in_xml():
    body = (b'<?xml version="1.0"?><messages xmlns="urn:x"><message id="5" name="a.xml"/>'
            b'<message id="6" name="b.xml"/></messages>')
    shape = {"items": "message", "filename_field": "name"}
    page = _list(ScriptedWire(httpx.Response(200, content=body, headers={"Content-Type": "application/xml"})),
                 shape)
    assert [(d.provider_id, d.filename) for d in page] == [("5", "a.xml"), ("6", "b.xml")]
    one = b'<messages xmlns="urn:x"><message id="5" name="a.xml"/></messages>'
    assert len(_list(ScriptedWire(httpx.Response(200, content=one)), shape)) == 1


# ── le pagine ──────────────────────────────────────────────────────────────


def test_pages_by_number_go_on_while_they_are_full():
    wire = ScriptedWire(ok([{"id": "1"}, {"id": "2"}]), ok([{"id": "3"}]))
    hub = _hub_for(wire, inbox={**INBOX, "page_size": 2, "first_page": 0})
    first = _run(hub.list_received())
    assert first.next == "1" and _query(wire)["page"] == ["0"]
    last = _run(hub.list_received(after=first.next))
    assert last.next is None and _query(wire)["page"] == ["1"]


def test_pages_by_position():
    wire = ScriptedWire(ok([{"id": "1"}, {"id": "2"}]), ok([]))
    hub = _hub_for(wire, inbox={**INBOX, "path": "/received?skip={offset}&take={limit}", "page_size": 2})
    first = _run(hub.list_received())
    assert first.next == "2" and _query(wire) == {"skip": ["0"], "take": ["2"]}
    assert _run(hub.list_received(after="2")).next is None and _query(wire)["skip"] == ["2"]


def test_pages_by_the_mark_of_the_provider():
    wire = ScriptedWire(ok({"data": [{"id": "1"}], "next": "a/b c"}), ok({"data": [{"id": "2"}], "next": None}))
    hub = _hub_for(wire, inbox={**INBOX, "path": "/received?cursor={cursor}", "next_field": "next"})
    first = _run(hub.list_received())
    assert first.next == "a/b c" and wire.seen[0].url.query == b""  # senza segno il parametro non parte
    assert _run(hub.list_received(after=first.next)).next is None
    assert _query(wire) == {"cursor": ["a/b c"]}


def test_a_mark_that_looks_like_a_path_is_still_a_mark():
    wire = ScriptedWire(ok({"data": [], "next": None}))
    hub = _hub_for(wire, inbox={**INBOX, "path": "/received?cursor={cursor}", "next_field": "next"})
    _run(hub.list_received(after="/etc/x"))
    assert wire.seen[0].url.path == "/v1/received" and _query(wire) == {"cursor": ["/etc/x"]}


def test_the_link_to_the_next_page_is_followed_on_the_same_service():
    wire = ScriptedWire(ok({"data": [{"id": "1"}], "links": {"next": f"{LIVE}/received?from=1"}}), ok([]))
    hub = _hub_for(wire, inbox={**INBOX, "next_field": "links.next"})
    first = _run(hub.list_received())
    assert first.next == "/received?from=1"
    _run(hub.list_received(after=first.next))
    assert str(wire.seen[1].url) == f"{LIVE}/received?from=1"


@pytest.mark.parametrize("link", ["https://altrove.example/v1/received?from=1",
                                  "https://api.fornitore.example/admin?from=1",
                                  "http://api.fornitore.example/v1/received?from=1",
                                  "//altrove.example/v1/received"])
def test_a_link_to_another_service_does_not_get_the_credentials(link):
    wire = ScriptedWire(ok({"data": [{"id": "1"}], "next": link}))
    with pytest.raises(ProviderError, match="altro servizio"):
        _list(wire, {"next_field": "next"})
    assert len(wire.seen) == 1


def test_a_provider_that_says_if_there_is_more():
    wire = ScriptedWire(ok({"data": [{"id": "1"}], "more": True}), ok({"data": [{"id": "2"}], "more": False}))
    hub = _hub_for(wire, inbox={**INBOX, "more_field": "more"})
    assert _run(hub.list_received()).next == "2"  # la pagina non è piena, e ce n'è un'altra
    assert _run(hub.list_received(after="2")).next is None


def test_a_page_asked_smaller():
    wire = ScriptedWire(ok([{"id": "1"}]), ok([]))
    hub = _hub_for(wire, inbox={**INBOX, "page_size": 50})
    assert _run(hub.list_received(limit=1)).next == "2" and _query(wire)["size"] == ["1"]
    _run(hub.list_received(limit=500))
    assert _query(wire)["size"] == ["50"]  # più di così il fornitore non ne dà


# ── da quando ──────────────────────────────────────────────────────────────


def test_since_as_the_provider_writes_it():
    path = "/r?d={since}&t={since_at}&ms={since_ms}&n={days}&to={until}"
    wire = ScriptedWire(ok([]), ok([]))
    shape = {"path": path, "time_format": "%d/%m/%Y %H:%M"}
    since = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=2)
    _list(wire, shape, since=since)
    asked = _query(wire)
    assert asked["d"] == [since.date().isoformat()] and asked["t"] == [since.strftime("%d/%m/%Y %H:%M")]
    assert asked["ms"] == [str(int(since.timestamp() * 1000))] and asked["n"] == ["3"]
    _list(wire, shape)  # senza, i parametri che parlano di quando non partono
    assert set(_query(wire)) == {"to"}


def test_a_provider_that_cannot_filter_by_date_is_filtered_here():
    wire = ScriptedWire(ok([{"id": "A", "at": "2026-12-01T10:00:00Z"}, {"id": "B", "at": "2026-12-20T10:00:00Z"},
                            {"id": "C"}]))
    kept = _list(wire, {"at_field": "at"}, since=date(2026, 12, 10))
    assert [d.provider_id for d in kept] == ["B", "C"]  # di C non si sa quando: non si nasconde


def test_a_provider_that_wants_a_period():
    wire = ScriptedWire(ok([]))
    page = _list(wire, {"path": "/r?days={days}", "default_days": 7, "max_days": 60})
    assert _query(wire) == {"days": ["7"]} and "gli ultimi 7 giorni" in page.message


@pytest.mark.parametrize("mark", ["{page}", "{offset}"])
def test_the_pages_of_a_period_keep_its_beginning(mark, monkeypatch):
    """Contato da adesso a ogni pagina il periodo si sposterebbe, e a cavallo fra due pagine si salterebbe una voce."""
    wire = ScriptedWire(ok([{"id": "1"}, {"id": "2"}]), ok([{"id": "3"}, {"id": "4"}]), ok([]))
    hub = _hub_for(wire, inbox={**INBOX, "path": f"/r?at={{since_ms}}&from={mark}", "page_size": 2, "default_days": 7})
    now, asked, after = datetime(2026, 12, 27, 9, tzinfo=UTC), [], None
    for later in range(3):
        monkeypatch.setattr(hub, "_now", lambda later=later: now + timedelta(minutes=later))
        after = _run(hub.list_received(after=after)).next
        asked.append(_query(wire))
    assert len({one["at"][0] for one in asked}) == 1 and after is None
    assert [one["from"] for one in asked] == ([["1"], ["2"], ["3"]] if mark == "{page}" else [["0"], ["2"], ["4"]])


def test_a_provider_that_does_not_go_that_far_back_says_so():
    wire = ScriptedWire(ok([]))
    page = _list(wire, {"path": "/r?days={days}", "max_days": 60},
                 since=datetime.now(UTC) - timedelta(days=200))
    assert _query(wire) == {"days": ["60"]} and "va indietro di 60 giorni" in page.message


# ── gli istanti e i valori ─────────────────────────────────────────────────


@pytest.mark.parametrize(("value", "written", "offset", "expected"), [
    ("2026-12-20T08:30:00Z", "", None, datetime(2026, 12, 20, 8, 30, tzinfo=UTC)),
    ("2026-12-20T08:30:00", "", None, datetime(2026, 12, 20, 8, 30, tzinfo=UTC)),
    ("2026-12-20T08:30:00", "", 1, datetime(2026, 12, 20, 7, 30, tzinfo=UTC)),
    ("2026-07-20T08:30:00", "", 1, datetime(2026, 7, 20, 6, 30, tzinfo=UTC)),
    ("202612200830", "%Y%m%d%H%M", 2, datetime(2026, 12, 20, 6, 30, tzinfo=UTC)),
    (1_766_219_400, "", None, datetime(2025, 12, 20, 8, 30, tzinfo=UTC)),
    ("1766219400000", "", None, datetime(2025, 12, 20, 8, 30, tzinfo=UTC)),
    ("ieri", "", None, None), ("", "", None, None), (None, "", None, None), (True, "", None, None),
    ("2026-13-40", "", None, None), ("99999999999999999999", "", None, None)])
def test_a_moment(value, written, offset, expected):
    assert moment(value, written, offset) == expected


@pytest.mark.parametrize(("value", "expected"), [
    ("2026-12-20", date(2026, 12, 20)), ("2026-12-20T10:00:00Z", date(2026, 12, 20)),
    ("20/12/2026", date(2026, 12, 20)), ("20.12.2026", date(2026, 12, 20)), ("20261220", date(2026, 12, 20)),
    ("", None), (None, None), ("x", None)])
def test_a_day(value, expected):
    assert on_day(value) == expected


@pytest.mark.parametrize(("path", "values", "expected"), [
    ("/a/{id}", {"id": "x/y z"}, "/a/x%2Fy%20z"),
    ("/a?b={since}&c=1", {}, "/a?c=1"), ("/a?b={since}", {}, "/a"),
    ("/a?b={since}&c={limit}", {"limit": "5"}, "/a?c=5"),
    ("/a?flow=in&b={since_at}", {"since_at": "2026-12-20T00:00:00+00:00"},
     "/a?flow=in&b=2026-12-20T00%3A00%3A00%2B00%3A00")])
def test_a_path_is_filled(path, values, expected):
    assert filled_path(path, values) == expected


# ── il file ────────────────────────────────────────────────────────────────


def test_the_file_as_it_arrived():
    wire = ScriptedWire(_file(name="IT01234567897_00001.xml"))
    found = _run(_hub_for(wire, inbox=INBOX).fetch_received("a/1"))
    assert found.content == XML and found.filename == "IT01234567897_00001.xml"
    assert found.environment == "production" and wire.seen[0].url.raw_path == b"/v1/received/a%2F1/file"
    assert [invoice.number for invoice in found.invoices()] == ["2026/0007"] and not found.signed


@pytest.mark.parametrize("written", [
    base64.b64encode(XML).decode(), base64.encodebytes(XML).decode(), XML.decode()])
def test_the_file_inside_a_field(written):
    wire = ScriptedWire(ok({"doc": {"xml": written, "name": "a.xml", "n": "7"}, "id": 3}))
    shape = {**INBOX, "file_field": "doc.xml", "filename_field": "doc.name", "number_field": "doc.n",
             "file_accept": "application/json"}
    found = _run(_hub_for(wire, inbox=shape).fetch_received("3"))
    assert (found.content, found.filename, found.number) == (XML, "a.xml", "7")
    assert wire.seen[0].headers["Accept"] == "application/json"


def test_a_signed_file_inside_a_field_keeps_its_bytes():
    """Il base64 di una firma si riconosce anche da solo: conservato così non è il file di SdI."""
    from einvoice.signer import sign_cades

    signed = sign_cades(XML, _make_p12()[0], PASSPHRASE)
    for reply in (ok({"doc": base64.b64encode(signed).decode()}), ok({"doc": base64.encodebytes(signed).decode()})):
        found = _run(_hub_for(ScriptedWire(reply), inbox={**INBOX, "file_field": "doc"}).fetch_received("3"))
        assert found.content == signed and found.signed and found.xml == XML


def test_a_file_that_is_a_string_in_json():
    wire = ScriptedWire(ok(base64.b64encode(XML).decode()))
    assert _run(_hub_for(wire, inbox=INBOX).fetch_received("3")).content == XML


@pytest.mark.parametrize(("content", "suffix"), [
    (XML, ".xml"), (_zip(a__xml=XML), ".zip"), (b"%PDF-1.7 ...", ".pdf")])
def test_a_file_without_a_name_gets_one(content, suffix):
    wire = ScriptedWire(httpx.Response(200, content=content))
    assert _run(_hub_for(wire, inbox=INBOX).fetch_received("abc/1")).filename.endswith(suffix)


@pytest.mark.parametrize("reply", [
    httpx.Response(200, content=b"<!DOCTYPE html><html><body>Accedi</body></html>"),
    httpx.Response(200, content=b"<html><body>Accedi</body></html>"), ok({"error": "not found"}),
    httpx.Response(200, content=b""), httpx.Response(200, content=b"ciao")])
def test_what_is_not_a_document_is_an_error(reply):
    """Un errore scritto con un 200, archiviato come fattura, si scoprirebbe mesi dopo."""
    with pytest.raises(ProviderError, match="non porta un documento"):
        _run(_hub_for(ScriptedWire(reply), inbox=INBOX).fetch_received("1"))


def test_a_field_without_the_file_does_not_show_the_rest_of_the_document():
    wire = ScriptedWire(ok({"xml": None, "status": "PENDING"}))
    with pytest.raises(ProviderError, match="non porta un documento") as error:
        _run(_hub_for(wire, inbox={**INBOX, "file_field": "xml"}).fetch_received("1"))
    assert error.value.raw == {"status": "PENDING"}


@pytest.mark.parametrize("value", [None, 7, "", "  ", b"", {"a": 1}, "bm9uIMOoIHVuIGRvY3VtZW50bw==", '"rotto'])
def test_bytes_that_are_not_a_document(value):
    assert document_bytes(value) is None


# ── confermare ─────────────────────────────────────────────────────────────


def test_a_document_is_confirmed_as_the_provider_wants():
    shape = {**INBOX, "confirm_path": "/received/{id}", "confirm_method": "PATCH",
             "confirm_body": {"read": True, "ids": ["{id}"], "company": "{company_id}"}}
    wire = ScriptedWire(httpx.Response(204))
    _run(_hub_for(wire, inbox=shape).confirm_received("7"))
    assert wire.calls == ["PATCH /v1/received/7"] and wire.body() == {"read": True, "ids": ["7"]}


def test_a_confirmation_without_a_body():
    wire = ScriptedWire(ok())
    _run(_hub_for(wire, inbox={**INBOX, "confirm_path": "/received/{id}/ack"}).confirm_received("7"))
    assert wire.calls == ["POST /v1/received/7/ack"] and wire.seen[0].content == b""


def test_a_confirmation_lost_on_the_way_can_be_repeated():
    """Non è un invio: non resta il dubbio di due fatture."""
    hub = _hub_for(ScriptedWire(lost()), inbox={**INBOX, "confirm_path": "/received/{id}/ack"})
    with pytest.raises(ProviderUnreachable):
        _run(hub.confirm_received("7"))


def test_where_reading_already_marks():
    wire = ScriptedWire()
    hub = _hub_for(wire, inbox={**INBOX, "marks_on_read": True})
    _run(hub.confirm_received("7"))
    assert not wire.seen and "confirm" in hub.operations


def test_where_there_is_no_mark():
    hub = _hub_for(ScriptedWire(), inbox=INBOX)
    assert "confirm" not in hub.operations
    with pytest.raises(NotSupported, match="Segna come preso"):
        _run(hub.confirm_received("7"))
    with pytest.raises(NotSupported):
        _run(_all(hub.received(confirm=True)))


@pytest.mark.parametrize("key", ["chorus_pro", "efactura_anaf", "sabis"])
def test_a_provider_that_gives_the_invoices_is_not_said_to_take_a_mark(key):
    """Questi portali danno le fatture ricevute e non hanno una conferma: l'errore non la promette."""
    transport = transport_for_provider(key, environment="simulator")
    assert "receive" in transport.operations and "confirm" not in transport.operations
    with pytest.raises(NotSupported, match="Segna come preso") as error:
        _run(transport.confirm_received("1"))
    assert "non sa ancora usarlo" not in str(error.value)


# ── uno alla volta ─────────────────────────────────────────────────────────

_ACK = {**INBOX, "confirm_path": "/received/{id}/ack", "confirmed_field": "taken", "number_field": "number"}


def test_every_document_with_its_file():
    wire = ScriptedWire(ok([{"id": "1", "number": "A"}, {"id": "2", "number": "B"}]), _file(), _file())
    found = _run(_all(_hub_for(wire, inbox={**INBOX, "number_field": "number"}).received()))
    assert [(d.provider_id, d.number, d.content == XML) for d in found] == [("1", "A", True), ("2", "B", True)]
    assert wire.calls == ["GET /v1/received", "GET /v1/received/1/file", "GET /v1/received/2/file"]


def test_one_that_cannot_be_downloaded_does_not_hide_the_others():
    wire = ScriptedWire(ok([{"id": "1", "number": "A"}, {"id": "2"}]), ok({"message": "assente"}, 404), _file())
    first, second = _run(_all(_hub_for(wire, inbox={**INBOX, "number_field": "number"}).received()))
    assert first.content is None and "404" in first.problem and first.number == "A"
    assert second.content == XML and not second.problem
    with pytest.raises(ValidationError, match="non è stato scaricato"):
        first.invoices()


@pytest.mark.parametrize(("reply", "error"), [
    (ok({"message": "no"}, 401), CredentialsRejected), (ok({"message": "no"}, 403), CredentialsRejected),
    (lost(httpx.ConnectError), ProviderUnreachable)])
def test_what_would_stop_every_document_stops_at_once(reply, error):
    wire = ScriptedWire(ok([{"id": "1"}, {"id": "2"}]), *[reply] * 9)
    with pytest.raises(error):
        _run(_all(_hub_for(wire, inbox=INBOX).received()))


def test_a_document_is_confirmed_when_the_reader_asks_for_the_next():
    wire = ScriptedWire(routes={"GET /1/file": _file(), "GET /2/file": _file(), "POST /1/ack": ok(),
                                "POST /2/ack": ok(), "GET /received": ok([{"id": "1"}, {"id": "2"}])})

    async def read() -> list[list[str]]:
        seen = []
        async for _document in _hub_for(wire, inbox=_ACK).received(confirm=True):
            seen.append([call for call in wire.calls if call.startswith("POST")])
        return seen

    assert _run(read()) == [[], ["POST /v1/received/1/ack"]]  # il primo si conferma dopo averlo usato
    assert wire.calls[-2:] == ["POST /v1/received/2/ack", "GET /v1/received"]  # e si riguarda se c'è altro


@pytest.mark.parametrize("confirm", [False, True])
def test_what_the_caller_already_has_is_not_downloaded_again(confirm):
    wire = ScriptedWire(routes={"GET /2/file": _file(), "POST /2/ack": ok(),
                                "GET /received": ok([{"id": "1"}, {"id": "2"}, {"id": "3"}])})
    found = _run(_all(_hub_for(wire, inbox=_ACK).received(confirm=confirm, skip={"1", "3", "9"})))
    assert [d.provider_id for d in found] == ["2"]
    asked = [call for call in wire.calls if call != "GET /v1/received"]
    assert asked == ["GET /v1/received/2/file", *(["POST /v1/received/2/ack"] if confirm else [])]


def test_who_stops_half_way_finds_it_again():
    wire = ScriptedWire(ok([{"id": "1"}, {"id": "2"}]), _file())

    async def read() -> None:
        async for _document in _hub_for(wire, inbox=_ACK).received(confirm=True):
            break

    _run(read())
    assert not [call for call in wire.calls if call.startswith("POST")]


def test_only_what_has_not_been_taken_yet():
    wire = ScriptedWire(ok([{"id": "1", "taken": True}, {"id": "2", "taken": False}]), _file(), ok(), ok([]))
    found = _run(_all(_hub_for(wire, inbox=_ACK).received(confirm=True)))
    assert [d.provider_id for d in found] == ["2"]


def test_a_document_that_failed_is_not_confirmed():
    wire = ScriptedWire(ok([{"id": "1"}]), ok({}, 404))
    found = _run(_all(_hub_for(wire, inbox=_ACK).received(confirm=True)))
    assert found[0].problem and not [call for call in wire.calls if call.startswith("POST")]


def test_a_queue_is_emptied_page_after_page():
    """Chi conferma sposta le pagine: si leggono tutte prima di confermare la prima."""
    waiting = [str(number) for number in range(5)]

    def answer(request: httpx.Request) -> httpx.Response:
        page = int(parse_qs(request.url.query.decode())["page"][0])
        return ok([{"id": one} for one in waiting[(page - 1) * 2:page * 2]])

    def taken(request: httpx.Request) -> httpx.Response:
        waiting.remove(request.url.path.split("/")[-2])
        return ok()

    wire = ScriptedWire(routes={"GET /file": _file(), "POST /ack": taken, "GET /received": answer})
    found = _run(_all(_hub_for(wire, inbox={**_ACK, "page_size": 2, "queue": True}).received(confirm=True)))
    assert [d.provider_id for d in found] == ["0", "1", "2", "3", "4"] and not waiting


def test_a_list_that_never_ends_ends():
    """Un fornitore che ridà sempre lo stesso segno non tiene fermo il programma."""
    wire = ScriptedWire(routes={"GET /file": _file(), "GET /received": ok({"data": [{"id": "1"}], "next": "x"})})
    shape = {**INBOX, "path": "/received?cursor={cursor}", "next_field": "next"}
    assert len(_run(_all(_hub_for(wire, inbox=shape).received()))) == 1


# ── le notifiche ───────────────────────────────────────────────────────────


def test_a_notification_that_announces_a_document():
    shape = {**INBOX, "notification_match": {"event": "invoice.received"}, "notification_id_field": "data.id"}
    hub = _hub_for(ScriptedWire(), inbox=shape)
    found = hub.parse_received({"event": "invoice.received", "data": {"id": 12}})
    assert found is not None and (found.provider_id, found.environment, found.content) == ("12", "production", None)
    assert hub.parse_received({"event": "invoice.sent", "data": {"id": 12}}) is None
    assert hub.parse_received({"event": "invoice.received", "data": {}}) is None
    assert _hub_for(ScriptedWire(), inbox=INBOX).parse_received({"event": "invoice.received"}) is None


# ── le prove ───────────────────────────────────────────────────────────────


def _evidence(wire: ScriptedWire, **shape: Any) -> list[Evidence]:
    return _run(_hub_for(wire, evidence=shape, status_path="/sent/{id}").fetch_evidence("7"))


def test_the_original_of_the_authority_is_found_through_the_status():
    archive = _zip(**{"4242__xml": XML, "semnatura_4242__xml": b"<Signature/>"})
    wire = ScriptedWire(ok({"stare": "ok", "id_descarcare": 4242}),
                        httpx.Response(200, content=archive, headers={"Content-Type": "application/zip"}))
    proof, = _evidence(wire, path="/download?id={id}", via="id_descarcare", kind="original")
    assert wire.calls == ["GET /v1/sent/7", "GET /v1/download"] and _query(wire) == {"id": ["4242"]}
    assert (proof.kind, proof.provider_id, proof.content, proof.environment) == (
        "original", "7", archive, "production")
    assert proof.filename.endswith(".zip") and proof.real


def test_no_evidence_yet():
    wire = ScriptedWire(ok({"stare": "in prelucrare"}))
    assert _evidence(wire, path="/download?id={id}", via="id_descarcare") == [] and len(wire.seen) == 1
    assert _evidence(ScriptedWire(ok({"message": "not yet"}, 404)), path="/sent/{id}/proof", not_yet=(404,)) == []
    with pytest.raises(ProviderError):
        _evidence(ScriptedWire(ok({"message": "not found"}, 404)), path="/sent/{id}/proof")


def test_more_than_one_proof():
    receipt = b"<RicevutaConsegna/>"
    wire = ScriptedWire(ok({"list": [
        {"xml": base64.b64encode(receipt).decode(), "name": "a_RC_001.xml", "at": "2026-12-20T10:00:00", "k": 1},
        {"xml": base64.b64encode(receipt).decode(), "name": "a_NE_001.xml"}]}))
    first, second = _evidence(wire, path="/sent/{id}/receipts", items="list", file_field="xml",
                              filename_field="name", at_field="at", utc_offset=1)
    assert (first.filename, first.at, first.raw) == (
        "a_RC_001.xml", datetime(2026, 12, 20, 9, 0, tzinfo=UTC), {"name": "a_RC_001.xml",
                                                                 "at": "2026-12-20T10:00:00", "k": 1})
    assert second.content == receipt and second.at is None


def test_evidence_that_is_not_a_document():
    with pytest.raises(ProviderError, match="non porta un documento"):
        _evidence(ScriptedWire(ok({"message": "ok"})), path="/sent/{id}/proof")


# ── le risposte ────────────────────────────────────────────────────────────

_ANSWERS = {"path": "/received/{id}/response", "words": {"accepted": "AP", "refused": "RE", "paid": "PD"},
            "body": {"status": "{word}", "clarification": {"code": "{reason}", "text": "{note}"},
                     "paid": {"amount": "{amount}", "on": "{date}"}, "version": 2},
            "reason_for": ("refused",)}


def _respond(wire: ScriptedWire, *said: Any, **more: Any) -> None:
    _run(_hub_for(wire, responses=_ANSWERS).send_response("7", *said, **more))


def test_a_response_with_the_words_of_the_provider():
    wire = ScriptedWire(ok(), ok())
    _respond(wire, "refused", reason="REF", note="Ordine mai fatto", on=date(2026, 12, 20))
    assert wire.calls == ["POST /v1/received/7/response"]
    assert wire.body() == {"status": "RE", "clarification": {"code": "REF", "text": "Ordine mai fatto"},
                           "paid": {"on": "2026-12-20"}, "version": 2}
    _respond(wire, "paid", amount=Decimal("1E+2"), on=date(2026, 12, 20))
    assert wire.body() == {"status": "PD", "paid": {"amount": "100", "on": "2026-12-20"}, "version": 2}


def test_what_a_response_has_no_place_for_does_not_vanish():
    """Chi rifiuta scrive il perché: perso in silenzio, chi ha emesso la fattura non lo leggerebbe mai."""
    wire = ScriptedWire(ok())
    bare = _hub_for(wire, responses={"path": "/received/{id}/{word}", "words": {"refused": "no"}})
    with pytest.raises(ValueError, match=r"\(reason\), la nota \(note\), l'importo \(amount\), il giorno \(on\)"):
        _run(bare.send_response("7", "refused", reason="REF", note="Mai ordinata", amount=Decimal(0),
                                on=date(2026, 12, 20)))
    assert not wire.seen
    _run(bare.send_response("7", "refused"))
    assert wire.calls == ["POST /v1/received/7/no"]


@pytest.mark.parametrize("environment", ["production", "simulator"])
@pytest.mark.parametrize("extra,words", [
    ({"inbox": {"path": "/received", "file_pat": "/received/{id}"}}, r"extra\['inbox'\]: nomi sconosciuti: file_pat"),
    ({"inbox": {"path": "/received"}}, r"extra\['inbox'\]: mancano file_path"),
    ({"inbox": {"path": "/received?from={when}", "file_path": "/received/{id}"}}, "segnaposto sconosciuti: when"),
    ({"evidence": "/invoices/{id}/receipts"}, r"extra\['evidence'\] è una forma"),
    ({"responses": {"path": "/received/{id}", "words": {"maybe": "?"}}}, "risposte sconosciute: maybe"),
    ({"responses": {"path": "/received/{id}", "words": 7}}, r"extra\['responses'\] non si legge"),
])
def test_a_shape_written_wrong_is_said_when_the_channel_is_built(environment, extra, words):
    """Al primo arrivo sarebbe tardi, e chi configura non saprebbe quale nome correggere."""
    with pytest.raises(ProviderConfigError, match=words):
        transport_for_provider("fiscozen", environment=environment, api_key="k", extra=extra,
                               base_url=LIVE if environment == "production" else None)


def test_a_response_the_provider_does_not_have():
    with pytest.raises(NotSupported, match=r"Contestata.*Approvata"):
        _respond(ScriptedWire(), "disputed")
    with pytest.raises(ValueError, match="sconosciuta"):
        _respond(ScriptedWire(), "boh")
    with pytest.raises(ValueError, match="motivo"):
        _respond(ScriptedWire(), "refused")


# ── chi non riceve ─────────────────────────────────────────────────────────


def test_a_hub_without_shapes_says_so_without_calling_anyone():
    wire = ScriptedWire()
    hub = _hub_for(wire)
    for work, words in ((hub.list_received(), "Elenca e scarica"), (hub.fetch_received("1"), "Elenca e scarica"),
                        (hub.fetch_evidence("1"), "ricevute"), (hub.send_response("1", "paid"), "Risponde")):
        with pytest.raises(NotSupported, match=words) as error:
            _run(work)
        assert isinstance(error.value, ProviderError) and error.value.reason == "not_supported"
    assert not wire.seen and not hub.operations & {"receive", "confirm", "evidence", "respond"}


def test_a_path_that_wants_the_company_says_when_it_is_missing():
    shape = {**INBOX, "path": "/{company_id}/received", "file_path": "/{company_id}/received/{id}"}
    wire = ScriptedWire(ok([]), _file())
    with pytest.raises(ProviderError, match="company_id"):
        _run(_hub_for(wire, inbox=shape).list_received())
    assert not wire.seen
    hub = _hub_for(wire, inbox=shape, company_id="IT 1")
    _run(hub.list_received())
    _run(hub.fetch_received("9"))
    assert [request.url.raw_path for request in wire.seen] == [b"/v1/IT%201/received", b"/v1/IT%201/received/9"]


def test_a_shape_that_cannot_be_read_says_which():
    with pytest.raises(ProviderConfigError, match=r"extra\['inbox'\]"):
        _run(_hub_for(ScriptedWire(), inbox={"path": "/a"}).list_received())
    with pytest.raises(ProviderConfigError, match="comincia con /"):
        _run(_hub_for(ScriptedWire(), inbox={"path": "a", "file_path": "/{id}"}).list_received())


# ── le forme ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize(("kind", "fields", "why"), [
    (InboxShape, {**INBOX, "path": "/a?b={when}"}, "segnaposto sconosciuti: when"),
    (InboxShape, {**INBOX, "file_path": "/a"}, "manca {id}"),
    (InboxShape, {**INBOX, "confirm_path": "/a", "confirm_method": "GET"}, "confirm_method"),
    (InboxShape, {**INBOX, "notification_match": {"a": "b"}}, "vanno insieme"),
    (InboxShape, {**INBOX, "path": "/a?c={cursor}"}, "next_field"),
    (InboxShape, {**INBOX, "page_size": 0}, "numeri positivi"),
    (EvidenceShape, {"path": "/a"}, "manca {id}"),
    (EvidenceShape, {"path": "/{id}", "kind": "boh"}, "tipo 'boh'"),
    (EvidenceShape, {"path": "/{id}", "items": "a"}, "file_field"),
    (ResponseShape, {"path": "/{id}", "words": {}}, "nessuna"),
    (ResponseShape, {"path": "/{id}", "words": {"boh": "X"}}, "boh"),
    (ResponseShape, {"path": "/{id}", "words": {"paid": "X"}, "method": "GET"}, "method"),
    (InboxCalls, {**INBOX, "source": "http://x", "verified_on": "2026-12-26"}, "https"),
    (EvidenceCalls, {"path": "/{id}", "source": "http://x", "verified_on": "2026-12-26"}, "https"),
    (ResponseCalls, {"path": "/{id}", "words": {"paid": "X"}, "source": "", "verified_on": "2026-12-26"}, "https")])
def test_a_shape_that_does_not_hold(kind, fields, why):
    with pytest.raises(ValueError, match=why.replace("{", r"\{").replace("}", r"\}")):
        kind(**fields)


def test_a_preset_brings_its_own_shapes(monkeypatch):
    made = _hub("prova", "Fornitore di prova", "IT", base_url=LIVE,
                inbox=InboxCalls(**INBOX, confirm_path="/received/{id}/ack", **READ),
                evidence=EvidenceCalls(path="/sent/{id}/receipt", **READ),
                responses=ResponseCalls(path="/received/{id}/response", words={"paid": "PD"}, **READ))
    monkeypatch.setitem(PROVIDER_PRESETS, "prova", made)
    assert {"receive", "confirm", "evidence", "respond"} <= made.operations
    told = made.to_dict()
    assert told["inbox"]["path"] == INBOX["path"] and "receive" in told["operations"]
    assert told["evidence"]["kind"] == "receipt" and told["responses"]["words"] == {"paid": "PD"}
    json.dumps(told)
    wire = ScriptedWire(ok([{"id": "1"}]), _file())
    hub = transport_for_provider("prova", environment="production", api_key="k", wire=wire)
    assert hub.operations == made.operations
    assert [d.content for d in _run(_all(hub.received()))] == [XML]
    # Chi ha un servizio suo dietro la stessa piattaforma porta la sua forma.
    own = transport_for_provider("prova", environment="production", api_key="k", wire=ScriptedWire(ok([])),
                                 extra={"inbox": {"path": "/mine", "file_path": "/mine/{id}"}})
    _run(own.list_received())
    assert "confirm" not in own.operations


@pytest.mark.parametrize("key", sorted(PROVIDER_PRESETS))
def test_what_every_provider_can_do_is_said_in_known_words(key):
    preset = PROVIDER_PRESETS[key]
    assert preset.operations <= set(OPERATIONS)
    assert preset.to_dict()["operations"] == sorted(preset.operations)
    if "confirm" in preset.operations:
        assert "receive" in preset.operations


# ── la fattura dentro ciò che è arrivato ───────────────────────────────────


def test_the_invoice_out_of_its_envelope():
    from einvoice.signer import sign_cades

    signed = sign_cades(XML, _make_p12()[0], PASSPHRASE)
    found = ReceivedDocument("x", "1", content=signed, filename="IT01234567897_00001.xml.p7m")
    assert found.signed and found.xml == XML and found.content == signed
    assert found.invoice_files() == [("IT01234567897_00001.xml", XML)]


def test_every_invoice_of_an_archive():
    inner = _zip(**{"c__xml": UBL})
    archive = _zip(**{"dir/a__xml": XML, "semnatura_a__xml": b"<Signature xmlns='urn:x'/>", "note__txt": b"ciao",
                      "b__zip": inner})
    found = ReceivedDocument("x", "1", content=archive, filename="lotto.zip")
    assert found.invoice_files() == [("a.xml", XML), ("c.xml", UBL)] and found.xml == XML
    assert [invoice.number for invoice in found.invoices()] == ["2026/0007"] * 2


def test_an_archive_made_to_hurt():
    deep = _zip(a__zip=_zip(b__zip=_zip(c__xml=XML)))
    with pytest.raises(ValidationError, match="non contiene una fattura"):
        invoices_in(deep, "a.zip")
    many = _zip(**{f"f{number}__xml": b"x" for number in range(1001)})
    with pytest.raises(ValidationError, match="troppo grande"):
        invoices_in(many, "a.zip")
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("a.xml", b"<a>" + b" " * (101 * 1024 * 1024))
    with pytest.raises(ValidationError, match="troppo grande"):
        invoices_in(packed.getvalue(), "a.zip")
    with pytest.raises(ValidationError, match="non si apre"):
        invoices_in(b"PK\x03\x04 rotto", "a.zip")


def test_the_invoice_in_the_envelope_of_peppol():
    envelope = (b'<StandardBusinessDocument xmlns="http://www.unece.org/cefact/namespaces/StandardBusinessDocument'
                b'Header"><StandardBusinessDocumentHeader><HeaderVersion>1.0</HeaderVersion>'
                b"</StandardBusinessDocumentHeader>" + UBL.partition(b"?>")[2] + b"</StandardBusinessDocument>")
    found = ReceivedDocument("x", "1", content=envelope, filename="a.xml")
    assert [invoice.number for invoice in found.invoices()] == ["2026/0007"] and b"<Standard" not in found.xml
    empty = envelope.replace(UBL.partition(b"?>")[2], b"")
    with pytest.raises(ValidationError, match="non contiene una fattura"):
        invoices_in(empty)


@pytest.mark.parametrize("pack", [zlib.compress, bytes])
def test_the_invoice_inside_a_hybrid_pdf(pack):
    rendered, invoice = sale(renderer="cii")
    image, attached = zlib.compress(b"\x00\xff" * 50), pack(rendered.content)
    pdf = (b"%PDF-1.7\n1 0 obj\n<< /Filter /FlateDecode >>\nstream\n" + image + b"\nendstream\nendobj\n"
           b"2 0 obj\n<< /Type /EmbeddedFile >>\nstream\r\n" + attached + b"\nendstream\nendobj\n%%EOF")
    found = ReceivedDocument("x", "1", content=pdf, filename="fattura.pdf")
    assert found.invoice_files() == [("fattura.xml", rendered.content)] or pack is bytes
    assert [one.number for one in found.invoices()] == [invoice.number]
    with pytest.raises(ValidationError, match="non contiene una fattura"):
        invoices_in(invoice_pdf(invoice), "fattura.pdf")  # un PDF e basta


@pytest.mark.parametrize("content", [b"", b"ciao", b"<html/>", b"<a><b></a>", b"\x00\x01", b"%PDF-1.7"])
def test_what_is_not_an_invoice(content):
    with pytest.raises(ValidationError, match="non contiene una fattura"):
        invoices_in(content)


def test_a_document_never_downloaded():
    with pytest.raises(ValidationError, match="fetch_received"):
        ReceivedDocument("x", "1").invoices()
    assert not ReceivedDocument("x", "1").signed


def test_evidence_of_sdi_is_read():
    from einvoice.mock.sdi import build_receipt

    receipt = build_receipt("RC", flow="b2b", sdi_id="123", invoice_filename="IT01234567897_00001.xml",
                            content=XML, received_at=datetime(2026, 12, 20, tzinfo=UTC))
    assert Evidence("x", "1", "receipt", receipt.content).sdi_receipt().kind == "RC"
    with pytest.raises(ValidationError):
        Evidence("x", "1", "receipt", XML).sdi_receipt()


def test_real_says_what_is_known():
    assert [ReceivedDocument("x", "1", environment=where).real for where in (
        "production", "sandbox", "simulator", None)] == [True, False, False, None]
    assert Evidence("x", "1", "receipt", b"", environment="sandbox").real is False


# ── le parole ──────────────────────────────────────────────────────────────


def test_every_operation_has_a_method():
    from einvoice.transport.base import _METHODS

    assert set(OPERATIONS) == {"send", *_METHODS}
    assert all(hasattr(Transport, method) for method in _METHODS.values())
    assert all(OPERATIONS.values()) and all(EVIDENCE_KINDS.values()) and all(RESPONSES.values())
