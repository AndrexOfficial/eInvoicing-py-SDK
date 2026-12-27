"""Il Qvalia simulato, con l'adattatore di produzione davanti e con richieste scritte a mano.

Le regole sono quelle di https://api.qvalia.io/api-documentation/apis/transaction-api, lette il 2026-12-26.
"""
from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest

from einvoice import DocumentType, get_renderer
from einvoice.errors import DocumentRejected
from einvoice.mock import MockClock
from einvoice.simulator import simulated_wire
from einvoice.simulator.model import SimRequest
from einvoice.transport import transport_for_provider
from wire_tools import sale

MONDAY = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
#: I campi di una notifica, dalla tabella «Top level» di …/partner-api/webhooks/webhook-payload.
TOLD = {"eventId", "eventType", "accountRegNo", "documentType", "direction", "integrationId", "occurredAt",
        "documentId", "globalTransactionId", "status", "error", "peppol_metadata"}


def run(work: Any) -> Any:
    return asyncio.run(work)


def _everything(transport: Any, **asked: Any) -> list[Any]:
    async def read() -> list[Any]:
        return [document async for document in transport.received(**asked)]
    return run(read())


def _simulated() -> tuple[Any, Any]:
    wire = simulated_wire("qvalia", clock=MockClock(MONDAY))
    return transport_for_provider("qvalia", wire=wire, environment="simulator"), wire


def _payable(kind: DocumentType = DocumentType.INVOICE) -> Any:
    """Un documento che la rete simulata non scarta: dice quando si paga (BR-CO-25)."""
    invoice = replace(sale(renderer="ubl", kind=kind)[1], payment_terms_note="30 giorni")
    return get_renderer("ubl").render(invoice), invoice


def _direct(wire: Any, method: str, path: str, content: bytes = b"", **headers: str) -> Any:
    """Una richiesta scritta a mano, senza l'adattatore."""
    return wire.provider.handle(SimRequest.build(
        method, f"https://api.qvalia.com.simulator.invalid/transaction/SIM/{path}",
        {"Authorization": "chiave", "Content-Type": "application/xml",
         **{name.replace("_", "-"): value for name, value in headers.items()}}, content))


def test_a_credit_note_makes_the_whole_trip():
    transport, wire = _simulated()
    sent = run(transport.transmit(*_payable(DocumentType.CREDIT_NOTE)))
    assert run(transport.fetch_status(sent.provider_id)).status == "delivered"
    assert [one.path.split("/", 3)[3] for one in wire.log.of("status")] == [
        "invoices/outgoing/status", "creditnotes/outgoing/status"]


def test_every_kind_of_document_arrives_in_its_list():
    transport, wire = _simulated()
    before = len(wire.arrivals)
    credit = sale("NC-1", renderer="ubl", kind=DocumentType.CREDIT_NOTE)[0].content
    billed = sale("SB-1", renderer="ubl")[0].content.replace(
        b"urn:fdc:peppol.eu:2017:poacc:billing:3.0", b"urn:fdc:peppol.eu:2017:poacc:selfbilling:3.0")
    keys = [wire.arrive(content, at=MONDAY).key for content in (credit, billed)]
    found = {one.provider_id: one for one in _everything(transport, confirm=True)}
    assert len(found) == before + 2 and all(one.confirmed for one in wire.arrivals)
    assert [found[key].raw["list"] for key in keys] == ["creditnotes", "selfbillinginvoices"]
    assert _everything(transport, confirm=True) == [], "un secondo giro non porta niente"


def test_reading_marks_and_looking_does_not():
    transport, wire = _simulated()
    key = wire.arrivals[0].key
    run(transport.fetch_received(key))
    assert not any(one.confirmed for one in run(transport.list_received()))
    run(transport.confirm_received(key))
    run(transport.confirm_received(key))
    assert [one.provider_id for one in run(transport.list_received()) if one.confirmed] == [key]


def test_the_same_number_to_the_same_buyer_is_refused_with_the_first():
    transport, wire = _simulated()
    rendered, invoice = _payable()
    first = run(transport.transmit(rendered, invoice))
    changed = replace(rendered, content=rendered.content.replace(b"Cena", b"Pranzo"))
    with pytest.raises(DocumentRejected, match="Duplicate document") as refused:
        run(transport.transmit(changed, invoice))
    assert first.provider_id in str(refused.value.raw)
    assert _direct(wire, "POST", "invoices/outgoing?overwrite=true", changed.content).status == 200


def test_the_simulator_refuses_what_qvalia_would():
    _hub, wire = _simulated()
    invoice, credit = (_payable(kind)[0].content for kind in (DocumentType.INVOICE, DocumentType.CREDIT_NOTE))
    assert _direct(wire, "POST", "invoices/outgoing", credit).status == 422, "è dell'altro elenco"
    assert _direct(wire, "POST", "invoices/outgoing", invoice, Idempotency_Key="una-chiave").status == 200
    assert _direct(wire, "POST", "creditnotes/outgoing", credit, Idempotency_Key="una-chiave").status == 400
    assert _direct(wire, "POST", "invoiceresponses/outgoing", b"<ApplicationResponse/>").status == 422
    assert _direct(wire, "GET", "invoices/incoming/status?from=14/12/2026").status == 400
    assert _direct(wire, "GET", "invoices/incoming/status?limit=tanti").status == 400
    assert _direct(wire, "GET", "invoices/incoming/readcreditnotes").status == 404


def test_who_does_not_ask_how_many_gets_three():
    """``limit``: «default: 3». In XML ce n'è sempre uno."""
    _hub, wire = _simulated()
    assert len(wire.arrivals) > 3
    assert _direct(wire, "GET", "invoices/incoming/status").body.count(b'"readAt"') == 3
    one = _direct(wire, "GET", "invoices/incoming", Accept="application/xml")
    assert one.headers["integrationid"] == wire.arrivals[-1].key and one.body == wire.arrivals[-1].content
    assert _direct(wire, "GET", "creditnotes/incoming/status").status == 204


def test_an_answer_is_taken_once():
    transport, wire = _simulated()
    arrival = wire.arrivals[0]
    for _ in range(2):
        run(transport.send_response(arrival.key, "partly_accepted", reason="QTY", note="Una in meno",
                                    amount=Decimal("10")))
    assert arrival.responses == [{"word": "CA", "reason": "QTY", "note": "Una in meno"}]
    run(transport.send_response(arrival.key, "paid"))
    assert [told["word"] for told in arrival.responses] == ["CA", "PD"]


def test_the_notifications_of_the_simulator_are_the_ones_of_the_page():
    transport, wire = _simulated()
    sent = run(transport.transmit(*_payable()))
    told = [hook.payload for hook in (*wire.webhooks(), *wire.arrival_webhooks())]
    arrived = [found for payload in told if (found := transport.parse_received(payload))]
    assert {one.provider_id: one.number for one in arrived} == {
        one.key: one.invoice.number for one in wire.arrivals}
    outgoing = [found for payload in told if (found := transport.parse_notification(payload))]
    assert {(one.provider_id, one.type.value) for one in outgoing} == {(sent.provider_id, "delivered")}
    assert all(set(payload) <= TOLD for payload in told)
