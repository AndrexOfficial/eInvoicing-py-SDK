"""Invoicetronic riceve: l'elenco che non segna niente, lo scarico che segna, l'azienda, le notifiche.

Richieste e risposte sono quelle di https://invoicetronic.com/en/docs/ (polling, notifiche,
webhooks, pagination) e di https://github.com/invoicetronic/python-sdk/tree/main/docs (ReceiveApi,
UpdateApi, CompanyApi), lette il 2026-12-26. L'invio e lo stato sono in
``tests/test_presets_italy.py``. In fondo, l'adattatore di fronte al servizio simulato.
"""
from __future__ import annotations

import asyncio
import base64
import io
import zipfile
from datetime import UTC, date, datetime
from typing import Any
from urllib.parse import parse_qsl

import httpx
import pytest

from einvoice.errors import CredentialsRejected, NotSupported, ProviderError, ProviderUnreachable
from einvoice.mock import MockClock
from einvoice.mock.sdi import build_receipt
from einvoice.signer import sign_cades
from einvoice.simulator import simulated_wire
from einvoice.simulator.model import SimRequest
from einvoice.simulator.server import SimulatorServer
from einvoice.transport import TransportConfig, _http, get_transport, transport_for_provider
from einvoice.transport.adapters.invoicetronic import InvoicetronicTransport
from einvoice.transport.generic_hub import GenericHubTransport
from test_signer import PASSPHRASE, _make_p12
from wire_tools import ScriptedWire, lost, ok, sale

KEY = "invoicetronic"
BASE = "https://api.invoicetronic.com/v1"
XML = sale()[0].content
MINE = "09876543217"
FILE = "IT01234567890_00001.xml"


def _entry(number: int = 789, **changed: Any) -> dict[str, Any]:
    """``Receive``, senza il contenuto."""
    return {"id": number, "created": "2026-12-20T09:31:00Z", "version": 1, "user_id": 100, "company_id": 42,
            "committente": f"IT{MINE}", "prestatore": "IT01234567897", "identifier": "7712345678", "file_name": FILE,
            "format": "FPR12", "payload": None, "last_update": "2026-12-20T09:30:00Z", "date_sent": None,
            "documents": [{"number": "2026/7", "date": "2026-12-18T00:00:00Z"}], "encoding": "Xml",
            "nome_prestatore": "Trattoria da Mario", "is_read": False, "message_id": "88", **changed}


def _with(payload: str, encoding: str = "Xml", **changed: Any) -> httpx.Response:
    """La stessa fattura chiesta col contenuto: «Now is_read is correctly true in the immediate response»."""
    return ok(_entry(payload=payload, encoding=encoding, is_read=True, **changed))


def _company(number: int = 42, vat: str | None = f"IT{MINE}", fiscal_code: str = MINE) -> dict[str, Any]:
    """``Company``: «vat — Must include the country code»."""
    return {"id": number, "version": 1, "user_id": 100, "vat": vat, "fiscal_code": fiscal_code, "name": "Io Srl"}


def _invoicetronic(*replies: Any, environment: str = "production", **given: Any) -> tuple[Any, ScriptedWire]:
    wire = ScriptedWire(*replies)
    key = "ik_test_1f0a" if environment == "sandbox" else "ik_live_9c3d"
    return transport_for_provider(KEY, environment=environment, api_key=key, wire=wire, **given), wire


def _run(work: Any) -> Any:
    return asyncio.run(work)


async def _all(documents: Any) -> list[Any]:
    return [document async for document in documents]


def _query(request: httpx.Request) -> dict[str, str]:
    return dict(parse_qsl(request.url.query.decode(), keep_blank_values=True))


def _asked(wire: ScriptedWire) -> list[str]:
    return [str(request.url).removeprefix(BASE) for request in wire.seen]


# ── l'elenco (GET /receive) ────────────────────────────────────────────────


@pytest.mark.parametrize(("environment", "key"), [("production", "ik_live_9c3d"), ("sandbox", "ik_test_1f0a")])
def test_the_list_is_asked_as_the_page_says(environment, key):
    """«UTC ISO 8601 (2024-11-29T12:34:56Z)», «Page number (1-based)»; la chiave è il nome utente."""
    invoicetronic, wire = _invoicetronic(ok([_entry()]), environment=environment)
    page = _run(invoicetronic.list_received(since=datetime(2026, 12, 20, 9, 0, tzinfo=UTC)))
    [asked] = wire.seen
    assert type(invoicetronic) is InvoicetronicTransport
    assert (asked.method, str(asked.url).partition("?")[0], asked.content) == ("GET", f"{BASE}/receive", b"")
    assert asked.headers["authorization"] == "Basic " + base64.b64encode(f"{key}:".encode()).decode()
    assert _query(asked) == {"page": "1", "page_size": "100", "last_update_from": "2026-12-20T09:00:00Z"}
    [found] = page.documents
    assert (found.provider_id, found.sender, found.sdi_id, found.filename, found.number, found.issued_on) == (
        "789", "IT01234567897", "7712345678", FILE, "2026/7", date(2026, 12, 18))
    assert found.received_at == datetime(2026, 12, 20, 9, 30, tzinfo=UTC), "«last_update — Last update from SDI»"
    assert found.confirmed is False and found.content is None and page.next is None


def test_looking_at_the_list_marks_nothing():
    """«Invoices are marked as read only when include_payload is true»; e ``unread`` vale per un
    lettore solo."""
    invoicetronic, wire = _invoicetronic(ok([_entry()]), ok([_entry()]))
    _run(invoicetronic.list_received())
    _run(invoicetronic.list_received(since=date(2026, 12, 1), limit=500))
    assert all(set(_query(request)) <= {"page", "page_size", "last_update_from"} for request in wire.seen)
    assert _query(wire.seen[1])["page_size"] == "200", "«Cannot be greater than 200»"


def test_a_full_page_may_have_another_after_it():
    invoicetronic, wire = _invoicetronic(ok([_entry(n) for n in range(100)]), ok([_entry(100)]))
    first = _run(invoicetronic.list_received())
    assert first.next == "2" and _run(invoicetronic.list_received(after=first.next)).next is None
    assert [_query(request)["page"] for request in wire.seen] == ["1", "2"]


@pytest.mark.parametrize(("reply", "error"), [
    (ok({"title": "Bad Request", "status": 400}, 400), ProviderError), (ok({"title": "Boh"}), ProviderError),
    (ok({"title": "Unauthorized", "status": 401}, 401), CredentialsRejected), (lost(), ProviderUnreachable)])
def test_an_answer_without_a_list_does_not_mean_nothing_arrived(reply, error):
    with pytest.raises(error):
        _run(_invoicetronic(reply, reply, reply)[0].list_received())


# ── di quale azienda (GET /company) ────────────────────────────────────────


def test_the_company_is_asked_once_by_its_vat_number():
    """«Results can be filtered by free-text search (q) across name, VAT number, and fiscal code»: fra
    quelle trovate vale l'uguale. Il numero serve a ogni pagina, e si chiede una volta."""
    other = _company(7, "IT11111111115", "11111111115")
    invoicetronic, wire = _invoicetronic(ok([other, _company()]), ok([_entry(n) for n in range(100)]), ok([]),
                                         company_id=MINE)
    first = _run(invoicetronic.list_received())
    _run(invoicetronic.list_received(after=first.next))
    assert _asked(wire) == [f"/company?q=IT{MINE}", "/receive?page=1&page_size=100&company_id=42",
                            "/receive?page=2&page_size=100&company_id=42"]


def test_its_own_number_is_used_as_it_is():
    invoicetronic, wire = _invoicetronic(ok([]), company_id="42")
    _run(invoicetronic.list_received())
    assert _asked(wire) == ["/receive?page=1&page_size=100&company_id=42"]


@pytest.mark.parametrize(("company", "asked"), [
    ("RSSMRA80A01H501U", ["/company?q=RSSMRA80A01H501U"]),
    ("97012345678", ["/company?q=IT97012345678", "/company?q=97012345678"])])
def test_who_has_only_a_fiscal_code_is_found_by_it(company, asked):
    """«registered with fiscal_code alone and no vat»: quello di un'associazione sono undici cifre."""
    known = ok([_company(9, None, company)])
    invoicetronic, wire = _invoicetronic(*[ok([])] * (len(asked) - 1), known, ok([]), company_id=company)
    _run(invoicetronic.list_received())
    assert _asked(wire) == [*asked, "/receive?page=1&page_size=100&company_id=9"]


def test_the_vat_number_and_the_fiscal_code_of_one_company_are_one_company():
    mine = _company(fiscal_code="RSSMRA80A01H501U")
    invoicetronic, wire = _invoicetronic(ok([mine]), ok([mine]), ok([]), company_id=f"IT{MINE}, rssmra80a01h501u")
    _run(invoicetronic.list_received())
    assert _query(wire.seen[-1])["company_id"] == "42"


@pytest.mark.parametrize(("company", "replies", "said"), [
    (MINE, [ok([_company(7, "IT11111111115", "11111111115")]), ok([])], "registrata"),
    (f"{MINE},11111111115", [ok([_company()]), ok([_company(7, "IT11111111115", "11111111115")])], "una per volta"),
    (MINE, [ok({"title": "Boh"})], "aziende"), ("azienda-7", [], "company_id")])
def test_an_unknown_company_is_not_an_empty_list(company, replies, said):
    """«the recipient company must exist in Invoicetronic for the invoice to be matched»."""
    invoicetronic, wire = _invoicetronic(*replies, company_id=company)
    with pytest.raises(ProviderError, match=said) as failed:
        _run(invoicetronic.list_received())
    assert not any(path.startswith("/receive") for path in _asked(wire))
    assert MINE not in str(failed.value) and "azienda-7" not in str(failed.value)


# ── il file (GET /receive/{id}?include_payload=true) ───────────────────────


def test_the_file_of_a_plain_invoice_is_its_text():
    """«plain XML text (encoding = Xml) when the original file is an XML encoded in UTF-8»."""
    accented = XML.replace(b"<Denominazione>", "<Denominazione>Caffè ".encode(), 1)
    invoicetronic, wire = _invoicetronic(_with(accented.decode()))
    found = _run(invoicetronic.fetch_received("789"))
    assert _asked(wire) == ["/receive/789?include_payload=true"]
    assert found.content == accented and found.filename == FILE and "payload" not in found.raw
    assert (found.received_at, found.sdi_id, found.number, found.confirmed) == (
        datetime(2026, 12, 20, 9, 30, tzinfo=UTC), "7712345678", "2026/7", True)


def test_a_signed_file_keeps_its_bytes():
    """«Signed files (.p7m) and XML files in another encoding … are returned in Base64»."""
    signed = sign_cades(XML, _make_p12()[0], PASSPHRASE)
    western = XML.replace(b"UTF-8", b"windows-1252").replace(b"utf-8", b"windows-1252")
    replies = [_with(base64.b64encode(content).decode(), "Base64", file_name=name)
               for content, name in ((signed, f"{FILE}.p7m"), (western, FILE))]
    invoicetronic, _ = _invoicetronic(*replies)
    first, second = (_run(invoicetronic.fetch_received("789")) for _ in range(2))
    assert first.content == signed and first.xml == XML and first.filename == f"{FILE}.p7m"
    assert second.content == western


def test_downloading_marks_and_nothing_else_does():
    """``confirm`` dà le sole non lette. Lo scarico le segna, e poi non c'è altro da chiamare."""
    invoicetronic, wire = _invoicetronic(ok([_entry(1, is_read=True), _entry(2), _entry(3)]), _with(XML.decode()),
                                         _with(XML.decode()), ok([_entry(n, is_read=True) for n in (1, 2, 3)]))
    assert "confirm" in invoicetronic.operations
    found = _run(_all(invoicetronic.received(confirm=True)))
    assert [document.provider_id for document in found] == ["2", "3"]
    assert [path.partition("?")[0] for path in _asked(wire)] == ["/receive", "/receive/2", "/receive/3", "/receive"]
    assert _run(invoicetronic.confirm_received("2")) is None and len(wire.seen) == 4


def test_without_confirm_a_read_invoice_comes_back():
    """Chi si è fermato prima di averla salvata la ritrova così."""
    invoicetronic, _ = _invoicetronic(ok([_entry(1, is_read=True)]), _with(XML.decode()))
    [found] = _run(_all(invoicetronic.received(since=date(2026, 12, 19))))
    assert found.content == XML and found.confirmed is True


def test_when_the_operations_are_finished_the_reading_stops_and_says_why():
    """«answer 403 Forbidden, with code insufficient_operations»: vale per ogni fattura."""
    finished = ok({"title": "Forbidden", "status": 403, "code": "insufficient_operations",
                   "detail": "Not enough operations left."}, 403)
    invoicetronic, wire = _invoicetronic(ok([_entry(1), _entry(2)]), finished)
    with pytest.raises(CredentialsRejected, match="insufficient_operations"):
        _run(_all(invoicetronic.received()))
    assert len(wire.seen) == 2


@pytest.mark.parametrize("confirm", [False, True])
def test_a_reading_over_the_limit_waits_and_goes_on(no_waiting, confirm):
    """https://invoicetronic.com/en/docs/ratelimiting/: «read the Retry-After header to know exactly
    how long to wait»."""
    invoicetronic, wire = _invoicetronic(ok([_entry(1), _entry(2)]), _with(XML.decode()),
                                         ok({"title": "Too Many Requests"}, 429, Retry_After="40"),
                                         _with(XML.decode()), ok([]))
    found = _run(_all(invoicetronic.received(confirm=confirm)))
    assert [document.content for document in found] == [XML, XML] and no_waiting == [40.0]
    assert wire.seen[2].url == wire.seen[3].url, "la richiesta rifiutata, un'altra volta"


def test_a_file_that_does_not_come_does_not_hide_the_others():
    invoicetronic, _ = _invoicetronic(ok([_entry(1), _entry(2), _entry(3)]), ok({"title": "Not Found"}, 404),
                                      ok(_entry(2)), _with(XML.decode()))
    first, second, third = _run(_all(invoicetronic.received()))
    assert first.problem and second.problem and third.content == XML and first.received_at is not None


# ── la notifica receive.add ────────────────────────────────────────────────

ADDED = {"UserId": 100, "ApiKeyId": 7, "CompanyId": 42, "Method": "POST", "Endpoint": "receive", "ApiVersion": 1,
         "StatusCode": 201, "DateTime": "2026-10-26T10:30:00Z", "Error": None, "ResourceId": 789,
         "UserAgent": "my-app/1.0", "Success": True, "Id": 12345, "Created": "2026-10-26T10:30:00Z", "Version": 1}


def test_the_webhook_says_which_invoice_to_ask():
    """«ResourceId — use it with the API to read its details». L'ora dell'evento non è quella di SdI."""
    invoicetronic, wire = _invoicetronic(_with(XML.decode()))
    told = invoicetronic.parse_received(ADDED)
    assert (told.provider_id, told.received_at, told.content, told.raw) == ("789", None, None, ADDED)
    assert not wire.seen and _run(invoicetronic.fetch_received(told.provider_id)).content == XML


@pytest.mark.parametrize("changed", [
    {"Endpoint": "update"}, {"Endpoint": "send"}, {"Method": "DELETE"}, {"ResourceId": None}])
def test_the_webhook_of_something_else_is_not_an_invoice(changed):
    assert _invoicetronic()[0].parse_received({**ADDED, **changed}) is None


# ── le notifiche di SdI (GET /update, GET /update/{id}/notification) ───────


def _receipt(kind: str, flow: str = "b2b") -> bytes:
    return build_receipt(kind, flow=flow, sdi_id="7712345678", invoice_filename=FILE, content=XML,
                         received_at=datetime(2026, 12, 20, 9, 0, tzinfo=UTC)).content


def _update(number: int, state: str, at: str = "2026-12-20T09:45:00Z") -> dict[str, Any]:
    return {"id": number, "company_id": 42, "send_id": 55, "last_update": at, "state": state, "description": "Boh",
            "message_id": "88", "errors": [], "is_read": True}


def _notification(content: bytes, name: str | None, kind: str = "application/xml") -> httpx.Response:
    shown = {"Content-Disposition": f"attachment; filename={name}"} if name else {}
    return httpx.Response(200, content=content, headers={"Content-Type": kind, **shown})


def _missing(**told: str) -> httpx.Response:
    return ok({"title": "Not Found", "status": 404, **told}, 404)


def test_every_notification_has_its_file():
    """«byte for byte as the SDI issued it». L'invio non viene da una notifica, e non si chiede."""
    late = "2026-12-28T08:00:00Z"
    invoicetronic, wire = _invoicetronic(
        ok([_update(1, "Inviato"), _update(2, "Consegnato"), _update(3, "AccettatoDalDestinatario", late)]),
        _notification(_receipt("RC", "pa"), "IT01234567890_00001_RC_001.xml"), _notification(_receipt("NE", "pa"), None))
    first, second = _run(invoicetronic.fetch_evidence("55"))
    assert _asked(wire) == ["/update?send_id=55", "/update/2/notification", "/update/3/notification"]
    assert (first.provider_id, first.kind, first.content, first.filename) == (
        "55", "receipt", _receipt("RC", "pa"), "IT01234567890_00001_RC_001.xml")
    assert first.at == datetime(2026, 12, 20, 9, 45, tzinfo=UTC) and first.raw == _update(2, "Consegnato")
    assert second.at == datetime(2026, 12, 28, 8, 0, tzinfo=UTC) and second.filename == "3.xml"
    assert [proof.sdi_receipt().kind for proof in (first, second)] == ["RC", "NE"]


def test_the_attestation_comes_as_a_zip():
    """«To tell the format apart, use the Content-Type or the first bytes of the file»."""
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w") as archive:
        archive.writestr("IT01234567890_00001_AT_001.xml", _receipt("AT", "pa"))
    invoicetronic, _ = _invoicetronic(ok([_update(4, "ImpossibilitaDiRecapito")]), _notification(
        packed.getvalue(), "IT01234567890_00001_AT_001.zip", "application/zip"))
    [proof] = _run(invoicetronic.fetch_evidence("55"))
    assert proof.content == packed.getvalue() and proof.filename == "IT01234567890_00001_AT_001.zip"


def test_a_notification_without_a_file_is_skipped_and_an_unknown_update_is_not():
    """«A 404 without code means instead that the update does not exist»."""
    told = ok([_update(2, "Consegnato"), _update(3, "AccettatoDalDestinatario")])
    invoicetronic, _ = _invoicetronic(told, _missing(code="notification_not_available"),
                                      _notification(_receipt("NE", "pa"), None), ok([]))
    assert [proof.raw["id"] for proof in _run(invoicetronic.fetch_evidence("55"))] == [3]
    assert _run(invoicetronic.fetch_evidence("55")) == [], "SdI non ha ancora parlato"
    for unknown in (_missing(), httpx.Response(404, content=b"<html/>"), ok(["boh"], 404)):
        with pytest.raises(ProviderError):
            _run(_invoicetronic(told, unknown)[0].fetch_evidence("55"))


@pytest.mark.parametrize(("replies", "error"), [
    ([ok({"title": "Boh"})], ProviderError), ([ok([{"state": "Consegnato"}])], ProviderError),
    ([ok([_update(2, "Consegnato")]), _notification(b"{}", None, "application/json")], ProviderError),
    ([ok([_update(2, "Consegnato")]), ok({"code": "usage_limit_exceeded"}, 403)], CredentialsRejected),
    ([ok([_update(2, "Consegnato")]), *[lost()] * 3], ProviderUnreachable), ([lost()] * 3, ProviderUnreachable)])
def test_a_refusal_is_not_an_invoice_without_receipts(replies, error):
    with pytest.raises(error):
        _run(_invoicetronic(*replies)[0].fetch_evidence("55"))


# ── chi scrive come nella 0.12, chi porta la sua forma ─────────────────────


def _old(*replies: Any, base_url: str | None = None, company_id: str | None = None,
         **extra: Any) -> tuple[Any, ScriptedWire]:
    wire = ScriptedWire(*replies)
    return get_transport("hub", TransportConfig(KEY, api_key="ik_live_9c3d", base_url=base_url, company_id=company_id,
                                                sandbox=False, extra=extra, wire=wire)), wire


def test_the_older_form_receives_too():
    transport, wire = _old(ok([_entry()]))
    assert type(transport) is InvoicetronicTransport and len(_run(transport.list_received())) == 1
    assert wire.calls == ["GET /v1/receive"]
    assert type(_old(base_url="https://gw.example")[0]) is GenericHubTransport


def test_a_shape_of_ones_own_is_left_alone():
    """Con la sua forma, ``company_id`` resta ciò che chi chiama ci ha scritto."""
    transport, wire = _old(ok({"data": [{"id": "7"}]}), httpx.Response(200, content=_receipt("RC")),
                           company_id="azienda-7", inbox={"path": "/a/{company_id}", "file_path": "/a/{id}"},
                           evidence={"path": "/prove/{id}"})
    assert [found.provider_id for found in _run(transport.list_received())] == ["7"]
    assert [proof.content for proof in _run(transport.fetch_evidence("7"))] == [_receipt("RC")]
    assert wire.calls == ["GET /v1/a/azienda-7", "GET /v1/prove/7"]


def test_the_company_does_not_enter_a_send():
    """Il numero serve a leggere: chi lo indica manda la stessa richiesta di prima."""
    bodies = []
    for company in (None, MINE):
        transport, wire = _old(ok({"id": 55}), company_id=company)
        _run(transport.transmit(*sale()))
        bodies.append((wire.calls, wire.seen[0].content))
    assert bodies[0] == bodies[1] and bodies[0][0] == ["POST /v1/send"]


# ── di fronte al servizio simulato ─────────────────────────────────────────

MONDAY = datetime(2026, 12, 21, 9, 0, tzinfo=UTC)
HOST = "https://api.invoicetronic.com.simulator.invalid/v1"
SIGNED_IN = {"Authorization": "Basic " + base64.b64encode(b"ik_test_1:").decode()}


def _simulated(company_id: str = "", clock: MockClock | None = None) -> tuple[Any, Any]:
    wire = simulated_wire(KEY, clock=clock or MockClock(MONDAY), company_id=company_id)
    return transport_for_provider(KEY, environment="simulator", wire=wire, company_id=company_id), wire


def _get(wire: Any, path: str) -> Any:
    return wire.provider.handle(SimRequest.build("GET", f"{HOST}{path}", SIGNED_IN))


def test_the_whole_reading_in_the_simulator():
    invoicetronic, wire = _simulated()
    signed = sign_cades(sale("FIRMATA/1", on=date(2026, 12, 21))[0].content, _make_p12()[0], PASSPHRASE)
    wire.arrive(signed)
    first = _run(invoicetronic.list_received(since=date(2026, 12, 16)))
    assert [document.confirmed for document in first] == [False] * 5, "guardare l'elenco non segna"
    found = _run(_all(invoicetronic.received(since=date(2026, 12, 16), confirm=True)))
    assert len(found) == 5 and found[-1].content == signed and all(document.invoices() for document in found)
    assert _run(_all(invoicetronic.received(since=date(2026, 12, 16), confirm=True))) == []
    again = _run(_all(invoicetronic.received(since=date(2026, 12, 16))))
    assert [document.content for document in again] == [document.content for document in found]
    told = invoicetronic.parse_received(wire.arrival_webhooks()[0].payload)
    assert _run(invoicetronic.fetch_received(told.provider_id)).received_at == wire.arrivals[0].at


def test_many_invoices_are_read_under_the_limit(monkeypatch):
    clock = MockClock(MONDAY)
    wire = simulated_wire(KEY, clock=clock, provider_limits=True, samples=False)
    for number in range(200):
        wire.arrive(XML, filename=f"IT01234567890_{number:05}.xml")
    waited: list[float] = []

    async def pause(seconds: float) -> None:
        waited.append(seconds)
        clock.advance(seconds=seconds)

    monkeypatch.setattr(_http, "_sleep", pause)
    found = _run(_all(transport_for_provider(KEY, environment="simulator", wire=wire).received()))
    assert len({document.provider_id for document in found}) == 200 and not any(one.problem for one in found)
    assert waited and max(waited) <= 60, "180 al minuto"


def test_the_simulator_knows_the_companies_that_receive():
    invoicetronic, wire = _simulated(MINE)
    theirs = sale("ALTRUI/1", on=date(2026, 12, 21))[0].content.replace(MINE.encode(), b"11111111115")
    wire.arrive(theirs)
    mine = _run(_all(invoicetronic.received()))
    everything = _run(_all(transport_for_provider(KEY, environment="simulator", wire=wire).received()))
    assert len(everything) == len(mine) + 1 and "ALTRUI/1" not in [found.number for found in mine]
    stranger = transport_for_provider(KEY, environment="simulator", wire=wire, company_id="12345678903")
    with pytest.raises(ProviderError, match="registrata"):
        _run(stranger.list_received())


def test_the_receipts_in_the_simulator():
    clock = MockClock(MONDAY)
    invoicetronic, wire = _simulated(clock=clock)
    sent = _run(invoicetronic.transmit(*sale(on=date(2026, 12, 21))))
    clock.advance(days=20)
    proofs = _run(invoicetronic.fetch_evidence(sent.provider_id))
    assert proofs and all(proof.sdi_receipt() and proof.at for proof in proofs)
    first = _get(wire, f"/update?send_id={sent.provider_id}").json()[0]
    assert first["state"] == "Inviato"
    refused = _get(wire, f"/update/{first['id']}/notification")
    assert (refused.status, refused.json()["code"]) == (404, "notification_not_available")


@pytest.mark.parametrize(("path", "status"), [
    ("/receive?page_size=201", 400), ("/receive?last_update_from=ieri", 400), ("/receive?company_id=azienda", 400),
    ("/receive?include_payload=forse", 400), ("/receive/7", 404), ("/receive/7/payload", 404),
    ("/update/7/notification", 404)])
def test_the_simulator_refuses_with_their_shape(path, status):
    answer = _get(_simulated()[1], path)
    assert answer.status == status == answer.json()["status"] and "code" not in answer.json()
    assert answer.headers["Content-Type"] == "application/problem+json"


def test_the_simulator_marks_only_what_is_downloaded():
    """Le tre strade che scaricano: l'elenco col contenuto, la fattura col contenuto, il solo contenuto."""
    for path, marks in (("/receive/{id}", False), ("/receive/{id}?include_payload=true", True),
                        ("/receive/{id}/payload", True), ("/receive?include_payload=true", True), ("/receive", False)):
        _, wire = _simulated()
        arrival = wire.arrivals[0]
        assert _get(wire, path.replace("{id}", arrival.key)).status == 200
        assert arrival.confirmed is marks, path
        assert len(_get(wire, "/receive?unread=true").json()) == (len(wire.arrivals) if not marks else
                                                                  sum(not one.confirmed for one in wire.arrivals))


def test_the_local_server_answers_the_same_way():
    with SimulatorServer(KEY) as server:
        invoicetronic = transport_for_provider(KEY, environment="simulator", sandbox_base_url=server.url)
        found = _run(_all(invoicetronic.received()))
    assert found and all(document.content for document in found)


def test_an_answer_to_an_invoice_is_not_offered():
    with pytest.raises(NotSupported):
        _run(_invoicetronic()[0].send_response("789", "accepted"))
