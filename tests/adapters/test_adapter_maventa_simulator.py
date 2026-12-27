"""Il Maventa simulato, con l'adattatore di produzione davanti e con richieste scritte a mano.

Le regole sono quelle di https://documentation.maventa.com/, lette il 2026-12-26 (le pagine sono in
``test_adapter_maventa.py``).
"""
from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from einvoice import get_renderer
from einvoice.errors import ProviderError
from einvoice.mock import MockClock
from einvoice.models import Attachment
from einvoice.simulator import simulated_wire
from einvoice.simulator.model import SimRequest
from einvoice.transport import transport_for_provider
from wire_tools import sale

MONDAY = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
HOST = "https://ax.maventa.com.simulator.invalid"


def run(work: Any) -> Any:
    return asyncio.run(work)


def _simulated(scenario: str = "auto") -> tuple[Any, Any]:
    wire = simulated_wire("maventa", scenario=scenario, clock=MockClock(MONDAY))
    return transport_for_provider("maventa", wire=wire, environment="simulator"), wire


def _payable(country: str = "IT", **changed: Any) -> Any:
    """Una fattura che la rete simulata non scarta: dice quando si paga (BR-CO-25)."""
    invoice = replace(sale(renderer="ubl")[1], payment_terms_note="30 giorni", **changed)
    if country != "IT":
        numbers = {"FR": ("40303265045", "44732829320"), "PL": ("5260001246", "7680002466")}[country]
        parties = [replace(party, vat_number=number, country_code=country,
                           address=replace(party.address, country=country, province=None))
                   for party, number in zip((invoice.seller, invoice.buyer), numbers, strict=True)]
        invoice = replace(invoice, seller=parties[0], buyer=parties[1])
    return get_renderer("ubl").render(invoice), invoice


def _token(wire: Any) -> str:
    """Un token chiesto a mano."""
    form = httpx.QueryParams({
        "grant_type": "client_credentials", "client_id": "azienda", "client_secret": "utente",
        "scope": "global invoice:send invoice:receive", "vendor_api_key": "software"})
    answer = wire.provider.handle(SimRequest.build("POST", f"{HOST}/oauth2/token", {
        "Content-Type": "application/x-www-form-urlencoded"}, str(form).encode()))
    return json.loads(answer.body)["access_token"]


def _direct(wire: Any, method: str, path: str, *, accept: str = "application/json", **sent: Any) -> Any:
    """Una richiesta scritta a mano, senza l'adattatore."""
    request = httpx.Request(method, f"{HOST}/v1/{path}", headers={
        "Authorization": f"Bearer {_token(wire)}", "Accept": accept}, **sent)
    return wire.provider.handle(SimRequest.build(method, str(request.url), dict(request.headers), request.read()))


def _code(answer: Any) -> tuple[int, str]:
    return answer.status, json.loads(answer.body)["code"]


def test_what_arrives_comes_as_it_was_written_with_its_attachments():
    transport, wire = _simulated()
    note = Attachment("ore.pdf", b"%PDF-1.7 ore", "application/pdf")
    italian, polish = sale(renderer="fatturapa")[0].content, _payable("PL", attachments=[note])[0].content
    keys = [wire.arrive(content, at=MONDAY).key for content in (italian, polish)]
    first, second = (run(transport.fetch_received(key)) for key in keys)
    assert (first.content, first.raw["return_format"]) == (italian, "FATTURAPA12")
    assert (second.content, second.raw["return_format"]) == (polish, "PEPPOLBIS30")
    assert run(transport.fetch_attachments(keys[0])) == []
    assert [(one.filename, one.content) for one in run(transport.fetch_attachments(keys[1]))] == [
        ("ore.pdf", b"%PDF-1.7 ore")]


def test_who_wants_peppol_gets_a_conversion_without_attachments():
    _transport, wire = _simulated()
    key = wire.arrive(sale(renderer="fatturapa")[0].content, at=MONDAY).key
    transport = transport_for_provider("maventa", wire=wire, environment="simulator", extra={"return_format": "PEPPOLBIS30"})
    found = run(transport.fetch_received(key))
    invoice, = found.invoices()
    assert found.raw["source_format"] == "FATTURAPA12" and b"AccountingSupplierParty" in found.content
    assert (invoice.number, invoice.attachments) == ("2026/0007", [])


def test_the_list_has_the_whole_card():
    transport, wire = _simulated()
    page = run(transport.list_received(since=MONDAY - timedelta(days=3)))
    keys = [arrival.key for arrival in wire.arrivals if arrival.at >= MONDAY - timedelta(days=3)]
    assert keys and [one.provider_id for one in page] == keys
    assert page.documents[0].sender == "Fornitore d'esempio" and page.documents[0].raw["sender"]["country"] == "FI"


def test_an_italian_invoice_is_answered_too():
    """La risposta si scrive dalla fattura convertita in Peppol."""
    transport, wire = _simulated()
    arrival = wire.arrive(sale(renderer="fatturapa")[0].content, at=MONDAY)
    for _ in range(2):
        run(transport.send_response(arrival.key, "partly_accepted", reason="QTY", note="Una in meno"))
    assert arrival.responses == [{"word": "CA", "reason": "QTY", "note": "Una in meno"}]


def test_only_a_french_invoice_can_be_refused_the_french_way():
    transport, wire = _simulated()
    french = wire.arrive(_payable("FR")[0].content, at=MONDAY)
    for _ in range(2):
        run(transport.send_response(french.key, "refused", reason="DOUBLON", note="Facture en double"))
    assert french.responses == [{"word": "REFUSED", "reason": "DOUBLON", "note": "Facture en double"}]
    with pytest.raises(ProviderError, match="invoice_response_already_terminal"):
        run(transport.send_response(french.key, "refused", reason="CMD_ERR"))
    with pytest.raises(ProviderError, match="invoice_not_in_fr_regulated_flow"):
        run(transport.send_response(wire.arrivals[0].key, "refused", reason="DOUBLON"))


def test_ksef_leaves_its_receipt_and_the_original():
    transport, _wire = _simulated()
    rendered, invoice = _payable("PL")
    sent = run(transport.transmit(rendered, invoice))
    found = {one.kind: one for one in run(transport.fetch_evidence(sent.provider_id))}
    assert set(found) == {"receipt", "original"} and found["original"].content == rendered.content
    assert found["receipt"].filename.endswith("_UPO.xml")


@pytest.mark.parametrize(("scenario", "code"), [
    ("not_delivered", "invoice_sending_failed"), ("late_acceptance", "")])
def test_a_file_was_delivered_only_if_the_invoice_left(scenario, code):
    transport, wire = _simulated(scenario)
    sent = run(transport.transmit(*_payable()))
    answer = _direct(wire, "GET", f"invoices/{sent.provider_id}/delivered_document")
    assert (_code(answer) == (409, code)) if code else answer.status == 200
    assert bool(run(transport.fetch_evidence(sent.provider_id))) is (not code)


def test_the_simulator_refuses_what_maventa_would():
    transport, wire = _simulated()
    key, sent = wire.arrivals[0].key, run(transport.transmit(*_payable())).provider_id
    assert _code(_direct(wire, "GET", f"invoices/{key}?return_format=UBL")) == (400, "invalid_format")
    assert _code(_direct(wire, "GET", f"invoices/{key}?return_format=FA3", accept="application/xml")) == (
        400, "invoice_download_api_error")
    assert _direct(wire, "GET", f"invoices/{key}?return_format=PEPPOLBIS30").status == 406
    assert _code(_direct(wire, "GET", "invoices/SIM-IN-20261213")) == (404, "not_found"), "era domenica"
    assert _code(_direct(wire, "GET", f"invoices/{sent}/files/un-altro")) == (404, "not_found")
    assert _direct(wire, "GET", f"invoices/{key}/invoice_events").status == 404
    assert _direct(wire, "GET", "invoices?direction=RECEIVED&sort=received_at&per_page=101").status == 400
    assert _direct(wire, "PATCH", "documents").status == 404


def test_the_simulator_reads_the_answer_it_is_given():
    transport, wire = _simulated()
    arrival = wire.arrivals[0]
    run(transport.send_response(arrival.key, "accepted"))
    content = wire.log.of("respond")[-1].request_body.partition(b"text/xml\r\n\r\n")[2].partition(b"\r\n--")[0]
    good = {"recipient_eia": "0216:99999917", "recipient_operator": "PEPPOL"}
    for data, file, code in (
            (good, content, None), ({**good, "recipient_eia": "0216:1"}, content, "invalid_parameters"),
            ({"recipient_eia": "0216:99999917"}, content, "invalid_parameters"),
            (good, b"<ApplicationResponse/>", "invalid_parameters")):
        answer = _direct(wire, "POST", "documents", data=data, files={"file": ("response.xml", file, "text/xml")})
        assert (json.loads(answer.body).get("code"), answer.status) == (code, 400 if code else 201)
    asked = _direct(wire, "GET", "lookup/receivers?network=PEPPOL&eia=0216%3A1&document_type=INVOICE_RESPONSE")
    assert (asked.status, asked.body) == (200, b"[]")


def test_the_notifications_of_the_simulator_are_the_ones_of_the_page():
    transport, wire = _simulated()
    sent = run(transport.transmit(*_payable()))
    told = [hook.payload for hook in (*wire.webhooks(), *wire.arrival_webhooks())]
    arrived = [found for payload in told if (found := transport.parse_received(payload))]
    assert {one.provider_id: (one.number, one.received_at) for one in arrived} == {
        one.key: (one.invoice.number, one.at) for one in wire.arrivals}
    outgoing = [found for payload in told if (found := transport.parse_notification(payload))]
    assert {(one.provider_id, one.type.value) for one in outgoing} == {(sent.provider_id, "delivered")}
