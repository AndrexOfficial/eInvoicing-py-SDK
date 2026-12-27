"""SAP Business Network e Coupa dopo l'invio: gli stati del cliente, la coda, il simulatore.

Gli esempi, letti il 2026-12-26, vengono da https://xml.cxml.org/current/cXMLReferenceGuide.pdf (``StatusUpdateRequest``,
pagine 325 e 430) e da
https://help.sap.com/doc/225179e7ec894118bc1d97cc28b66d15/2608/en-US/cxmlSolutions.pdf («Get Pending/Data Download
Transaction», pagine 401-405).
"""
from __future__ import annotations

import re
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from xml.etree import ElementTree as ET

import httpx
import pytest
from test_adapter_cxml import (
    CUSTOMER,
    INSTANCE,
    SECRET,
    SERVICE,
    SUPPLIER,
    _file,
    _flat,
    _header,
    _root,
    cxml,
    run,
    sap,
    told,
)
from test_adapter_cxml_document import CREDIT, line

from einvoice import AllowanceCharge, Attachment, DocumentType, parse_invoice
from einvoice.enums import NotificationType
from einvoice.errors import (
    CredentialsRejected,
    DocumentRejected,
    OutcomeUnknown,
    ProviderError,
    WebhookRejected,
)
from einvoice.mock import MockClock
from einvoice.simulator import simulated_wire
from einvoice.simulator.model import SimRequest
from einvoice.transport import transport_for_provider
from wire_tools import ScriptedWire, lost

NOW = datetime(2026, 12, 26, 9, 0, tzinfo=UTC)
DOCTYPE = '<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE cXML SYSTEM "http://xml.cXML.org/schemas/cXML/1.2.014/cXML.dtd">\n'


def message(request: str, *, secret: str = "abracadabra", stamp: str = "2001-09-05T16:34:28-07:00") -> bytes:
    """Un messaggio che SAP manda al fornitore, con l'intestazione dell'esempio."""
    return f"""{DOCTYPE}<cXML timestamp="{stamp}" payloadID="999732868377--681956365911302107@10.11.128.161">
 <Header>
  <From><Credential domain="AribaNetworkUserId"><Identity>jill@buyerorg.com</Identity></Credential></From>
  <To><Credential domain="AribaNetworkUserId"><Identity>jack@supplierorg.com</Identity></Credential></To>
  <Sender><Credential domain="AribaNetworkUserId"><Identity>jill@buyerorg.com</Identity>
   <SharedSecret>{secret}</SharedSecret></Credential><UserAgent>Procurement Application V1.0</UserAgent></Sender>
 </Header>
 <Request>{request}</Request>
</cXML>""".encode()


PAID = message("""<StatusUpdateRequest>
 <DocumentReference payloadID="Inv123"></DocumentReference><Status code="200" text=""></Status>
 <InvoiceStatus type="paid"><PartialAmount><Money currency="USD">10.99</Money></PartialAmount>
  <Comments>This charge is paid, minus $2.00 due to missing items.
  </Comments></InvoiceStatus></StatusUpdateRequest>""")
RECONCILED = message("""<StatusUpdateRequest>
  <DocumentReference payloadID="1600179659990@xyz.com"/>
  <Status code="200" text="OK" xml:lang="en"/>
  <InvoiceStatus type="reconciled" paymentNetDueDate="2021-05-31T00:00:00-08:00">
    <InvoiceIDInfo invoiceDate="2021-05-01T00:00:00-08:00" invoiceID="1234"/>
  </InvoiceStatus>
</StatusUpdateRequest>""")
#: L'esempio della coda: riguarda un ordine, e di una fattura non dice niente.
ORDER_UPDATE = message("""<StatusUpdateRequest><DocumentReference payloadID="DO123@hydra.buyer.com"/>
 <Status code="200" message="OK"/></StatusUpdateRequest>""")


# ── gli stati del cliente ──────────────────────────────────────────────────


def test_the_published_states_are_read():
    transport = sap(ScriptedWire())
    paid = transport.parse_notification({"body": PAID, "content_type": "text/xml"})
    assert (paid.type, paid.positive, paid.provider_id) == (NotificationType.OUTCOME, True, "Inv123")
    assert paid.message == "This charge is paid, minus $2.00 due to missing items."
    assert paid.at == datetime(2001, 9, 5, 23, 34, 28, tzinfo=UTC)
    assert (paid.raw["status"], paid.raw["amount"], paid.raw["currency"]) == ("paid", "10.99", "USD")
    done = transport.parse_notification({"body": RECONCILED.decode()})
    assert (done.type, done.positive, done.provider_id) == (
        NotificationType.OUTCOME, True, "1600179659990@xyz.com")
    assert (done.raw["invoice_id"], done.raw["invoice_date"]) == ("1234", "2021-05-01T00:00:00-08:00")


@pytest.mark.parametrize("state, kind, positive", [
    ("processing", NotificationType.DELIVERED, True), ("reconciled", NotificationType.OUTCOME, True),
    ("paying", NotificationType.OUTCOME, True), ("paid", NotificationType.OUTCOME, True),
    ("rejected", NotificationType.OUTCOME, False), ("canceled", NotificationType.OUTCOME, False)])
def test_every_state_of_the_guide_has_a_meaning(state, kind, positive):
    """Senza ``DocumentReference`` la fattura è detta con numero e data."""
    body = message(f'<StatusUpdateRequest><Status code="200" text="OK"/><InvoiceStatus type="{state}">'
                   '<InvoiceIDInfo invoiceID="FT-1"/><Comments>Manca l\'ordine</Comments></InvoiceStatus>'
                   "</StatusUpdateRequest>")
    found = sap(ScriptedWire()).parse_notification({"body": body})
    assert (found.type, found.positive, found.provider_id) == (kind, positive, None)
    assert found.raw["invoice_id"] == "FT-1" and found.message == "Manca l'ordine"


@pytest.mark.parametrize("body", [
    ORDER_UPDATE, message("<ProfileRequest/>"), PAID.replace(b'type="paid"', b'type="archived"'), b"", b"{}",
    "non è un xml", PAID.replace(b"<!DOCTYPE cXML SYSTEM", b"<!DOCTYPE cXML [<!ENTITY a 'b'>] SYSTEM")])
def test_what_is_not_the_state_of_an_invoice_is_left_out(body):
    assert sap(ScriptedWire()).parse_notification({"body": body}) is None


def test_the_network_asks_where_to_write_and_gets_an_answer():
    """SAP chiede gli indirizzi col ``ProfileRequest``, e manda gli stati a quello che la risposta dice."""
    transport, url = sap(ScriptedWire(), api_key="abracadabra"), "https://erp.example/sap"
    profile = _parsed(transport.answer_to({"body": message("<ProfileRequest/>")}, url=url))
    stamp = profile.get("timestamp")
    assert _flat(profile[0]) == [
        ("Response", {}, ""), ("Status", {"code": "200", "text": "OK"}, ""),
        ("ProfileResponse", {"effectiveDate": stamp}, ""),
        ("Transaction", {"requestName": "StatusUpdateRequest"}, ""), ("URL", {}, url)]
    received = _parsed(transport.answer_to({"body": PAID.decode()}, url=url))
    assert _flat(received[0]) == [("Response", {}, ""), ("Status", {"code": "200", "text": "OK"}, "")]


@pytest.mark.parametrize("body", [message("<ProfileRequest/>", secret="altro"), message("<ProfileRequest/>", secret=""),
                                  b"", b"<html/>", PAID.replace(b"<SharedSecret>abracadabra</SharedSecret>", b"")])
def test_a_message_without_the_secret_is_not_answered(body):
    transport = sap(ScriptedWire(), api_key="abracadabra")
    with pytest.raises(WebhookRejected) as error:
        transport.answer_to({"body": body}, url="https://erp.example/sap")
    assert "abracadabra" not in str(error.value) and "altro" not in str(error.value)


def test_the_states_come_only_to_an_encrypted_address():
    with pytest.raises(ValueError, match="https"):
        sap(ScriptedWire()).answer_to({"body": PAID}, url="http://erp.example/sap")


def _parsed(content: bytes) -> ET.Element:
    return ET.fromstring(re.sub(rb"<!DOCTYPE[^>]*>;?", b"", content))


# ── la coda di SAP ─────────────────────────────────────────────────────────

DATA = "https://download.ariba.com/service/transaction/data.asp"
PLACES = cxml(f"""<Status code="200" text="OK"/><ProfileResponse effectiveDate="2005-01-12T16:00:18-08:00">
 <Transaction requestName="GetPendingRequest"><URL>{SERVICE}</URL></Transaction>
 <Transaction requestName="DataRequest"><URL>{DATA}</URL></Transaction></ProfileResponse>""")
#: L'esempio della guida, con la parentesi angolare che lì manca a ``cXML``.
WAITING = httpx.Response(200, headers={"Content-Type": "text/xml; charset=UTF-8"}, content=f"""{DOCTYPE}
<cXML timestamp="2005-01-12T16:00:18-08:00" payloadID="1105574420906--451266344000288275@10.10.13.125">
 <Response><Status code="200" text="OK"/><GetPendingResponse>
  <cXML timestamp="2005-01-12T16:00:18-08:00" payloadID="1105574420141-977399960268715709@10.10.13.125">
   <Header><From><Credential domain="NetworkID"><Identity>AN01000000001</Identity></Credential></From>
    <To><Credential domain="NetworkID"><Identity>AN13000000259</Identity></Credential></To>
    <Sender><Credential domain="NetworkID"><Identity>AN01000000001</Identity></Credential>
     <UserAgent>ANCXMLDispatcher</UserAgent></Sender></Header>
   <Message><DataAvailableMessage><InternalID domain="PendingMessages">3738</InternalID></DataAvailableMessage>
   </Message></cXML></GetPendingResponse></Response></cXML>""".strip().encode())
EMPTY = told(200, "OK")


def _envelope(*documents: bytes) -> httpx.Response:
    """La risposta a più parti dell'esempio: prima ``DataResponse``, poi un documento per parte."""
    boundary = "----=_Part_0_10550230.1105574425445"
    first = (f'{DOCTYPE}<cXML timestamp="2005-01-12T16:00:25-08:00" payloadID="1105574425428@10.10.13.103"><Response>'
             '<Status code="200" text="OK"/><DataResponse><Attachment><URL>cid:1105574422695.1816707419@cetus.ariba.com'
             "</URL></Attachment></DataResponse></Response></cXML>").encode()
    parts = [f"--{boundary}\r\nContent-Type: text/xml; charset=UTF-8\r\nContent-ID: <{place}@cetus.ariba.com>\r\n\r\n"
             .encode() + piece + b"\r\n" for place, piece in enumerate((first, *documents))]
    return httpx.Response(200, content=b"".join(parts) + f"--{boundary}--\r\n".encode(),
                          headers={"Content-Type": f'multipart/mixed; boundary="{boundary}"'})


def test_the_queue_is_read_as_in_the_guide():
    wire = ScriptedWire(PLACES, WAITING, _envelope(ORDER_UPDATE, PAID), EMPTY)
    transport = sap(wire, extra={"customer_id": ""})
    found = run(transport.pending_updates(after="2005-01-12T00:00:25+00:00"))
    assert [str(request.url) for request in wire.seen] == [SERVICE, SERVICE, DATA]
    for request in wire.seen:
        assert request.content.count(b"/cXML.dtd") == 1
        assert _flat(_root(request)[0]) == _header("NetworkID", SUPPLIER, ("NetworkID", "AN01000000001"))
    assert _flat(_root(wire.seen[1])[1][0]) == [
        ("GetPendingRequest", {"lastReceivedTimestamp": "2005-01-12T00:00:25+00:00", "maxMessages": "20"}, ""),
        ("MessageType", {}, "StatusUpdateRequest")]
    assert _flat(_root(wire.seen[2])[1][0]) == [
        ("DataRequest", {}, ""), ("InternalID", {"domain": "PendingMessages"}, "3738")]
    assert [payload["body"] for payload in found.payloads] == [ORDER_UPDATE, PAID]
    assert [getattr(transport.parse_notification(payload), "provider_id", None)
            for payload in found.payloads] == [None, "Inv123"]
    assert found.mark == "2005-01-12T16:00:18-08:00", "l'istante della risposta che li annuncia"
    # Vuota: il segno resta quello di prima, e gli indirizzi sono già noti.
    last = run(transport.pending_updates(after=found.mark, limit=100))
    assert (last.payloads, last.mark, len(wire.seen)) == ((), found.mark, 4)
    assert _root(wire.seen[3])[1][0].attrib == {"maxMessages": "100", "lastReceivedTimestamp": found.mark}


def test_the_first_reading_deletes_nothing():
    wire = ScriptedWire(PLACES, EMPTY)
    assert run(sap(wire).pending_updates()).mark == ""
    assert _root(wire.seen[1])[1][0].attrib == {"maxMessages": "20"}


@pytest.mark.parametrize("replies", [(lost(),), (PLACES, lost()), (PLACES, WAITING, lost()),
                                     (PLACES, WAITING, told(500, "No"))])
def test_a_reading_that_fails_can_be_done_again(replies):
    """Senza ``mark`` SAP non cancella niente: i messaggi si riscaricano."""
    wire = ScriptedWire(*replies)
    with pytest.raises(ProviderError) as error:
        run(sap(wire).pending_updates(after="2005-01-12T00:00:25+00:00"))
    assert not isinstance(error.value, OutcomeUnknown)


@pytest.mark.parametrize("limit", [0, 101])
def test_the_queue_has_its_limits(limit):
    wire = ScriptedWire()
    with pytest.raises(ValueError, match="100"):
        run(sap(wire).pending_updates(limit=limit))
    assert wire.seen == []


# ── dall'inizio alla fine, nel simulatore ──────────────────────────────────

BASES = {"sap_business_network": {}, "coupa": {"base_url": INSTANCE}}


def _trial(name: str, scenario: Any = "auto", **config: Any) -> tuple[Any, Any, MockClock]:
    clock = MockClock(NOW)
    wire = simulated_wire(name, scenario=scenario, clock=clock,
                          credentials={"api_key": SECRET, "company_id": SUPPLIER})
    extra = {"customer_id": CUSTOMER, **config.pop("extra", {})}
    return transport_for_provider(name, environment="simulator", wire=wire, extra=extra, **{
        "api_key": SECRET, "company_id": SUPPLIER, **BASES[name], **config}), wire, clock


@pytest.mark.parametrize("name, changed", [
    *((name, changed) for name in sorted(BASES) for changed in (
        {}, CREDIT, {"lines": [line(quantity=2, rate=10), line("Olio", 5, "8.10", 22, row=20)]},
        {"attachments": [Attachment("foglio ore.pdf", b"%PDF-1.7", "application/pdf", "Ore")]})),
    ("sap_business_network", {"allowances_charges": [
        AllowanceCharge(Decimal("5.00"), vat_rate=Decimal("22"), reason="Sconto")]})])
def test_what_arrives_is_the_invoice_that_left(name, changed):
    transport, wire, _clock = _trial(name)
    _rendered, invoice = document = _file(**changed)
    run(transport.transmit(*document))
    kept, = wire.documents
    read = parse_invoice(kept.content)
    assert (read.number, read.date, read.document_type) == (invoice.number, invoice.date, invoice.document_type)
    assert (read.taxable_total(), read.tax_total(), read.total_document()) == (
        invoice.taxable_total(), invoice.tax_total(), invoice.total_document())
    assert len(kept.notes["files"]) == len(invoice.attachments)


@pytest.mark.parametrize("scenario, words, positive", [
    ("accepted", ["processing", "reconciled"], True), ("paid", ["processing", "reconciled", "paid"], True),
    ("refused", ["processing", "rejected"], False), ("rejected", ["rejected"], False)])
def test_the_states_come_to_the_address_and_to_the_queue(scenario, words, positive):
    transport, wire, clock = _trial("sap_business_network", scenario)
    key = run(transport.transmit(*_file())).provider_id
    clock.advance(days=20)
    hooks = [hook.payload for hook in wire.webhooks()]
    for payload in hooks:
        assert b'code="200"' in transport.answer_to(payload, url="https://erp.example/sap")
    waiting = run(transport.pending_updates())
    for payloads in (hooks, waiting.payloads):
        told_ = [transport.parse_notification(payload) for payload in payloads]
        assert {one.provider_id for one in told_} == {key}
        assert [word for place, word in enumerate(one.raw["status"] for one in told_)
                if not place or told_[place - 1].raw["status"] != word] == words
        assert told_[-1].positive is positive
    assert len(run(transport.pending_updates()).payloads) == len(hooks), "finché non si passa il segno restano"
    clock.advance(minutes=1)
    assert run(transport.pending_updates(after=waiting.mark)).payloads == ()


def test_the_state_of_a_sent_invoice_is_not_asked():
    for name in BASES:
        transport, wire, _clock = _trial(name)
        key = run(transport.transmit(*_file())).provider_id
        calls = len(wire.log.exchanges)
        found = run(transport.fetch_status(key))
        assert found.status == "unknown" and found.message and len(wire.log.exchanges) == calls


def test_coupa_says_no_in_the_answer():
    transport, wire, _clock = _trial("coupa", "rejected")
    with pytest.raises(DocumentRejected, match="Invalid attributes in document"):
        run(transport.transmit(*_file()))
    assert [document.rejected for document in wire.documents] == [True]


def test_a_number_is_used_once_with_coupa():
    transport, wire, _clock = _trial("coupa")
    first = run(transport.transmit(*_file()))
    assert run(transport.transmit(*_file())).provider_id == first.provider_id and len(wire.documents) == 1
    with pytest.raises(DocumentRejected, match="already been used"):
        run(transport.transmit(*_file(causale="Corretta")))


@pytest.mark.parametrize("fault", ["timeout_after", "gateway_timeout", "unreadable"])
def test_a_lost_answer_does_not_make_a_second_invoice(fault):
    transport, wire, _clock = _trial("sap_business_network", f"accepted+{fault}@send")
    with pytest.raises(OutcomeUnknown) as error:
        run(transport.transmit(*_file()))
    again = run(transport.resend(*_file(), raw=error.value.raw))
    assert again.status == "submitted" and [document.key for document in wire.documents] == [again.provider_id]


@pytest.mark.parametrize("name", sorted(BASES))
def test_wrong_credentials_are_refused(name):
    transport, wire, _clock = _trial(name, "bad_credentials")
    with pytest.raises(CredentialsRejected):
        run(transport.transmit(*_file()))
    assert wire.documents == []


def _answered(wire: Any, path: str, body: bytes) -> tuple[int, str]:
    got = wire.provider.handle(SimRequest.build(
        "POST", f"https://rete.example{path}", {"Content-Type": "text/xml; charset=UTF-8"}, body))
    status = _parsed(got.body).find("Response/Status")
    return got.status, f"{status.get('code')} {status.get('text')}"


@pytest.mark.parametrize("name, path, expected", [
    ("sap_business_network", "/service/transaction/cxml.asp", [
        (200, "201 Accepted"), (200, "401 Unauthorized"), (200, "406 Not Acceptable"), (200, "406 Not Acceptable"),
        (200, "400 Bad Request"), (200, "400 Bad Request")]),
    ("coupa", "/cxml/invoices", [
        (200, "200 OK"), (401, "401 Invalid credentials"), (406, "406 Could not parse cXML document"),
        (406, "406 Could not parse cXML document"), (417, "417 Invalid order/document reference"),
        (406, "406 Request did not validate successfully with DTD")])])
def test_the_simulator_reads_the_message_by_itself(name, path, expected):
    """Ciò che la rete non prenderebbe è respinto, con le frasi pubblicate da Coupa e i codici della guida di cXML."""
    transport, wire, _clock = _trial(name)
    whole = transport._sealed(*_file())[0]
    other = whole.replace(b'payloadID="', b'payloadID="x', 1).replace(b"FT-1", b"FT-2")
    assert [_answered(wire, path, body) for body in (
        whole, whole.replace(b"abra&amp;cadabra", b"altro"), whole.partition(b"<cXML ")[2], b"{}",
        other.replace(b"4500000123", b""), other.replace(b"/InvoiceDetail.dtd", b"/Fulfill.dtd"))] == expected
    assert len(wire.documents) == 1


def test_the_log_does_not_show_the_secret():
    for name in BASES:
        transport, wire, _clock = _trial(name)
        run(transport.transmit(*_file()))
        assert wire.log.exchanges and b"cadabra" not in b"".join(
            one.request_body + one.response_body for one in wire.log.exchanges)


def test_a_debit_note_reaches_sap():
    transport, wire, _clock = _trial("sap_business_network")
    run(transport.transmit(*_file(**{**CREDIT, "document_type": DocumentType.DEBIT_NOTE, "causale": "Aumento"})))
    assert parse_invoice(wire.documents[0].content).document_type is DocumentType.DEBIT_NOTE


def test_the_contract_of_the_trial_is_said():
    """Nel simulatore una fattura senza ordine cita un contratto di comodo, e il risultato lo dice."""
    transport, _wire, _clock = _trial("coupa")
    assert "di comodo" not in run(transport.transmit(*_file())).message
    lone = _file(number="FT-2", references=[], lines=[line(row=None)])
    assert "Il contratto è di comodo" in run(transport.transmit(*lone)).message
