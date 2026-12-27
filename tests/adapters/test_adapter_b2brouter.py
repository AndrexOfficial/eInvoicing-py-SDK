"""B2Brouter: le fatture ricevute, le ricevute della rete, le risposte.

Le pagine, lette il 2026-12-26:
https://docs.b2brouter.net/en/developers/common-use-cases/receive-integrate-and-manage-received-invoices/,
https://docs.b2brouter.net/en/developers/essential-guides/download-invoice/,
https://developer.b2brouter.net/reference/get-invoices, …/list-invoice-responses, …/mark-as-invoice,
…/ack-invoice. Gli esempi sono i loro. L'invio e lo stato si provano in ``test_presets_networks.py``.
"""
from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import httpx
import pytest

from einvoice.errors import CredentialsRejected, NotSupported, ProviderError
from einvoice.mock import MockClock
from einvoice.simulator import simulated_wire, simulator_of
from einvoice.simulator.model import SimRequest
from einvoice.transport import transport_for_provider
from einvoice.transport.adapters.b2brouter import B2BRouterTransport
from einvoice.transport.base import TransportConfig
from einvoice.transport.generic_hub import GenericHubTransport
from einvoice.transport.registry import get_transport
from wire_tools import ScriptedWire, lost, ok, sale

BASE = "https://api.b2brouter.net"
XML = b'<?xml version="1.0" encoding="UTF-8"?><Invoice xmlns="urn:oasis"/>'
CDAR = b'<?xml version="1.0" encoding="UTF-8"?><CrossDomainAcknowledgementAndResponse/>'
#: Un servizio fermo: risponde 200.
PAGE = b"<!doctype html><html><body>Maintenance</body></html>"
#: mark-as-invoice: «State successfully switched - returns full invoice representation».
SWITCHED = {"invoice": {"id": 105337, "type": "ReceivedInvoice", "number": "2", "state": "refused"}}
#: Le voci dell'elenco nella guida, coi campi di ``InvoiceReduced``.
LISTED = {"invoices": [
    {"id": 105337, "type": "ReceivedInvoice", "number": "2", "date": "2026-12-20", "state": "new", "total": 107.1,
     "currency": "EUR", "created_at": "2026-12-24T09:36:18Z", "from_net_id": "110012345",
     "contact": {"id": 9, "name": "Fornitore Srl", "tin_value": "IT01234567897", "tin_scheme": "0211"}},
    {"id": 105332, "type": "ReceivedInvoice", "number": "1", "date": "2026-12-19", "state": "received",
     "total": 178.5, "currency": "EUR", "created_at": "2026-12-23T08:00:00Z", "contact": None}],
    "total_count": 2, "offset": 0, "limit": 25}
#: L'esempio di list-invoice-responses, e una risposta senza file.
ANSWERS = {"responses": [
    {"event_name": "notification_sent", "source": "network", "received_at": "2026-08-01T09:00:00.000Z",
     "attachment": None},
    {"event_name": "notification_c4_state_refused", "source": "fr.dgfip", "received_at": "2026-08-01T10:00:00.000Z",
     "attachment": {
         "id": 1, "filename": "cdar_F1_210_9f2a41c7.xml", "content_type": "application/xml", "filesize": 2048,
         "category": None, "created_at": "2026-08-01T10:00:00.000Z",
         "download_url": "https://api.b2brouter.net/attachments/download/1/cdar_F1_210_9f2a41c7.xml"}}]}


def run(work: Any) -> Any:
    return asyncio.run(work)


def hub(wire: Any, **config: Any) -> B2BRouterTransport:
    found = transport_for_provider("b2brouter", wire=wire, **{
        "environment": "sandbox", "api_key": "test_0f1e2d3c", "company_id": "211162", **config})
    assert isinstance(found, B2BRouterTransport)
    return found


def _file(content: bytes = XML, status: int = 200, **headers: str) -> httpx.Response:
    return httpx.Response(status, content=content, headers={name.replace("_", "-"): value
                                                            for name, value in headers.items()})


# ── ciò che arriva ─────────────────────────────────────────────────────────


def test_the_received_invoices_are_asked_as_the_guide_says():
    wire = ScriptedWire(ok(LISTED))
    page = run(hub(wire).list_received(since=date(2026, 12, 24)))
    request = wire.seen[0]
    assert str(request.url) == f"{BASE}/accounts/211162/invoices?type=ReceivedInvoice&limit=100&offset=0"
    assert request.headers["X-B2B-API-Key"] == "test_0f1e2d3c"
    assert request.headers["X-B2B-API-Version"] == "2026-06-26"
    found, = page.documents  # l'altra è arrivata prima del giorno chiesto
    assert (found.provider_id, found.number, found.issued_on, found.sender, found.sdi_id) == (
        "105337", "2", date(2026, 12, 20), "IT01234567897", "110012345")
    assert found.received_at == datetime(2026, 12, 24, 9, 36, 18, tzinfo=UTC)
    assert page.next is None


def test_a_full_page_has_another_one_after():
    wire = ScriptedWire(ok(LISTED), ok({"invoices": []}))
    transport = hub(wire)
    page = run(transport.list_received(limit=2))
    assert page.next == "2" and len(page.documents) == 2
    assert run(transport.list_received(after=page.next, limit=2)).documents == []
    assert [str(request.url.query, "ascii").partition("&")[2] for request in wire.seen] == [
        "limit=2&offset=0", "limit=2&offset=2"]


def test_the_original_is_downloaded_and_then_acknowledged():
    wire = ScriptedWire(_file(Content_Disposition='attachment; filename="IT01234567897_00001.xml"'),
                        ok({"invoice": {"id": 105337, "state": "received"}}))
    transport = hub(wire)
    document = run(transport.fetch_received("105337"))
    assert (document.content, document.filename) == (XML, "IT01234567897_00001.xml")
    run(transport.confirm_received("105337"))
    assert wire.calls == ["GET /invoices/105337/as/original", "POST /invoices/105337/ack"]
    assert wire.seen[1].content == b""


def test_the_notice_of_an_arrival_is_read():
    """L'avviso: codice, orario e dati (webhooks; «received_invoice.created»)."""
    transport = hub(ScriptedWire())
    payload = {"code": "received_invoice.created", "triggered_at": 1732530071,
               "data": {"invoice_id": 105337, "account_id": 211162, "state": "new"}}
    found = transport.parse_received(payload)
    assert found is not None and found.provider_id == "105337"
    assert transport.parse_notification(payload) is None
    assert transport.parse_received({"code": "issued_invoice.state_change", "data": {"invoice_id": 1}}) is None


# ── le prove ───────────────────────────────────────────────────────────────


def test_the_evidence_is_the_legal_file_and_the_answers_of_the_network():
    wire = ScriptedWire(_file(XML), ok(ANSWERS), _file(CDAR))
    legal, answer = run(hub(wire).fetch_evidence("85373"))
    assert wire.calls == ["GET /invoices/85373/as/legal", "GET /invoices/85373/responses",
                          "GET /attachments/download/1/cdar_F1_210_9f2a41c7.xml"]
    assert all(request.headers["X-B2B-API-Key"] == "test_0f1e2d3c" for request in wire.seen)
    assert (legal.kind, legal.content, legal.provider_id) == ("original", XML, "85373")
    assert (answer.kind, answer.content, answer.filename) == ("receipt", CDAR, "cdar_F1_210_9f2a41c7.xml")
    assert answer.at == datetime(2026, 8, 1, 10, tzinfo=UTC) and answer.raw["source"] == "fr.dgfip"


@pytest.mark.parametrize("name, content", [
    ("cdar.xml", PAGE), ("cdar.xml", b""), ("cdar.xml", b'{"error": {"message": "Busy"}}'), ("esito.txt", PAGE),
    ("esito.txt", b"")])
def test_a_receipt_is_the_file_and_not_what_came_in_its_place(name, content):
    """Una ricevuta si conserva per anni: al suo posto ci starebbe una pagina di manutenzione."""
    listed = {"responses": [{**ANSWERS["responses"][1], "attachment": {"id": 1, "filename": name}}]}
    with pytest.raises(ProviderError, match=r"non porta un documento|una pagina web|è vuoto"):
        run(hub(ScriptedWire(_file(XML), ok(listed), _file(content))).fetch_evidence("85373"))


def test_a_receipt_of_another_kind_stays_as_it_is():
    listed = {"responses": [{**ANSWERS["responses"][1], "attachment": {"id": 1, "filename": "esito.txt"}}]}
    _legal, answer = run(hub(ScriptedWire(_file(XML), ok(listed), _file(b"accettata"))).fetch_evidence("85373"))
    assert (answer.content, answer.filename) == (b"accettata", "esito.txt")


def test_before_the_invoice_leaves_there_is_no_evidence():
    """«If the invoice has no legal document yet … the call answers 422»."""
    wire = ScriptedWire(ok({"errors": ["The invoice has no legal document"]}, 422), ok({"responses": []}))
    assert run(hub(wire).fetch_evidence("85373")) == []


def test_an_answer_without_the_list_is_not_an_empty_list():
    with pytest.raises(ProviderError, match="non porta l'elenco"):
        run(hub(ScriptedWire(_file(), ok({"invoice": {}}))).fetch_evidence("85373"))


# ── le risposte ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("said, more, body", [
    # L'esempio della guida.
    ("refused", {"note": "Missing PO number"}, {"state": "refused", "reason": "Missing PO number"}),
    ("refused", {"note": "Totale errato", "reason": "MONTANTTOTAL_ERR"},
     {"state": "refused", "reason": "Totale errato", "reason_code": "MONTANTTOTAL_ERR"}),
    ("accepted", {}, {"state": "accepted"}),
    ("acknowledged", {}, {"state": "read"}),
    ("paid", {}, {"state": "paid"}),
    ("disputed", {"note": "Prix unitaire erroné"},
     {"state": "annotated", "reason": "Prix unitaire erroné", "dispute": True}),
    ("partly_accepted", {"note": "Manca un collo", "amount": Decimal("600.10")},
     {"state": "accepted", "reason": "Manca un collo", "amount": 600.1}),
    ("collected", {"on": date(2026, 11, 2)}, {"state": "paid", "payment_date": "2026-11-02"}),
    ("collected", {}, {"state": "paid"}),
])
def test_a_response_changes_the_state(said, more, body):
    wire = ScriptedWire(ok(SWITCHED))
    run(hub(wire).send_response("105337", said, **more))
    assert wire.calls == ["POST /invoices/105337/mark_as"]
    assert wire.seen[0].headers["Content-Type"] == "application/json"
    assert wire.body() == body


def test_an_amount_travels_only_with_a_partial_approval():
    """``accepted`` con un importo vorrebbe dire «approvata in parte»."""
    wire = ScriptedWire(ok(SWITCHED))
    run(hub(wire).send_response("105337", "accepted", amount=Decimal("10"), reason="REF", on=date(2026, 12, 26)))
    assert wire.body() == {"state": "accepted"}


@pytest.mark.parametrize("said, more, why", [
    ("disputed", {}, "note"), ("disputed", {"reason": "PU_ERR"}, "note"),
    ("partly_accepted", {"amount": Decimal("10")}, "note"), ("partly_accepted", {"note": "Manca"}, "amount"),
    ("boh", {}, "sconosciuta")])
def test_what_b2brouter_would_refuse_does_not_leave(said, more, why):
    wire = ScriptedWire()
    with pytest.raises(ValueError, match=why):
        run(hub(wire).send_response("105337", said, **more))
    assert wire.seen == []


@pytest.mark.parametrize("told", [PAGE, b"", b"{}"], ids=["page", "nothing", "empty"])
def test_a_yes_carries_the_invoice(told):
    """Presa per un sì, una pagina di manutenzione farebbe credere dato un rifiuto mai partito."""
    with pytest.raises(ProviderError, match="non si sa se la risposta è arrivata"):
        run(hub(ScriptedWire(_file(told))).send_response("105337", "refused", note="Missing PO number"))


def test_a_response_b2brouter_does_not_have():
    wire = ScriptedWire()
    with pytest.raises(NotSupported, match="Sospesa"):
        run(hub(wire).send_response("105337", "under_query"))
    assert wire.seen == []


def test_a_part_of_an_invoice_is_not_declared_collected():
    """«the date of the payment that closes the invoice»: https://developer.b2brouter.net/reference/mark-as-invoice."""
    wire = ScriptedWire()
    with pytest.raises(NotSupported, match="chiude la fattura"):
        run(hub(wire).send_response("105337", "collected", amount=Decimal("50")))
    assert wire.seen == []


def test_a_refused_change_of_state_says_why():
    """Gli errori hanno due forme: ``errors`` e ``error``."""
    wire = ScriptedWire(ok({"errors": ["The invoice cannot be marked as new"]}, 422),
                        ok({"error": {"code": "forbidden", "message": "Account archived", "param": None,
                                      "type": "invalid_request_error"}}, 403), lost())
    transport = hub(wire)
    with pytest.raises(ProviderError, match=r"cannot be marked as new$"):
        run(transport.send_response("105337", "accepted"))
    with pytest.raises(CredentialsRejected, match="Account archived"):
        run(transport.send_response("105337", "accepted"))
    with pytest.raises(ProviderError, match="Nessun documento è partito"):
        run(transport.send_response("105337", "accepted"))


# ── chi scrive come prima ──────────────────────────────────────────────────


def test_the_form_of_0_12_sends_as_it_did():
    wire = ScriptedWire(ok({"invoice": {"id": 85373, "state": "new"}}, 201))
    transport = get_transport("hub", TransportConfig(name="b2brouter", sandbox=False, api_key="prod_1",
                                                     company_id="211162", base_url=BASE, wire=wire))
    assert isinstance(transport, B2BRouterTransport)
    assert run(transport.transmit(*sale(renderer="ubl"))).provider_id == "85373"
    assert wire.calls == ["POST /accounts/211162/invoices/import"]


def test_who_writes_the_path_keeps_the_configurable_hub():
    found = transport_for_provider("b2brouter", environment="sandbox", api_key="test_1", company_id="1",
                                   wire=ScriptedWire(), extra={"upload_path": "/mio"})
    assert type(found) is GenericHubTransport


# ── col simulatore ─────────────────────────────────────────────────────────


def _simulated() -> tuple[B2BRouterTransport, Any]:
    wire = simulated_wire("b2brouter", scenario="delivered",
                          clock=MockClock(datetime(2026, 12, 26, 9, 30, tzinfo=UTC)))
    return hub(wire, environment="simulator"), wire


def test_an_invoice_and_its_receipts_with_the_simulator():
    transport, _wire = _simulated()
    sent = run(transport.transmit(*sale()))
    assert (run(transport.fetch_status(sent.provider_id)).status) == "delivered"
    original, *receipts = run(transport.fetch_evidence(sent.provider_id))
    assert original.kind == "original" and original.content == sale()[0].content
    assert receipts and all((one.kind, bool(one.content), one.at is not None) == ("receipt", True, True)
                            for one in receipts)


def test_the_whole_way_of_a_received_invoice_with_the_simulator():
    transport, wire = _simulated()
    arrival = wire.arrive(sale("F-77", renderer="ubl")[0].content)
    page = run(transport.list_received())
    assert arrival.key in {document.provider_id for document in page.documents}
    assert run(transport.fetch_received(arrival.key)).invoices()[0].number == "F-77"
    run(transport.send_response(arrival.key, "disputed", note="Prezzo sbagliato"))
    run(transport.send_response(arrival.key, "partly_accepted", note="Manca un collo", amount=Decimal("60.5")))
    assert [one["word"] for one in arrival.responses] == ["annotated", "accepted"]
    run(transport.confirm_received(arrival.key))
    assert arrival.key not in {document.provider_id for document in run(transport.list_received()).documents}


@pytest.mark.parametrize("body, why", [
    ('{"state": "annotated", "dispute": true}', "dispute"),
    ('{"state": "accepted", "amount": 10}', "amount"),
    ('{"state": "refused", "reason": "no", "amount": 10}', "amount"),
    ('{"state": "accepted", "reason": "ok", "amount": 10.005}', "amount"),
    ('{"state": "accepted", "reason": "ok", "amount": "10"}', "amount"),
    ('{"state": "paid", "payment_date": "2026-12-01"}', "payment_date"),
    ('{"state": "closed"}', "cannot be marked")])
def test_the_simulator_refuses_what_b2brouter_refuses(body, why):
    transport, wire = _simulated()
    arrival = wire.arrive(sale("F-78", renderer="ubl")[0].content)
    answer = simulator_of(transport).provider.handle(SimRequest.build(
        "POST", f"{BASE}/invoices/{arrival.key}/mark_as",
        {"X-B2B-API-Key": "test_0f1e2d3c", "X-B2B-API-Version": "2026-06-26", "Content-Type": "application/json"},
        body.encode()))
    assert answer.status == 422 and why in answer.json()["errors"][0]
    assert arrival.responses == []
