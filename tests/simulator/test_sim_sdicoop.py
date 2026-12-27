"""SdICoop simulato: buste e ricevute secondo i WSDL e gli XSD ufficiali."""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import httpx
import pytest
from lxml import etree
from sim_tools import START, adapter, run, sale_for, send, simulated

from einvoice import InvoiceState, Lifecycle, get_renderer
from einvoice.errors import OutcomeUnknown, ProviderError, ProviderUnreachable
from einvoice.mock import MockClock
from einvoice.simulator import is_simulated_id, simulated_wire
from einvoice.transport.sdicoop import (
    SOAP_ACTIONS,
    build_soap_request,
    parse_sdicoop_request,
    sdicoop_response,
)
from test_mock_environment import _it
from test_mock_sdi import MESSAGES
from test_sdicoop import _payload, _schema

SENDING = _schema("TrasmissioneTypes_v1.0.xsd")
CALLS = _schema("TrasmissioneTypes_v1.1.xsd")
RECEIVING = _schema("RicezioneTypes_v1.0.xsd")
#: Scenario → le ricevute che SdI manda, per un privato e per la PA.
RECEIPTS = {
    ("auto", False): ["RC"], ("auto", True): ["RC", "DT"],
    ("rejected", False): ["NS"], ("rejected", True): ["NS"],
    ("not_delivered", False): ["MC"], ("not_delivered", True): ["MC", "AT"],
    ("accepted", True): ["RC", "NE"], ("refused", True): ["RC", "NE"],
    ("deadline_passed", True): ["RC", "DT"],
}


def _answer(wire):
    return etree.fromstring(wire.log.exchanges[-1].response_body).find("{*}Body")[0]


@pytest.mark.parametrize("scenario", ["auto", "rejected"])
def test_the_answer_to_a_file_passes_the_official_schema(scenario):
    transport, wire = simulated("sdicoop", scenario)
    result = send(transport, "sdicoop")
    SENDING.assertValid(_answer(wire))
    assert is_simulated_id(result.sdi_id) and result.status == "submitted"


@pytest.mark.parametrize(("scenario", "code"), [
    ("rejected:EI01", "EI01"), ("rejected:EI02", "EI02"), ("rejected:EI04", "EI04"), ("forbidden", "EI03")])
def test_an_immediate_refusal_passes_the_official_schema(scenario, code):
    transport, wire = simulated("sdicoop", scenario)
    with pytest.raises(ProviderError) as caught:
        send(transport, "sdicoop")
    answer = _answer(wire)
    assert answer.findtext("Errore") == code == caught.value.code
    assert is_simulated_id(caught.value.raw["IdentificativoSdI"]) and wire.documents == []
    if code != "EI04":  # le istruzioni 3.3 lo aggiungono, lo schema pubblicato non lo elenca
        SENDING.assertValid(answer)


@pytest.mark.parametrize(("scenario", "answer"), [("auto", "ES01"), ("rejected:ES00", "ES00"),
                                                  ("forbidden@outcome", "ES00")])
def test_the_answer_to_an_outcome_passes_the_official_schema(scenario, answer):
    transport, wire = simulated("sdicoop", scenario)
    said = run(transport.send_customer_outcome("123456789012", "IT01234567897_00001_EC_001.xml", b"<x/>"))
    RECEIVING.assertValid(_answer(wire))
    assert _answer(wire).findtext("Esito") == answer
    assert answer in str(said)


@pytest.mark.parametrize(("scenario", "public"), sorted(RECEIPTS))
def test_every_receipt_is_a_call_of_sdi_as_the_wsdl_describes_it(scenario, public):
    transport, wire = simulated("sdicoop", scenario)
    result = send(transport, "sdicoop", public=public)
    kinds = []
    for call in wire.webhooks(result.provider_id):
        message = parse_sdicoop_request(call.body, call.headers["Content-Type"])
        payload = _payload(call.body, call.headers["Content-Type"])
        CALLS.assertValid(payload)
        receipt = etree.fromstring(message.file)
        MESSAGES["pa" if public else "b2b"].assertValid(receipt)
        assert receipt.findtext("IdentificativoSdI") == message.sdi_id == result.sdi_id
        assert call.headers["SOAPAction"].strip('"') in SOAP_ACTIONS.values()
        assert sdicoop_response(message)[0] == 202  # una chiamata a senso unico
        kinds.append(message.filename.split("_")[2])
    assert kinds == RECEIPTS[scenario, public]


@pytest.mark.parametrize(("scenario", "public", "state"), [
    ("auto", False, InvoiceState.DELIVERED), ("rejected", False, InvoiceState.REJECTED),
    ("accepted", True, InvoiceState.ACCEPTED), ("refused", True, InvoiceState.REJECTED),
])
def test_the_receipts_move_the_invoice(scenario, public, state):
    transport, wire = simulated("sdicoop", scenario)
    send(transport, "sdicoop", public=public)
    lifecycle = Lifecycle(InvoiceState.SENT)
    for call in wire.webhooks():
        lifecycle.apply(transport.parse_notification(call.payload))
    assert lifecycle.state is state


def test_the_receipts_come_when_the_network_sends_them():
    """Coi tempi nominali: la consegna dopo un'ora, i termini dopo quindici giorni."""
    transport, wire = simulated("sdicoop", "deadline_passed", clock=MockClock(START), step="nominal")
    send(transport, "sdicoop", public=True)
    assert wire.webhooks() == []
    wire.advance(hours=1)
    assert [call.kind for call in wire.webhooks()] == ["RC"]
    wire.advance(days=15)
    assert [(call.kind, call.at) for call in wire.webhooks()] == [
        ("RC", START + timedelta(hours=1)), ("DT", START + timedelta(days=15, hours=1))]


def test_the_file_arrives_byte_for_byte_through_mtom():
    transport, wire = simulated("sdicoop")
    rendered, _ = sale_for("sdicoop")
    send(transport, "sdicoop")
    assert "multipart/related" in wire.log.exchanges[0].request_headers["content-type"]
    assert wire.documents[0].content == rendered.content


def test_after_a_lost_answer_a_second_file_is_discarded_as_a_duplicate():
    """SdICoop non ha una chiamata per sapere com'è andata: chi rimanda riceve lo scarto
    00002 (stesso nome) e 00404 (stessa fattura), e la prima resta l'unica emessa."""
    transport, wire = simulated("sdicoop", "timeout_after*1")
    with pytest.raises(OutcomeUnknown):
        send(transport, "sdicoop")
    again = send(transport, "sdicoop")
    first, second = wire.documents
    assert (first.rejected, second.rejected) == (False, True)
    discard = next(call for call in wire.webhooks() if call.kind == "NS")
    receipt = parse_sdicoop_request(discard.body, discard.headers["Content-Type"]).receipt
    assert [error.code for error in receipt.errors] == ["00002", "00404"]
    assert again.sdi_id == second.network_id != first.network_id


@pytest.mark.parametrize("scenario", ["bad_credentials", "expired_token"])
def test_a_refused_certificate_is_a_connection_that_does_not_open(scenario):
    transport, wire = simulated("sdicoop", scenario)
    with pytest.raises(ProviderUnreachable):
        send(transport, "sdicoop")
    assert not wire.documents


def _post(wire, body: bytes, headers: dict[str, str]) -> httpx.Response:
    async def go() -> httpx.Response:
        async with wire.http(timeout=5) as client:
            return await client.post("https://sdi.simulator.invalid/ricevi_file", content=body, headers=headers)
    return run(go())


@pytest.mark.parametrize("fields", [
    [("NomeFile", "corto"), ("File", b"<x/>")],
    [("NomeFile", "IT01234567897/00001.xml"), ("File", b"<x/>")],
    [("File", b"<x/>")],
])
def test_a_name_outside_the_schema_is_a_fault(fields):
    wire = simulated_wire("sdicoop")
    response = _post(wire, *build_soap_request("RiceviFile", fields))
    assert response.status_code == 500
    assert b"Fault" in response.content and b"NomeFile" in response.content
    assert not wire.documents


def test_an_envelope_of_another_operation_is_a_fault():
    wire = simulated_wire("sdicoop")
    body, headers = build_soap_request("NotificaEsito", [("NomeFile", "IT01234567897_00001.xml"),
                                                         ("File", b"<x/>")])
    response = _post(wire, body, {**headers, "SOAPAction": f'"{SOAP_ACTIONS["RiceviFile"]}"'})
    assert response.status_code == 500 and b"fileSdIAccoglienza" in response.content
    assert _post(wire, b"", {"SOAPAction": '"altro"'}).status_code == 404


@pytest.mark.parametrize("scenario", ["gateway_timeout:500", "unreadable"])
def test_an_answer_that_says_nothing_does_not_lose_the_file(scenario):
    transport, wire = simulated("sdicoop", scenario)
    with pytest.raises(ProviderError):
        send(transport, "sdicoop")
    assert len(wire.documents) == 1


@pytest.mark.parametrize(("now", "today"), [
    (datetime(2026, 12, 26, 23, 30, tzinfo=UTC), date(2026, 12, 27)),
    (datetime(2027, 7, 1, 22, 30, tzinfo=UTC), date(2027, 7, 2)),
])
def test_an_invoice_of_today_sent_after_midnight_is_not_discarded(now, today):
    def outcome(day: date) -> str:
        wire = simulated_wire("sdicoop", clock=MockClock(now), step=timedelta(0))
        invoice = _it(date=day)
        run(adapter("sdicoop", wire=wire).transmit(get_renderer("fatturapa").render(invoice), invoice))
        return wire.webhooks()[0].kind

    assert outcome(today) == "RC"
    assert outcome(today + timedelta(days=1)) == "NS"
