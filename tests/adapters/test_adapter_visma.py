"""Visma AutoInvoice, contro le pagine di https://documentation.maventa.com/, lette il 2026-12-26:
integration-guide/invoice-receiving per ciò che arriva, services-and-reach/denmark e
api-specification/rest-api/invoices-api per le risposte su Nemhandel. I campi dell'elenco sono quelli
della specifica (``ax_swagger_doc_formatted.json``, nel GitLab di Maventa).

AutoInvoice è Maventa: ciò che ha in comune col preset «maventa» si prova in
``test_adapter_maventa.py``, l'accesso e l'invio in ``test_presets_platforms.py``.
"""
from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx
import pytest

from einvoice import get_renderer
from einvoice.errors import CredentialsRejected, NotSupported, OutcomeUnknown, ProviderError, ProviderUnreachable
from einvoice.mock import MockClock
from einvoice.simulator import simulated_wire
from einvoice.transport import transport_for_provider
from einvoice.transport.adapters import _invoice_response, visma
from einvoice.transport.adapters.visma import VismaTransport
from einvoice.transport.base import TransportConfig
from einvoice.transport.presets.facts import ResponseShape
from einvoice.transport.registry import get_transport
from wire_tools import ScriptedWire, lost, ok, sale

LIVE = "https://ax.maventa.com"
TEST = "https://ax-stage.maventa.com"
KEYS = {"client_id": "53a4e05d-42f0-4e76-acd6-968ab4558c6f", "client_secret": "chiave-utente",
        "vendor_api_key": "chiave-software"}
SIGN_IN = ok({"access_token": "gettone", "expires_in": 3600, "token_type": "bearer"})
ID = "c154feee-399b-488e-aecd-580578b140e0"
#: ``Invoices_HttpApi_Entities_Invoice``, coi valori dell'avviso d'esempio.
ENTRY = {
    "id": ID, "status": "DELIVERED", "reference": None, "number": "1002",
    "sender": {"eia": "0192:937729111", "bid": "937729111", "name": "Sender", "country": "NO"},
    "recipient": {"eia": "0192:991825827", "bid": "991825827", "name": "Receiver", "country": "NO"},
    "received_at": "2024-11-23T10:03:48Z", "created_at": "2024-11-23T10:03:40Z", "date": "2024-11-22",
    "date_due": "2024-12-22", "source_format": "PEPPOLBIS30", "sum": 100.0, "sum_tax": 125.0, "currency": "NOK",
    "origin": "EXTERNAL", "origin_type": None, "destination": None, "comment": None, "files": [], "actions": []}
#: L'avviso di una fattura arrivata, com'è pubblicato.
TOLD = {
    "event": "DOCUMENTS.INVOICE.RECEIVED", "company_id": "53a4e05d-42f0-4e76-acd6-968ab4558c6f",
    "event_timestamp": "2024-11-23T12:03:48+02:00",
    "event_data": {"invoice_id": ID, "invoice_number": "1002", "origin": "PEPPOL", "sender_name": "Sender",
                   "sender_bid": "937729111"}}
NOT_FOUND = ok({"code": "not_found", "message": "Requested resource not found or you don't have access to it",
                "details": None}, 404)


def _bought(country: str, seller: str, buyer: str) -> bytes:
    """Una fattura fra due aziende di un paese."""
    invoice = replace(sale(renderer="ubl")[1], payment_terms_note="30 dage")
    parties = [replace(party, vat_number=number, country_code=country,
                       address=replace(party.address, country=country, province=None))
               for party, number in ((invoice.seller, seller), (invoice.buyer, buyer))]
    return get_renderer("ubl").render(replace(invoice, seller=parties[0], buyer=parties[1])).content


UBL = _bought("DK", "13585628", "10150817")
#: La stessa fattura nell'elenco: chi l'ha emessa è danese.
DANISH = {**ENTRY, "sender": {"eia": "0184:13585628", "bid": "13585628", "name": "Sælger", "country": "DK"}}
READER = [{"eia": "0184:13585628", "network": "PEPPOL", "operator": "PEPPOL",
           "document_types": [{"document_type": "INVOICE_RESPONSE"}]}]
LOOKUP = "GET /v1/lookup/receivers?network=PEPPOL&eia=0184%3A13585628&document_type=INVOICE_RESPONSE"
NEMHANDEL = f"POST /v1/invoices/{ID}/responses/nemhandel"


def _file(content: bytes = UBL) -> httpx.Response:
    return httpx.Response(200, content=content, headers={"Content-Type": "application/xml"})


def _visma(*replies: Any, environment: str = "production", **given: Any) -> tuple[Any, ScriptedWire]:
    wire = ScriptedWire(SIGN_IN, *replies)
    return transport_for_provider("visma", environment=environment, wire=wire, **KEYS, **given), wire


def _run(work: Any) -> Any:
    return asyncio.run(work)


def _asked(wire: ScriptedWire, base: str = LIVE) -> list[str]:
    """Le richieste dopo l'accesso."""
    return [f"{one.method} {str(one.url).removeprefix(base)}" for one in wire.seen[1:]]


async def _all(documents: Any) -> list[Any]:
    return [document async for document in documents]


# ── ciò che arriva ─────────────────────────────────────────────────────────


@pytest.mark.parametrize(("environment", "base"), [("production", LIVE), ("sandbox", TEST)])
def test_the_list_is_asked_as_the_guide_says(environment, base):
    """«GET /v1/invoices with parameters direction=RECEIVED, received_at_start, and received_at_end»."""
    transport, wire = _visma(ok([ENTRY]), environment=environment)
    page = _run(transport.list_received(since=datetime(2025, 1, 15, 6, 0, tzinfo=UTC)))
    asked = wire.seen[1]
    assert (asked.method, str(asked.url).partition("?")[0], asked.content) == ("GET", f"{base}/v1/invoices", b"")
    assert asked.headers["authorization"] == "Bearer gettone"
    query = dict(asked.url.params)
    until = datetime.fromisoformat(query.pop("received_at_end"))
    assert until.tzinfo is not None and abs(until - datetime.now(UTC)) < timedelta(minutes=5)
    assert query == {"direction": "RECEIVED", "received_at_start": "2025-01-15T06:00:00Z", "sort": "received_at",
                     "page": "1", "per_page": "100"}
    (document,) = page.documents
    assert (document.provider_id, document.number, document.sender, document.issued_on) == (
        ID, "1002", "Sender", date(2024, 11, 22))
    assert document.received_at == datetime(2024, 11, 23, 10, 3, 48, tzinfo=UTC)
    assert document.confirmed is None, "Maventa non tiene il segno di chi ha già scaricato"
    assert page.next is None and page.environment == environment


def test_without_a_day_the_whole_list_is_asked():
    transport, wire = _visma(ok([]))
    page = _run(transport.list_received())
    assert "received_at_start" not in wire.seen[1].url.params and page.documents == [] and page.message == ""


def test_a_full_page_has_another_one_after():
    """«Check the response headers or result count to determine whether more pages are available»."""
    transport, wire = _visma(ok([ENTRY, {**ENTRY, "id": "due"}]), ok([{**ENTRY, "id": "tre"}]))
    since = date(2026, 12, 1)
    first = _run(transport.list_received(since=since, limit=2))
    second = _run(transport.list_received(after=first.next, since=since, limit=2))
    assert [document.provider_id for document in (*first, *second)] == [ID, "due", "tre"]
    assert [(asked.url.params["page"], asked.url.params["per_page"]) for asked in wire.seen[1:]] == [
        ("1", "2"), ("2", "2")]
    assert second.next is None


def test_no_more_than_a_hundred_are_asked_at_a_time():
    """«values up to 100 supported»: chiesti di più, una pagina piena sembrerebbe l'ultima."""
    transport, wire = _visma(ok([{**ENTRY, "id": str(number)} for number in range(100)]))
    page = _run(transport.list_received(limit=5000))
    assert wire.seen[1].url.params["per_page"] == "100" and page.next == "2"


@pytest.mark.parametrize(("written", "asked"), [("PEPPOLBIS30", "PEPPOLBIS30"), ("OIOUBL21", "PEPPOLBIS30"),
                                                ("SIUBL20", "SIUBL20")])
def test_an_invoice_is_its_card_and_its_file(written, asked):
    """Un'OIOUBL danese il pacchetto non la legge: si chiede in Peppol BIS, «recommended»."""
    transport, wire = _visma(ok({**ENTRY, "source_format": written}), _file())
    document = _run(transport.fetch_received(ID))
    assert _asked(wire) == [f"GET /v1/invoices/{ID}", f"GET /v1/invoices/{ID}?return_format={asked}"]
    assert wire.seen[2].headers["accept"] == "application/xml"
    assert document.content == UBL and document.invoices()[0].number == "2026/0007"
    assert (document.number, document.raw["return_format"]) == ("1002", asked)


@pytest.mark.parametrize("refused", [NOT_FOUND, ok({
    "code": "invoice_download_api_error", "message": "An error occurred while downloading the invoice",
    "details": None}, 400)])
def test_one_that_cannot_be_downloaded_does_not_stop_the_others(refused):
    other = {**ENTRY, "id": "due"}
    transport, wire = _visma(ok([ENTRY, other]), ok(ENTRY), refused, ok(other), _file())
    first, second = _run(_all(transport.received(since=date(2024, 11, 1))))
    assert first.provider_id == ID and first.content is None and str(refused.status_code) in first.problem
    assert second.provider_id == "due" and second.content == UBL and not second.problem
    assert len(wire.seen) == 6


def test_the_notice_of_an_arrival_names_the_invoice():
    transport, wire = _visma()
    document = transport.parse_received(TOLD)
    assert (document.provider_id, document.transport, document.environment) == (ID, "visma", "production")
    assert (document.number, document.sender) == ("1002", "Sender")
    assert transport.parse_notification(TOLD) is None, "non è l'esito di una fattura inviata"
    sent = {**TOLD, "event": "DOCUMENTS.INVOICE.DELIVERED"}
    assert transport.parse_received(sent) is None
    assert transport.parse_notification(sent).provider_id == ID and wire.seen == []


def test_nobody_says_an_invoice_was_taken():
    transport, wire = _visma()
    with pytest.raises(NotSupported):
        _run(transport.confirm_received(ID))
    assert wire.seen == [] and transport.operations >= {"receive", "respond"}


# ── la risposta a un'azienda danese ────────────────────────────────────────
# «If the supplier is not registered in Peppol, the ERP instead calls Maventa's endpoint
# POST /v1/invoices/{id}/responses/nemhandel»


@pytest.mark.parametrize(("response", "given", "body"), [
    ("acknowledged", {}, {"response": "MessageAcknowledgement"}),
    ("in_process", {}, {"response": "InProcess"}),
    ("under_query", {"reason": "REF", "note": "Manca l'ordine"},
     {"response": "UnderQuery", "reason": "References incorrect: Manca l'ordine"}),
    ("partly_accepted", {"reason": "QTY"}, {"response": "ConditionallyAccepted", "reason": "Quantity incorrect"}),
    ("refused", {"reason": "NIN", "note": "IVA sbagliata"},
     {"response": "Rejected", "reason": "Issue new invoice: IVA sbagliata"}),
    ("accepted", {"note": "Grazie"}, {"response": "Accepted", "reason": "Grazie"}),
    ("paid", {}, {"response": "FullyPaid"}),
    ("paid", {"reason": "PPD", "note": "Metà"}, {"response": "PartiallyPaid", "reason": "Partially Paid: Metà"})])
def test_who_does_not_read_peppol_is_answered_on_nemhandel(response, given, body):
    transport, wire = _visma(ok(DANISH), ok([]), ok({"is_requested": True}))
    assert _run(transport.send_response(ID, response, **given)) is None
    assert _asked(wire) == [f"GET /v1/invoices/{ID}", LOOKUP, NEMHANDEL]
    assert wire.body() == body and wire.seen[-1].headers["content-type"] == "application/json"


def test_every_reason_of_peppol_has_its_words():
    """Un motivo senza parole farebbe passare una risposta danese per la strada di Peppol."""
    assert set(visma._REASONS) == set(_invoice_response._REASONS)
    assert set(visma._WORDS) == set(_invoice_response._CODES)


def test_a_danish_company_on_peppol_is_answered_there():
    """«If the supplier is registered in Peppol to receive invoice responses, the ERP creates and then sends a
    Peppol BIS Invoice Response via Maventa's endpoint: POST /v1/documents»."""
    transport, wire = _visma(ok(DANISH), ok(READER), _file(), ok(READER), ok({"id": "e6c1e92b"}, 201))
    _run(transport.send_response(ID, "accepted"))
    assert _asked(wire) == [f"GET /v1/invoices/{ID}", LOOKUP, f"GET /v1/invoices/{ID}?return_format=PEPPOLBIS30", LOOKUP,
                            "POST /v1/documents"]


@pytest.mark.parametrize("card", [
    ENTRY, {**DANISH, "sender": None}, {**DANISH, "sender": {**DANISH["sender"], "eia": None}},
    {**DANISH, "sender": {**DANISH["sender"], "country": None}}])
def test_nemhandel_is_only_for_who_is_known_to_be_danish(card):
    transport, wire = _visma(ok(card), _file(), ok([]))
    with pytest.raises(ProviderError, match="non riceve risposte su Peppol"):
        _run(transport.send_response(ID, "accepted"))
    assert NEMHANDEL not in _asked(wire) and len(wire.seen) == 4


def test_a_search_without_a_list_does_not_send_to_nemhandel():
    transport, wire = _visma(ok(DANISH), ok({"code": "ok"}), _file(), ok({"code": "ok"}))
    with pytest.raises(ProviderError, match="non porta un elenco"):
        _run(transport.send_response(ID, "accepted"))
    assert NEMHANDEL not in _asked(wire)


@pytest.mark.parametrize(("missing", "tries"), [("GET /v1/lookup/receivers", 3), (NEMHANDEL, 1)])
def test_a_lost_answer_is_told(missing, tries):
    wire = ScriptedWire(routes={
        "POST /oauth2/token": SIGN_IN, f"GET /v1/invoices/{ID}": ok(DANISH), "GET /v1/lookup/receivers": ok([]),
        NEMHANDEL: ok({"is_requested": False}), missing: lost()})
    transport = transport_for_provider("visma", environment="sandbox", wire=wire, **KEYS)
    with pytest.raises(ProviderUnreachable) as failed:
        _run(transport.send_response(ID, "accepted"))
    assert not isinstance(failed.value, OutcomeUnknown) and wire.calls.count(missing) == tries


@pytest.mark.parametrize(("reply", "kind"), [
    (ok({"code": "invalid_parameters", "message": "Invoice has a final response", "details": None}, 400), ProviderError),
    (NOT_FOUND, ProviderError), (ok({"code": "forbidden", "message": "Vendor", "details": None}, 403), CredentialsRejected)])
def test_a_refused_answer_is_told(reply, kind):
    """La chiamata ha «a vendor lock». Con che stato risponde a chi non l'ha chiesta non è pubblicato."""
    transport, wire = _visma(ok(DANISH), ok([]), reply)
    with pytest.raises(kind) as failed:
        _run(transport.send_response(ID, "accepted"))
    assert type(failed.value) is kind and failed.value.raw["status_code"] == reply.status_code
    assert _asked(wire)[-1] == NEMHANDEL


def test_a_web_page_is_not_an_answer_that_was_given():
    transport, wire = _visma(ok(DANISH), ok([]), httpx.Response(200, text="<html><body>Huolto</body></html>"))
    with pytest.raises(ProviderError, match="pagina web"):
        _run(transport.send_response(ID, "accepted"))
    assert _asked(wire)[-1] == NEMHANDEL


@pytest.mark.parametrize(("response", "reason", "kind"), [
    ("disputed", "REF", NotSupported), ("refused", "", ValueError), ("accepted", "REASON", ValueError),
    ("paid", "PPD", ValueError)])
def test_an_answer_that_cannot_be_written_asks_nothing(response, reason, kind):
    transport, wire = _visma()
    with pytest.raises(kind):
        _run(transport.send_response(ID, response, reason=reason))
    assert not wire.seen


def test_who_describes_the_answers_has_only_that_call():
    own = {"responses": ResponseShape(path="/v1/altro/{id}", words={"accepted": "ACCEPTED"}, body={"word": "{word}"})}
    transport, wire = _visma(ok(), extra=own)
    _run(transport.send_response(ID, "accepted"))
    assert _asked(wire) == [f"POST /v1/altro/{ID}"] and wire.body() == {"word": "ACCEPTED"}


@pytest.mark.filterwarnings("ignore::einvoice.errors.SandboxNotApplied")
def test_the_form_of_0_12_answers_too():
    wire = ScriptedWire(SIGN_IN, ok(DANISH), ok([]), ok({"is_requested": True}))
    transport = get_transport("hub", TransportConfig(name="visma", wire=wire, extra=dict(KEYS)))
    assert isinstance(transport, VismaTransport)
    _run(transport.send_response(ID, "accepted"))
    assert _asked(wire, TEST)[-1] == NEMHANDEL


# ── il fornitore simulato ──────────────────────────────────────────────────

MONDAY = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)


def _simulated() -> tuple[Any, Any]:
    wire = simulated_wire("visma", clock=MockClock(MONDAY))
    return transport_for_provider("visma", wire=wire, environment="simulator"), wire


def test_a_danish_invoice_is_answered_step_by_step():
    transport, wire = _simulated()
    arrival = wire.arrive(UBL, at=MONDAY)
    for response, given in (("acknowledged", {}), ("under_query", {"reason": "REF"}), ("accepted", {}),
                            ("paid", {"reason": "PPD", "note": "Metà"}), ("paid", {})):
        _run(transport.send_response(arrival.key, response, **given))
    assert [one["word"] for one in arrival.responses] == [
        "MessageAcknowledgement", "UnderQuery", "Accepted", "PartiallyPaid", "FullyPaid"]
    with pytest.raises(ProviderError, match="definitiva"):
        _run(transport.send_response(arrival.key, "accepted"))


def test_the_steps_do_not_go_back():
    transport, wire = _simulated()
    arrival = wire.arrive(UBL, at=MONDAY)
    _run(transport.send_response(arrival.key, "accepted"))
    for response in ("acknowledged", "accepted"):
        with pytest.raises(ProviderError, match="seguono un ordine"):
            _run(transport.send_response(arrival.key, response))
    assert len(arrival.responses) == 1


def test_an_invoice_from_elsewhere_is_answered_on_peppol():
    transport, wire = _simulated()
    arrival = wire.arrivals[0]
    assert arrival.invoice.seller.country_code == "SE"
    _run(transport.send_response(arrival.key, "accepted"))
    assert arrival.responses == [{"word": "AP"}]
    assert not any(one.path.endswith("/nemhandel") for one in wire.log.of("respond"))


def test_the_simulator_refuses_what_nemhandel_would(monkeypatch):
    """Chi arriva lì senza passare dall'adattatore: un'azienda che non è danese, una parola inventata, un rifiuto
    senza motivo, una fattura che non c'è."""
    transport, wire = _simulated()
    swedish, danish = wire.arrivals[0], wire.arrive(UBL, at=MONDAY)
    for key, response, reason, said in (
            (swedish.key, "accepted", "", "non è registrato su Nemhandel"), ("SIM-IN-NO", "accepted", "", "not found"),
            (danish.key, "refused", "", "vuole un motivo")):
        with pytest.raises(ProviderError, match=said):
            _run(transport._answer_on_nemhandel(key, response, reason, ""))
    monkeypatch.setitem(visma._WORDS, "accepted", "Approved")
    with pytest.raises(ProviderError, match="non è fra"):
        _run(transport._answer_on_nemhandel(danish.key, "accepted", "", ""))
    assert swedish.responses == danish.responses == []
