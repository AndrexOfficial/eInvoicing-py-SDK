"""ISDS simulato, con l'adattatore di produzione davanti e le regole dei manuali.

Le pagine sono in ``test_adapter_isds.py``, lette il 2026-12-26.
"""
from __future__ import annotations

import base64
from datetime import timedelta
from typing import Any
from xml.etree import ElementTree as ET

import pytest
from test_adapter_chorus_pro import in_pdf
from test_adapter_isds import BOX, IS, LIVE, NAMESPACE, NOON, TAKEN, TOWN, bill, boxes, run, seen

from einvoice import Attachment, Party
from einvoice.errors import CredentialsRejected, DocumentRejected, OutcomeUnknown, ValidationError
from einvoice.mock import MockClock
from einvoice.signer import extract_p7m
from einvoice.simulator import simulated_wire
from einvoice.simulator.model import SimRequest
from einvoice.transport import transport_for_provider

SEALED = "http://isds.czebox.cz/v20"
SOAP = '<e:Envelope xmlns:e="http://schemas.xmlsoap.org/soap/envelope/"><e:Body>{}</e:Body></e:Envelope>'
HEADERS = {"Content-Type": "text/xml; charset=utf-8", "SOAPAction": '""', "Authorization": "Basic YWJjZDEyOkhlc2xv"}


def _simulated(scenario: Any = "auto", **options: Any) -> tuple[Any, Any, MockClock]:
    clock = MockClock(NOON)
    wire = simulated_wire("isds", scenario=scenario, clock=clock, **options)
    return transport_for_provider("isds", wire=wire), wire, clock


def _post(wire: Any, body: bytes, place: str, **headers: str) -> tuple[int, ET.Element | None]:
    """Una richiesta scritta a mano, e ciò che c'è nel corpo della risposta."""
    answer = wire.provider.handle(SimRequest.build("POST", f"{LIVE}{place}", {**HEADERS, **headers}, body))
    if b"Envelope" not in answer.body:
        return answer.status, None
    inside, = ET.fromstring(answer.body).find("{http://schemas.xmlsoap.org/soap/envelope/}Body")
    return answer.status, inside


def _asks(wire: Any, operation: str, inside: str, place: str) -> ET.Element:
    status, answer = _post(wire, SOAP.format(f'<{operation} xmlns="{NAMESPACE}">{inside}</{operation}>').encode(), place)
    assert status == 200 and answer is not None and answer.tag == f"{IS}{operation}Response"
    return answer


def _code(answer: ET.Element) -> str:
    return next(one.text or "" for one in answer.iter() if one.tag.endswith("StatusCode"))


@pytest.mark.parametrize("scenario, status, state, event, kinds", [
    ("auto", "delivered", "4", "EV5: ", ["delivery", "original"]),
    ("accepted", "delivered", "6", "EV12: ", ["delivery", "original"]),
    ("refused", "delivered", "6", "EV12: ", ["delivery", "original"]),
    ("paid", "delivered", "6", "EV12: ", ["delivery", "original"]),
    ("rejected", "not_delivered", "3", "EV8: ", ["receipt"]),
    ("not_delivered", "not_delivered", "8", "EV3: ", ["receipt", "original"]),
    ("stuck", "submitted", "2", "EV0: ", [])])
def test_every_end_of_a_message(scenario, status, state, event, kinds):
    transport, wire, _ = _simulated(scenario)
    sent = run(transport.transmit(*bill()))
    read = run(transport.fetch_status(sent.provider_id))
    assert (read.status, read.sdi_status, read.message[:len(event)]) == (status, state, event)
    assert [one.kind for one in run(transport.fetch_evidence(sent.provider_id))] == kinds
    moved = run(transport.fetch_statuses(since=NOON - timedelta(days=1)))
    assert [(one.provider_id, one.sdi_status) for one in moved] == ([(sent.provider_id, state)] if state in "468" else [])
    assert [one.operation for one in wire.log][:3] == ["recipient", "send", "status"] and wire.webhooks() == []


def test_the_signed_files_carry_what_was_sent():
    transport, *_ = _simulated("accepted")
    rendered, invoice = bill()
    sent = run(transport.transmit(rendered, invoice))
    receipt, original = run(transport.fetch_evidence(sent.provider_id))
    message = ET.fromstring(extract_p7m(original.content))
    assert message.tag == f"{{{SEALED}/SentMessage}}MessageDownloadResponse"
    content, = message.iter(f"{{{SEALED}/SentMessage}}dmEncodedContent")
    assert base64.b64decode(content.text) == rendered.content
    told = ET.fromstring(extract_p7m(receipt.content))
    assert told.tag == f"{{{SEALED}/delivery}}GetDeliveryInfoResponse"
    subject, = told.iter(f"{{{SEALED}/delivery}}dmAnnotation")
    assert subject.text == "Faktura 2026/0007" and not receipt.real and receipt.at == NOON


def test_a_message_moves_with_the_clock():
    """Fra un passo e l'altro dieci minuti. Un messaggio che non è ancora nella casella negli elenchi non c'è."""
    transport, _, clock = _simulated("accepted", step=600)
    sent = run(transport.transmit(*bill()))
    states = []
    for _ in range(4):
        listed = run(transport.recover(*bill())).state
        moved = [one.sdi_status for one in run(transport.fetch_statuses(since=NOON))]
        states.append((run(transport.fetch_status(sent.provider_id)).sdi_status, listed, moved))
        clock.advance(minutes=10)
    assert states == [("2", "unknown", []), ("4", "received", ["4"]), ("6", "received", ["6"]), ("6", "received", ["6"])]


def test_the_rule_that_stopped_an_invoice():
    """ISDS non guarda dentro un file. Le regole di Peppol non contano: il comune della prova non ha una partita IVA, e
    là sarebbe senza indirizzo."""
    transport, wire, _ = _simulated()
    sent = run(transport.transmit(*bill(payment_terms_note=None)))
    read = run(transport.fetch_status(sent.provider_id))
    assert (read.status, read.sdi_status) == ("not_delivered", "3") and "BR-CO-25" in read.message
    assert wire.documents[0].rejected and wire.provider.network.environment.enforce_rules


@pytest.mark.parametrize("renderer", ["cii", "facturx"])
def test_the_other_files_a_message_may_carry(renderer):
    transport, wire, _ = _simulated()
    rendered, invoice = bill(renderer, attachments=[Attachment("výkaz.pdf", b"%PDF-1.7", "application/pdf")])
    sent = run(transport.transmit(in_pdf(rendered) if renderer == "facturx" else rendered, invoice))
    assert run(transport.fetch_status(sent.provider_id)).status == "delivered"
    assert wire.documents[0].number_and_date() == ("2026/0007", "2026-12-26")


def test_a_box_that_does_not_exist():
    transport, wire, _ = _simulated("unknown_recipient")
    with pytest.raises(DocumentRejected, match="MOCK-BOX") as refused:
        run(transport.transmit(*bill()))
    assert refused.value.code == "MOCK-BOX"
    assert run(transport.recover(*bill())).state == "unknown", "un messaggio rifiutato non è in nessun elenco"
    assert run(transport.fetch_statuses(since=NOON)) == [] and wire.webhooks() == []


# ── una risposta persa ─────────────────────────────────────────────────────


@pytest.mark.parametrize("scenario", ["timeout_after", "gateway_timeout", "unreadable"])
def test_a_message_that_left_is_found_again(scenario):
    transport, wire, _ = _simulated(scenario)
    with pytest.raises(OutcomeUnknown) as unknown:
        run(transport.transmit(*bill()))
    recovery = run(transport.recover(*bill(), raw=unknown.value.raw))
    assert recovery.state == "received" and recovery.result.provider_id == wire.documents[0].key


def test_a_message_that_never_left_waits_ten_minutes():
    transport, wire, clock = _simulated("timeout_before")
    with pytest.raises(OutcomeUnknown) as unknown:
        run(transport.transmit(*bill()))
    raw = unknown.value.raw
    assert run(transport.recover(*bill(), raw=raw)).safe_to_resend is False and wire.documents == []
    clock.advance(minutes=10)
    assert run(transport.resend(*bill(), raw=raw)).provider_id == wire.documents[0].key


@pytest.mark.parametrize("scenario, why, code", [
    ("bad_credentials", "scaduta", None), ("forbidden", "Nemáte právo", "1004"),
    ("forbidden@recipient", "Nemáte právo", "1004"), ("forbidden@access", None, None)])
def test_who_may_not_do_it(scenario, why, code):
    transport, wire, _ = _simulated(scenario)
    if why is None:
        assert run(transport.transmit(*bill())).status == "submitted"
        with pytest.raises(CredentialsRejected, match="1004"):
            run(transport.check_access())
        return
    with pytest.raises(CredentialsRejected, match=why) as refused:
        run(transport.transmit(*bill()))
    assert refused.value.code == code and wire.documents == []


# ── la forma delle richieste ───────────────────────────────────────────────


def _message() -> bytes:
    """La richiesta dell'adattatore, da guastare a mano."""
    transport = boxes(TOWN, TAKEN)
    run(transport.transmit(*bill()))
    return seen(transport)[1].content


@pytest.mark.parametrize("old, new, code", [
    (b"", b"", "0000"), (b'<dmToHands xsi:nil="true"/>', b"", "MOCK-ENVELOPE"),
    (b'<dmToHands xsi:nil="true"/><dmAnnotation>', b"<dmAnnotation>", "MOCK-ENVELOPE"),
    (b"<dbIDRecipient>kv62bqf<", b"<dbIDRecipient>kv62bqg<", "MOCK-BOX-ID"),
    (b"<dbIDRecipient>kv62bqf<", b"<dbIDRecipient><", "MOCK-BOX-ID"),
    (b"<dmAnnotation>", b"<dmAnnotation>" + b"x" * 240, "MOCK-LENGTH"),
    (b"<dmSenderRefNumber>", b"<dmSenderRefNumber>" + b"x" * 42, "MOCK-LENGTH"),
    (b'"main"', b'"enclosure"', "MOCK-FILES"), (b"<dmFiles>", b"<dmFiles/><x>", "MOCK-FILES"),
    (b'"application/xml"', b'"application/pdf"', "1214"), (b'.xml"', b'.txt"', "1214"),
    (b"<dmEncodedContent>", b"<dmEncodedContent>%PDF", "1214")])
def test_what_isds_refuses_at_the_door(old, new, code):
    """§1.3.4, §2.1: un messaggio scritto male non è registrato da nessuna parte."""
    wire, body = _simulated()[1], _message()
    assert old in body
    if new.endswith(b"<x>"):
        body = body.replace(b"</dmFiles>", b"</x>")
    status, answer = _post(wire, body.replace(old, new, 1), "/DS/dz")
    assert (status, _code(answer)) == (200, code)
    assert len(wire.documents) == (code == "0000") and (answer.find(f"{IS}dmID") is not None) is (code == "0000")


def test_a_call_that_is_not_written_for_isds():
    wire, body = _simulated()[1], _message()
    for changed, headers in ((body.replace(b"/v20", b"/v30"), {}), (body, {"SOAPAction": "CreateMessage"}), (b"<a", {})):
        status, answer = _post(wire, changed, "/DS/dz", **headers)
        assert status == 500 and answer.tag.endswith("}Fault") and answer.findtext("faultcode").endswith("Client")
    assert _post(wire, body, "/DS/dx")[0] == 404, "ogni operazione ha il suo indirizzo"
    assert _post(wire, body, "/DS/dz", Authorization="Bearer x") == (401, None) and wire.documents == []


@pytest.mark.parametrize("asked, code, count", [
    ("<searchText>6947</searchText><searchType>ICO</searchType><searchScope/><page>0</page><pageSize>100</pageSize>",
     "0000", "1"),
    ("<searchText>6947</searchText><searchType>ICO</searchType><searchScope/><page>1</page><pageSize/>", "0000", "0"),
    ("<searchText>Praha</searchText><searchType>ADDRESS</searchType><searchScope/><page/><pageSize/>", "0000", "0"),
    ("<searchText> </searchText><searchType>ICO</searchType><searchScope/><page/><pageSize/>", "1152", None),
    ("<searchText>123456789</searchText><searchType>ICO</searchType><searchScope/><page/><pageSize/>", "1154", None),
    ("<searchText>1</searchText><searchType>ICO</searchType><searchScope/><page/><pageSize>101</pageSize>", "1156", None)])
def test_the_search_answers_as_its_manual(asked, code, count):
    """«Specifické chybové stavy» di ``ISDSSearch3``."""
    answer = _asks(_simulated()[1], "ISDSSearch3", asked, "/DS/df")
    assert (_code(answer), answer.findtext(f"{IS}totalCount")) == (code, count)


def test_every_subject_has_its_box():
    transport, *_ = _simulated()
    first, = run(transport.find_boxes("6947"))
    again, = run(_simulated()[0].find_boxes("00006947"))
    other, = run(transport.find_boxes("12345679"))
    assert first == again and first["dbID"] != other["dbID"] and first["dbSendOptions"] == "DZ"
    with pytest.raises(ValidationError):
        run(transport.transmit(*bill(buyer=Party(name="Jan Vzor", country_code="CZ"))))


def test_the_list_of_the_messages_sent():
    """§2.9.2: il filtro è una somma di stati (2 alla numero), le ore senza fuso sono di Praga, e i messaggi ancora in
    lavorazione non ci sono."""
    transport, wire, _ = _simulated(["delivered", "rejected", "stuck"])
    first, second, _third = [run(transport.transmit(*bill(number=f"2026/{one}"))).provider_id for one in range(3)]

    def listed(since: str = "2026-12-26T12:00:00", states: int = -1, offset: str = "1", limit: str = "") -> set[str]:
        answer = _asks(wire, "GetListOfSentMessages", (
            f"<dmFromTime>{since}</dmFromTime><dmToTime/><dmSenderOrgUnitNum/><dmStatusFilter>{states}</dmStatusFilter>"
            f"<dmOffset>{offset}</dmOffset><dmLimit>{limit}</dmLimit>"), "/DS/dx")
        return {one.text for one in answer.iter(f"{IS}dmID")}

    assert listed() == listed("2026-12-26T11:00:00Z") == {first, second} == listed(states=16 + 8)
    assert (listed(states=16), listed(states=8), listed(states=64)) == ({first}, {second}, set())
    assert listed("2026-12-26T12:00:01") == listed("2026-12-26T12:00:00Z") == set()
    assert listed(limit="1") | listed(offset="2") == {first, second} and len(listed(limit="1")) == 1


def test_a_message_of_somebody_else():
    answer = _asks(_simulated()[1], "GetDeliveryInfo", f"<dmID>{BOX}</dmID>", "/DS/dx")
    assert _code(answer) == "1219" and answer.find(f"{IS}dmDelivery") is None
    early = _simulated("stuck")
    sent = run(early[0].transmit(*bill()))
    assert _code(_asks(early[1], "SignedSentMessageDownload", f"<dmID>{sent.provider_id}</dmID>", "/DS/dz")) == "1229"
