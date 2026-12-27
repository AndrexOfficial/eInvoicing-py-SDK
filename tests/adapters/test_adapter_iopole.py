"""Iopole riceve, risponde, avvisa e ritrova un invio, contro le sue pagine pubbliche.

Lette il 2026-12-26 sotto https://docs.iopole.com/docs/iopole-api/apiDescriptions/:
invoice/{searchInvoiceByFilter,searchInvoiceById,downloadInvoice,markInvoiceAsSeen},
status/{sendStatus,searchStatusById}, webhook/webhookObject. L'invio, l'accesso e le parole
degli stati sono in ``tests/test_presets_platforms.py``.
"""
from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import httpx
import pytest

from einvoice import Payment, get_renderer
from einvoice.enums import NotificationType
from einvoice.errors import NotSupported, OutcomeUnknown, ProviderError, ProviderUnreachable, ValidationError
from einvoice.simulator import simulated_wire, simulator_of
from einvoice.transport import TransportConfig, get_transport, transport_for_provider
from einvoice.transport.adapters.iopole import IopoleTransport
from wire_tools import ScriptedWire, lost, ok, sale

LIVE, TEST = "https://api.iopole.com", "https://api.ppd.iopole.fr"
CUSTOMER = "0b7c1d4e-2f3a-4b5c-8d6e-7f8091a2b3c4"
KEY = "29d2576d-8408-4248-93b9-ca05251b4ce0"
APP = {"client_id": "applicazione", "client_secret": "segreto"}
TOKEN = ok({"access_token": "gettone", "expires_in": 3600})
UBL = sale(renderer="ubl")[0].content


def _iopole(*replies: Any, environment: str = "production", **given: Any) -> tuple[Any, ScriptedWire]:
    wire = ScriptedWire(TOKEN, *replies)
    extra = {**APP, **({"auth_url": "https://accesso.example"} if environment == "production" else {})}
    return transport_for_provider(
        "iopole", environment=environment, company_id=CUSTOMER, extra=extra, wire=wire, **given), wire


def _listed(key: str = KEY, state: str = "DELIVERY_PENDING", direction: str = "INBOUND", number: str = "F-1",
            day: str = "2026-12-24T09:30:00.000Z") -> dict[str, Any]:
    """Una voce della ricerca con ``expand=businessData``."""
    party = {"name": "Atelier Dubois SARL", "electronicAddress": "0225:123456782", "country": "FR"}
    return {"metadata": {"invoiceId": key, "state": state, "direction": direction, "createDate": day},
            "businessData": {"invoiceId": number, "monetary": {"invoiceAmount": {"amount": 120}},
                             "seller": party, "buyer": party}}


def _page(*entries: dict[str, Any]) -> httpx.Response:
    return ok({"data": list(entries), "meta": {"offset": 0, "limit": 200, "count": len(entries)}})


def _invoice(*lines: tuple[float | None, float, float], **changes: Any) -> httpx.Response:
    """Una fattura aperta: aliquota, imponibile e imposta di ogni riga del riepilogo."""
    told = {"invoiceId": "2026/0007", "invoiceDate": "2026-12-26", "monetary": {"invoiceCurrency": "EUR"},
            "seller": {"name": "Trattoria da Mario", "country": "IT"}, **changes,
            "taxDetails": [{"taxableAmount": {"amount": base}, "taxAmount": {"amount": tax}, "categoryCode": "S",
                            **({} if rate is None else {"percent": rate})} for rate, base, tax in lines]}
    return ok({"invoiceId": KEY, "way": "EMITTED", "businessData": told})


def _step(code: str = "RECEIVED", **changes: Any) -> dict[str, Any]:
    """Una voce della cronologia, che è anche la notifica di uno stato."""
    return {"invoiceId": KEY, "statusId": "1f102a32-b0c4-4eba-a31d-0be0f416bf07", "date": "2024-07-16T20:44:12Z",
            "destType": "OPERATOR", "status": {"code": code, "networkCode": "202"},
            "xml": '<?xml version="1.0" encoding="UTF-8"?><rsm:CrossDomainAcknowledgementAndResponse xmlns:rsm="x"/>',
            "json": {"responses": [{"documentStatus": {"code": code}}]}, **changes}


def run(work: Any) -> Any:
    return asyncio.run(work)


async def _all(documents: Any) -> list[Any]:
    return [document async for document in documents]


# ── le fatture ricevute ────────────────────────────────────────────────────


@pytest.mark.parametrize(("environment", "host"), [("production", LIVE), ("sandbox", TEST)])
def test_received_invoices_are_searched_as_the_page_says(environment, host):
    """«invoice.direction:"INBOUND" AND … invoice.createDate:>=2026-10-01»; ``limit`` fino a 200."""
    transport, wire = _iopole(_page(_listed()), environment=environment)
    page = run(transport.list_received(since=date(2026, 12, 20), limit=500))
    asked = wire.seen[1]
    assert (asked.method, str(asked.url.copy_with(query=None))) == ("GET", f"{host}/v1.1/invoice/search")
    assert dict(asked.url.params) == {
        "q": 'invoice.direction:"INBOUND" AND invoice.createDate:>=2026-12-20', "expand": "businessData",
        "offset": "0", "limit": "200"}
    assert (asked.headers["authorization"], asked.headers["customer-id"]) == ("Bearer gettone", CUSTOMER)
    (document,) = page.documents
    assert (document.provider_id, document.number, document.sender) == (KEY, "F-1", "Atelier Dubois SARL")
    assert document.received_at == datetime(2026, 12, 24, 9, 30, tzinfo=UTC) and page.next is None
    assert page.environment == environment


@pytest.mark.parametrize(("state", "confirmed"), [
    ("DELIVERY_PENDING", False), ("NOT_DELIVERED", False), ("DELIVERED", True), ("PROCESSING", None)])
def test_who_has_already_taken_an_invoice(state, confirmed):
    """«Give me all invoice waiting for delivery (Pull mode only): invoice.state:"DELIVERY_PENDING"»."""
    transport, _wire = _iopole(_page(_listed(state=state)))
    assert run(transport.list_received()).documents[0].confirmed is confirmed


def test_an_invoice_that_was_sent_is_not_a_received_one():
    transport, _wire = _iopole(_page(_listed(), _listed("altra", direction="OUTBOUND")))
    assert [one.provider_id for one in run(transport.list_received())] == [KEY]


def test_a_search_does_not_go_past_its_last_page():
    """``offset``: «Min: 0 — Max: 1000». Chi si fermasse zitto lascerebbe lì delle fatture."""
    full = _page(*[_listed(f"F{n}") for n in range(200)])
    transport, wire = _iopole(full, full)
    first = run(transport.list_received(limit=200))
    second = run(transport.list_received(after="1000", limit=200))
    # Dopo la @ c'è l'inizio del periodo: le pagine seguenti lo ripetono.
    assert [page.next.partition("@")[0] for page in (first, second)] == ["200", "1200"]
    assert wire.seen[2].url.params["offset"] == "1000"
    with pytest.raises(ProviderError, match="since"):
        run(transport.list_received(after=second.next))
    assert len(wire.seen) == 3


@pytest.mark.parametrize(("content", "kind", "name"), [
    (UBL, "application/xml", f"{KEY}.xml"), (b"%PDF-1.7\nFactur-X", "application/pdf", f"{KEY}.pdf")])
def test_the_original_file_is_downloaded(content, kind, name):
    """«original document iopole received … a pdf as a factur-x or a pure xml»."""
    transport, wire = _iopole(httpx.Response(200, content=content, headers={"Content-Type": kind}))
    document = run(transport.fetch_received(KEY))
    assert wire.calls[1] == f"GET /v1/invoice/{KEY}/download"
    assert (document.content, document.filename) == (content, name)


def test_an_invoice_is_marked_as_seen():
    transport, wire = _iopole(httpx.Response(204))
    run(transport.confirm_received(KEY))
    assert wire.calls[1] == f"PUT /v1/invoice/{KEY}/markAsSeen" and wire.seen[1].content == b""


# ── lo stato e le sue prove ────────────────────────────────────────────────


def test_an_invoice_that_was_just_taken_is_waiting():
    transport, _wire = _iopole(ok([]))
    found = run(transport.fetch_status(KEY))
    assert (found.status, found.sdi_status) == ("pending", None) and found.message


def test_every_status_message_is_kept():
    transport, wire = _iopole(ok([_step("SUBMITTED"), _step("RECEIVED", date="2024-07-16T20:50:00Z")]))
    first, second = run(transport.fetch_evidence(KEY))
    assert wire.calls[1] == f"GET /v1/invoice/{KEY}/status-history"
    assert first.content == _step()["xml"].encode() and first.kind == "receipt"
    assert (first.filename, second.filename) == (f"{KEY}-SUBMITTED.xml", f"{KEY}-RECEIVED.xml")
    assert second.at == datetime(2024, 7, 16, 20, 50, tzinfo=UTC) and "xml" not in second.raw


# ── un invio dall'esito sconosciuto ────────────────────────────────────────


def _recovery(*replies: Any) -> tuple[Any, ScriptedWire]:
    transport, wire = _iopole(lost(), *replies)
    document = sale(renderer="ubl")
    with pytest.raises(OutcomeUnknown) as unknown:
        run(transport.transmit(*document))
    return run(transport.recover(*document, raw=unknown.value.raw)), wire


def test_after_a_lost_answer_the_invoice_is_found_and_opened():
    """Un doppione respinto ha lo stesso numero: la fattura buona è l'altra."""
    recovery, wire = _recovery(
        _page(_listed("altra", direction="OUTBOUND"),
              _listed("doppia", "DUPLICATED", "OUTBOUND", number="2026/0007"),
              _listed(KEY, "DELIVERED", "OUTBOUND", number="2026/0007")), _invoice((22, 100, 22)))
    assert dict(wire.seen[2].url.params) == {
        "q": 'invoice.direction:"OUTBOUND" AND invoice.createDate:>=2026-12-25', "expand": "businessData",
        "offset": "0", "limit": "200"}
    assert wire.calls[3:] == [f"GET /v1/invoice/{KEY}"]
    assert recovery.state == "received" and recovery.result.provider_id == KEY


@pytest.mark.parametrize("told", [
    {"invoiceDate": "2025-12-26"}, {"seller": {"name": "Un'altra azienda", "country": "FR"}}])
def test_the_same_number_can_be_of_another_invoice(told):
    """I numeri ricominciano ogni anno, e un cliente di Iopole può inviare per più aziende."""
    recovery, _wire = _recovery(
        _page(_listed(direction="OUTBOUND", number="2026/0007")), _invoice((22, 100, 22), **told))
    assert recovery.state == "unknown" and recovery.result is None


def test_an_invoice_that_is_missing_can_be_sent_again():
    """L'invio è asincrono: che manchi non prova che non sia arrivata. «DUPLICATED_INVOICE (REJECTED —
    the invoice already exists with the same identifier)»."""
    unread = _listed(direction="OUTBOUND")
    del unread["businessData"]
    recovery, _wire = _recovery(_page(unread))
    assert recovery.state == "unknown" and recovery.safe_to_resend and "DUPLICATED_INVOICE" in recovery.message


# ── le risposte ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(("response", "given", "body"), [
    ("acknowledged", {"note": "Invoice received !"}, {"code": "IN_HAND", "message": "Invoice received !"}),
    ("in_process", {}, {"code": "IN_HAND"}), ("accepted", {}, {"code": "APPROVED"}),
    ("partly_accepted", {"reason": "Mancano due colli", "note": "Vedi bolla"},
     {"code": "PARTIALLY_APPROVED", "message": "Mancano due colli; Vedi bolla"}),
    ("refused", {"reason": "DUPLICATE_INVOICE"},
     {"code": "REFUSED", "rejectionDetail": {"reason": "DUPLICATE_INVOICE"}}),
    ("disputed", {"reason": "QTE_ERR", "note": "Dieci, non dodici"},
     {"code": "DISPUTED", "rejectionDetail": {"reason": "QUANTITY_INCORRECT", "message": "Dieci, non dodici"}}),
    ("disputed", {"reason": "Colli rotti", "note": "Vedi foto"},
     {"code": "DISPUTED", "rejectionDetail": {"reason": "OTHER", "message": "Colli rotti; Vedi foto"}}),
    ("under_query", {"reason": "JUSTIF_ABS"},
     {"code": "SUSPENDED", "rejectionDetail": {"reason": "MISSING_DOCUMENTS"}}),
    ("accepted", {"reason": "DOUBLON"}, {"code": "APPROVED", "message": "DOUBLON"}),
    ("paid", {"on": date(2026, 3, 11)}, {"code": "PAYMENT_SENT", "paymentDate": "2026-03-11"})])
def test_an_answer_is_written_as_the_page_says(response, given, body):
    transport, wire = _iopole(ok({"type": "STATUS", "id": "7b"}, 201))
    run(transport.send_response(KEY, response, **given))
    assert wire.calls[1] == f"POST /v1/invoice/{KEY}/status" and wire.body() == body
    assert wire.seen[1].headers["content-type"] == "application/json"


@pytest.mark.parametrize(("amount", "lines", "payment"), [
    (None, [(20, 100, 20), (5.5, 200, 11)], '[{"vatRate": 5.5, "amount": 211, "currency": "EUR"}, '
                                            '{"vatRate": 20, "amount": 120, "currency": "EUR"}]'),
    (Decimal("331.00"), [(20, 100, 20), (5.5, 200, 11)], '[{"vatRate": 5.5, "amount": 211, "currency": "EUR"}, '
                                                         '{"vatRate": 20, "amount": 120, "currency": "EUR"}]'),
    (Decimal("40.10"), [(20, 100, 20)], '[{"vatRate": 20, "amount": 40.10, "currency": "EUR"}]'),
    (None, [(None, 80, 0)], '[{"vatRate": 0, "amount": 80, "currency": "EUR"}]')])
def test_what_was_collected_is_told_by_rate(amount, lines, payment):
    """``payment``: ``vatRate``, ``amount`` e ``currency`` sono obbligatori in ogni riga."""
    transport, wire = _iopole(_invoice(*lines), ok({"type": "STATUS", "id": "7b"}, 201))
    run(transport.send_response(KEY, "collected", amount=amount, on=date(2026, 12, 23)))
    assert wire.calls[1:] == [f"GET /v1/invoice/{KEY}", f"POST /v1/invoice/{KEY}/status"]
    assert wire.body() == {"code": "PAYMENT_RECEIVED", "paymentDate": "2026-12-23", "payment": json.loads(payment)}
    assert payment.encode() in wire.seen[2].content, "un importo parte con le sue cifre"


@pytest.mark.parametrize(("payable", "collected"), [(20.5, 20.5), (0, 120)])
def test_what_was_paid_before_was_told_before(payable, collected):
    """``payableAmount`` è ciò che resta dopo un acconto, che ha avuto la sua fattura e il suo incasso."""
    monetary = {"invoiceCurrency": "EUR", "payableAmount": {"amount": payable, "currency": "EUR"}}
    transport, wire = _iopole(_invoice((20, 100, 20), monetary=monetary), ok({"type": "STATUS", "id": "7b"}, 201))
    run(transport.send_response(KEY, "collected"))
    assert wire.body()["payment"] == [{"vatRate": 20, "amount": collected, "currency": "EUR"}]


@pytest.mark.parametrize("invoice", [
    _invoice(), _invoice((20, 0, 0)), ok({"invoiceId": KEY, "businessData": {"invoiceId": "2026/0007"}})])
def test_an_invoice_without_rates_was_not_collected(invoice):
    """Un incasso senza importi arriverebbe all'amministrazione vuoto."""
    transport, wire = _iopole(invoice)
    with pytest.raises(ValidationError, match="nessuna aliquota"):
        run(transport.send_response(KEY, "collected", amount=Decimal("10")))
    assert wire.calls[1:] == [f"GET /v1/invoice/{KEY}"]


@pytest.mark.parametrize(("response", "given", "why"), [
    ("refused", {}, "DUPLICATE_INVOICE"), ("disputed", {}, "OTHER"), ("under_query", {}, "MISSING_DOCUMENTS"),
    ("refused", {"reason": "OTHER"}, "DUPLICATE_INVOICE"), ("refused", {"reason": "Mai ordinata"}, "DUPLICATE_INVOICE"),
    ("under_query", {"reason": "DOUBLON"}, "MISSING_DOCUMENTS"), ("disputed", {"reason": "AUTRE"}, "note"),
    ("boh", {}, "sconosciuta")])
def test_an_answer_without_its_reason_does_not_leave(response, given, why):
    """Le due reti lo vogliono (BR-FR-CDV-15 e PEPPOL-T111-R001). La colonna «Allowed status» dice quali motivi vanno
    con quale stato: ``OTHER`` solo con ``DISPUTED``."""
    transport, wire = _iopole()
    with pytest.raises(ValueError, match=why):
        run(transport.send_response(KEY, response, **given))
    assert wire.seen == []


@pytest.mark.parametrize(("amount", "why"), [(Decimal("100"), "aliquote"), (Decimal(0), "zero")])
def test_an_amount_that_cannot_be_told_stops_before(amount, why):
    transport, wire = _iopole(_invoice((20, 100, 20), (5.5, 200, 11)))
    with pytest.raises(ValidationError, match=why):
        run(transport.send_response(KEY, "collected", amount=amount))
    assert [request.method for request in wire.seen] == ["POST", "GET"], "la risposta non è partita"


def test_an_answer_that_gets_lost_is_not_an_invoice_in_doubt():
    transport, _wire = _iopole(lost())
    with pytest.raises(ProviderUnreachable):
        run(transport.send_response(KEY, "accepted"))


# ── le notifiche ───────────────────────────────────────────────────────────


@pytest.mark.parametrize(("code", "kind", "positive"), [
    ("APPROVED", NotificationType.OUTCOME, True), ("MADE_AVAILABLE", NotificationType.DELIVERED, True),
    ("REFUSED", NotificationType.REJECTED, False), ("REJECTED", NotificationType.REJECTED, False),
    ("RECEIVED", None, None), ("CANCELLED", None, None)])
def test_the_notice_of_a_status_is_read(code, kind, positive):
    """L'esempio di «Callback status»."""
    transport, _wire = _iopole()
    told = _step(code, json={"responses": [{"rejectionDetail": {"reason": "DOUBLE_INVOICING", "message": "Déjà payée"}}]})
    found = transport.parse_notification(told)
    assert (found and (found.type, found.positive, found.provider_id, found.message)) == (
        kind and (kind, positive, KEY, "Déjà payée"))
    assert transport.parse_received(told) is None


@pytest.mark.parametrize("code", ["ACCEPTABLE", "UNACCEPTABLE", "REJECTED_F1"])
def test_what_the_administration_says_of_the_legal_data_is_not_an_outcome(code):
    """«einvoicingLegalDataStatus»: la forma è quella di uno stato, con ``fluxType`` in più."""
    transport, _wire = _iopole()
    assert transport.parse_notification(_step(code, fluxType="1")) is None
    assert transport.parse_notification({"transmissionId": "b2c3", "status": {"code": code}}) is None


@pytest.mark.parametrize(("event", "kind", "message"), [
    ({"eventType": "OUTBOUND_INVOICE_DELIVERED",
      "payload": {"invoiceId": KEY, "evidence": {"type": "REM", "xml": "<REMEvidence/>"}}},
     NotificationType.DELIVERED, None),
    ({"eventType": "OUTBOUND_INVOICE_NOT_DELIVERED", "referencedObject": {"type": "INVOICE", "id": KEY},
      "payload": {"error": {"code": "E1", "statusCode": 503, "statusMessage": "Plateforme injoignable"}}},
     NotificationType.NOT_DELIVERED, "Plateforme injoignable")])
def test_an_event_says_whether_the_invoice_was_delivered(event, kind, message):
    transport, _wire = _iopole()
    found = transport.parse_notification({
        "eventId": "550e8400-e29b-41d4-a716-446655440000", "timestamp": "2026-02-09T10:00:00.000Z", **event})
    assert (found.type, found.provider_id, found.message) == (kind, KEY, message)


def test_an_event_about_something_else_is_not_an_outcome():
    transport, _wire = _iopole()
    assert transport.parse_notification({"eventType": "INVOICE_INBOUND_INVALID", "payload": {"invoiceId": "abc123"}}) is None
    told = {"eventType": "OUTBOUND_INVOICE_NOT_DELIVERED", "referencedObject": {"type": "DOCUMENT", "id": "doc456"}}
    assert transport.parse_notification(told).provider_id is None


def test_an_invoice_arrives_in_a_form():
    """«file», «invoiceId», «senderAcceptStatus». I dati di legge di una inviata non hanno il terzo."""
    transport, wire = _iopole()
    form = {"invoiceId": KEY, "senderAcceptStatus": "true"}
    assert transport.parse_received(form).content is None and transport.parse_notification(form) is None
    document = transport.parse_received({**form, "file": UBL})
    assert document.provider_id == KEY and document.invoices()[0].number == "2026/0007"
    assert document.raw == form and document.environment == "production"
    assert transport.parse_received({"invoiceId": KEY, "file": UBL}) is None and wire.seen == []


# ── le due strade di sempre ────────────────────────────────────────────────


def test_who_wrote_it_before_has_the_same_adapter():
    """La forma della 0.12: il nome del preset, senza dire l'ambiente."""
    wire = ScriptedWire(_page(_listed()))
    transport = get_transport("hub", TransportConfig(name="iopole", api_key="gettone", company_id=CUSTOMER, wire=wire))
    assert isinstance(transport, IopoleTransport) and len(run(transport.list_received()).documents) == 1


def test_who_names_another_shape_keeps_it():
    """``extra["responses"]`` di chi chiama: parole sue, e quelle che mancano si rifiutano."""
    transport, _wire = _iopole()
    transport.config.extra["responses"] = {"path": "/v1/invoice/{id}/status", "words": {"accepted": "APPROVED"}}
    with pytest.raises(NotSupported):
        run(transport.send_response(KEY, "refused"))


def _payable() -> tuple[Any, Any]:
    """Una fattura che la rete accetta: dice entro quando si paga (BR-CO-25)."""
    invoice = replace(sale()[1], payments=[Payment(due_date=date(2027, 1, 25))])
    return get_renderer("ubl").render(invoice), invoice


def _simulated(scenario: str = "auto") -> tuple[Any, Any]:
    wire = simulated_wire("iopole", scenario=scenario)
    return transport_for_provider("iopole", environment="simulator", wire=wire), wire


def test_the_simulator_delivers_and_takes_the_answers():
    transport, wire = _simulated()
    announced = [transport.parse_received(hook.payload) for hook in wire.arrival_webhooks()]
    listed = run(_all(transport.received()))
    assert [one.provider_id for one in announced] == [one.provider_id for one in listed]
    assert all(one.invoices() for one in announced)
    key = listed[0].provider_id
    run(transport.send_response(key, "refused", reason="DOUBLON", note="Già pagata"))
    assert simulator_of(transport).arrivals[0].responses == [
        {"word": "REFUSED", "rejectionDetail": {"reason": "DUPLICATE_INVOICE", "message": "Già pagata"}}]
    with pytest.raises(ProviderError, match="400"):
        run(transport.send_response(key, "paid", on=date(2099, 1, 1)))
    run(transport.confirm_received(key))
    assert [one.provider_id for one in run(_all(transport.received(confirm=True)))] == [
        one.provider_id for one in listed[1:]]


def test_the_simulator_finds_again_what_it_took():
    transport, wire = _simulated("timeout_after@send")
    document = _payable()
    with pytest.raises(OutcomeUnknown) as unknown:
        run(transport.transmit(*document))
    found = run(transport.recover(*document, raw=unknown.value.raw))
    assert found.state == "received" and run(transport.fetch_status(found.result.provider_id)).status == "delivered"
    run(transport.send_response(found.result.provider_id, "collected"))
    assert wire.document(found.result.provider_id).notes["responses"][0]["payment"] == [
        {"vatRate": 22.0, "amount": 122.0, "currency": "EUR"}]


def test_the_simulator_tells_what_was_not_delivered():
    transport, wire = _simulated("not_delivered")
    sent = run(transport.transmit(*_payable()))
    told = [transport.parse_notification(hook.payload) for hook in wire.webhooks(sent.provider_id)]
    assert {(one.type, one.provider_id) for one in told if one} == {(NotificationType.NOT_DELIVERED, sent.provider_id)}
