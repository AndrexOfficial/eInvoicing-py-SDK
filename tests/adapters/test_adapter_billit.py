"""Billit: la coda di Peppol, il file, la conferma, il rifiuto, le risposte dei destinatari.

Le pagine, lette il 2026-12-26: https://docs.billit.be/docs/get-the-inbox,
https://docs.billit.be/docs/get-supplier-invoices-and-responses-from-sales-invoices,
https://docs.billit.be/docs/get-files-peppol-inbox, https://docs.billit.be/docs/imr,
https://docs.billit.be/docs/mark-inbox-as-readconfirmed-copy,
https://docs.billit.be/reference/v1peppolinboxinboxitemidrefuse. Gli esempi sono i loro. La richiesta
di un invio si prova in ``test_presets_networks.py``.
"""
from __future__ import annotations

import asyncio
import base64
from dataclasses import replace
from datetime import UTC, date, datetime
from typing import Any

import httpx
import pytest

from einvoice import Payment, get_renderer
from einvoice.errors import CredentialsRejected, NotSupported, OutcomeUnknown, ProviderError, RateLimited
from einvoice.mock import MockClock
from einvoice.simulator import simulated_wire
from einvoice.transport import transport_for_provider
from einvoice.transport.adapters._answers import NetworkAnswer, answer_read
from einvoice.transport.adapters.billit import BillitTransport
from einvoice.transport.base import TransportConfig
from einvoice.transport.generic_hub import GenericHubTransport
from einvoice.transport.registry import get_transport
from wire_tools import ScriptedWire, ok, sale

BASE = "https://api.sandbox.billit.be/v1"
UBL = "urn:oasis:names:specification:ubl:schema:xsd:"
RULES = "##urn:cen.eu:en16931:2017#compliant#urn:fdc:peppol.eu:2017:poacc:billing:3.0::2.1"


def _item(key: int, kind: str, file_id: str, at: str) -> dict[str, Any]:
    return {"InboxItemID": key, "SenderPeppolID": "0208:0759529202", "PeppolDocumentType": kind,
            "ReceiverPeppolID": "9925:BE0437295999", "ReceiverCompanyID": "BE0437295999", "CreationDate": at,
            "PeppolFileID": file_id}


#: L'esempio di «Inbox Result Sample».
INBOX = {"InboxItems": [
    _item(69791, f"{UBL}Invoice-2::Invoice{RULES}", "b155ec2e-a74c-4972-928b-f87d6056f999",
          "2025-04-07T13:30:32.1327398"),
    _item(69848, f"{UBL}CreditNote-2::CreditNote{RULES}", "b67e0285-39d9-4420-b99b-e2170b9dc999",
          "2025-04-08T22:30:39.1691603"),
    _item(69854, "IMR", "8758f630-1fbe-478c-b872-77f5652e2999", "2025-04-08T22:31:39.544541")]}
#: L'esempio di «IMR File Content».
IMR = b"""<?xml version="1.0"?>
<ApplicationResponse xmlns:cac="urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2"
    xmlns:cbc="urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2"
    xmlns="urn:oasis:names:specification:ubl:schema:xsd:ApplicationResponse-2">
  <cbc:CustomizationID>urn:fdc:peppol.eu:poacc:trns:invoice_response:3</cbc:CustomizationID>
  <cbc:ProfileID>urn:fdc:peppol.eu:poacc:bis:invoice_response:3</cbc:ProfileID>
  <cbc:ID>660921ad-6579-4c45-90e9-92bbfe6b336d</cbc:ID>
  <cbc:IssueDate>2025-07-25</cbc:IssueDate>
  <cac:SenderParty><cbc:EndpointID schemeID="0208">0446725999</cbc:EndpointID></cac:SenderParty>
  <cac:ReceiverParty><cbc:EndpointID schemeID="0208">0454298999</cbc:EndpointID></cac:ReceiverParty>
  <cac:DocumentResponse>
    <cac:Response>
      <cbc:ResponseCode>AB</cbc:ResponseCode>
      <cac:Status>
        <cbc:StatusReasonCode listID="OPStatusReason">NON</cbc:StatusReasonCode>
        <cbc:StatusReason>The document has been successfully received.</cbc:StatusReason>
      </cac:Status>
    </cac:Response>
    <cac:DocumentReference>
      <cbc:ID>QS-29569874</cbc:ID>
      <cbc:DocumentTypeCode>380</cbc:DocumentTypeCode>
    </cac:DocumentReference>
  </cac:DocumentResponse>
</ApplicationResponse>"""


def run(work: Any) -> Any:
    return asyncio.run(work)


def hub(wire: Any, **config: Any) -> BillitTransport:
    found = transport_for_provider("billit", wire=wire, **{
        "environment": "sandbox", "api_key": "chiave", "company_id": "1005721", **config})
    assert isinstance(found, BillitTransport)
    return found


def _file(content: bytes, name: str = "152905.xml") -> httpx.Response:
    return ok({"FileID": "8758f630-1fbe-478c-b872-77f5652e2999", "FileName": name, "MimeType": "text/xml",
               "FileContent": base64.b64encode(content).decode()})


# ── l'invio ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("answer", [{"InboxItemID": 69791}, 69791, "69791"])
def test_the_number_of_a_sending_is_read_alone_or_in_an_object(answer):
    """«When Status Code is 200, the InboxItemID is returned», e la pagina non mostra la risposta:
    https://docs.billit.be/docs/send-ubl-to-peppol-1."""
    result = run(hub(ScriptedWire(ok(answer))).transmit(*sale(renderer="ubl")))
    assert (result.status, result.provider_id) == ("submitted", "69791")


@pytest.mark.parametrize("answer", ["OK", {"InboxItemID": None}])
def test_without_that_number_the_invoice_may_have_left(answer):
    with pytest.raises(OutcomeUnknown, match="recover"):
        run(hub(ScriptedWire(ok(answer))).transmit(*sale(renderer="ubl")))


# ── la coda ────────────────────────────────────────────────────────────────


def test_the_queue_gives_the_invoices_and_says_what_else_is_in_it():
    wire = ScriptedWire(ok(INBOX))
    page = run(hub(wire).list_received())
    request = wire.seen[0]
    assert str(request.url) == f"{BASE}/peppol/inbox"
    assert (request.headers["ApiKey"], request.headers["PartyID"]) == ("chiave", "1005721")
    invoice, credit_note = page.documents
    assert invoice.provider_id == "69791/b155ec2e-a74c-4972-928b-f87d6056f999"
    assert invoice.received_at == datetime(2025, 4, 7, 13, 30, 32, 132739, tzinfo=UTC)
    assert invoice.sender == "0208:0759529202" and credit_note.provider_id.startswith("69848/")
    assert page.next is None and "(IMR, MLR): 1." in page.message


def test_a_full_queue_says_that_more_can_be_behind():
    """«max. 10 documents, consists of the oldest documents»."""
    answers = [_item(number, "IMR", f"file-{number}", "2025-04-09T09:02:10.0168981") for number in range(10)]
    page = run(hub(ScriptedWire(ok({"InboxItems": answers}))).list_received())
    assert page.documents == [] and "(IMR, MLR): 10." in page.message and "le 10 voci più vecchie" in page.message
    assert run(hub(ScriptedWire(ok({"InboxItems": []}))).list_received()).message == ""


def test_an_invoice_older_than_the_day_asked_is_not_hidden_in_silence():
    page = run(hub(ScriptedWire(ok(INBOX))).list_received(since=date(2025, 4, 8)))
    assert [one.provider_id.partition("/")[0] for one in page.documents] == ["69848"]
    assert "ancora da confermare: 1." in page.message


def test_a_kind_of_document_never_seen_is_shown():
    """Una parola nuova al posto di «IMR» non deve far sparire una fattura."""
    listed = {"InboxItems": [_item(1, "Invoice", "f", "2025-04-08T22:31:39.544541")]}
    assert len(run(hub(ScriptedWire(ok(listed))).list_received()).documents) == 1


def test_the_file_and_the_confirmation_have_their_own_identifiers():
    content = sale(renderer="ubl")[0].content
    wire = ScriptedWire(_file(content), ok(1))
    transport = hub(wire)
    key = "69791/b155ec2e-a74c-4972-928b-f87d6056f999"
    document = run(transport.fetch_received(key))
    assert (document.provider_id, document.filename, document.content) == (key, "152905.xml", content)
    run(transport.confirm_received(key))
    assert wire.calls == ["GET /v1/files/b155ec2e-a74c-4972-928b-f87d6056f999",
                          "POST /v1/peppol/inbox/69791/confirm"]
    assert wire.seen[1].content == b""


def test_an_entry_without_its_file_is_said_and_does_not_stop_the_others():
    entry = _item(69791, f"{UBL}Invoice-2::Invoice{RULES}", "", "2025-04-07T13:30:32.1327398")
    transport = hub(ScriptedWire(ok({"InboxItems": [entry]})))

    async def all_of_them() -> list[Any]:
        return [document async for document in transport.received()]

    document, = run(all_of_them())
    assert document.provider_id == "69791" and "senza il file" in document.problem


# ── le risposte ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("reason, body", [("PRI", {"RefusalReason": "PRI"}), ("", {"RefusalReason": "OTH"})])
def test_an_invoice_is_refused(reason, body):
    wire = ScriptedWire(ok({}))
    run(hub(wire).send_response("69791/b155ec2e", "refused", reason=reason))
    assert wire.calls == ["POST /v1/peppol/inbox/69791/refuse"] and wire.body() == body


def test_only_a_refusal_is_published():
    wire = ScriptedWire()
    with pytest.raises(NotSupported, match="Approvata"):
        run(hub(wire).send_response("69791/b155ec2e", "accepted"))
    with pytest.raises(ValueError, match="sconosciuta"):
        run(hub(wire).send_response("69791/b155ec2e", "boh"))
    assert wire.seen == []


def test_the_answers_of_the_customers_are_read_and_removed():
    wire = ScriptedWire(ok(INBOX), _file(IMR), ok(1))
    transport = hub(wire)
    answer, = run(transport.list_answers())
    assert (answer.provider_id, answer.number, answer.code, answer.response, answer.status) == (
        "69854/8758f630-1fbe-478c-b872-77f5652e2999", "QS-29569874", "AB", "acknowledged", "delivered")
    assert answer.message == "The document has been successfully received." and answer.content == IMR
    assert answer.at == datetime(2025, 4, 8, 22, 31, 39, 544541, tzinfo=UTC)
    run(transport.confirm_received(answer.provider_id))
    assert wire.calls[1:] == ["GET /v1/files/8758f630-1fbe-478c-b872-77f5652e2999",
                              "POST /v1/peppol/inbox/69854/confirm"]


def test_an_answer_that_cannot_be_read_does_not_hide_the_others():
    listed = {"InboxItems": [_item(1, "IMR", "a", ""), _item(2, "MLR", "b", ""), _item(3, "IMR", "c", "")]}
    found = run(hub(ScriptedWire(ok(listed), ok({"error": "x"}, 404), _file(b"<Altro/>"), _file(IMR))).list_answers())
    assert [bool(one.problem) for one in found] == [True, True, False]
    for refused, kind in ((ok({}, 401), CredentialsRejected), (ok({}, 429, Retry_After="60"), RateLimited)):
        with pytest.raises(kind):
            run(hub(ScriptedWire(ok(listed), refused)).list_answers())


@pytest.mark.parametrize("code, response, status", [
    ("AP", "accepted", "accepted"), ("RE", "refused", "rejected"), ("PD", "paid", "accepted"),
    ("UQ", "under_query", "delivered"), ("CA", "partly_accepted", "accepted"), ("ZZ", "", "unknown")])
def test_what_a_buyer_says(code, response, status):
    found = answer_read(NetworkAnswer("1"), IMR.replace(b">AB<", f">{code}<".encode()))
    assert (found.response, found.status) == (response, status)


def test_a_message_level_response_does_not_approve_an_invoice():
    """«AP» di un access point dice che il file ha passato i controlli, e cita la busta."""
    message = IMR.replace(b"trns:invoice_response:3", b"trns:mlr:3").replace(b">AB<", b">AP<")
    found = answer_read(NetworkAnswer("1"), message)
    assert (found.response, found.status, found.number, found.envelope_id) == (
        "acknowledged", "delivered", "", "QS-29569874")


@pytest.mark.parametrize("content", [b"non xml", b"<Invoice/>", b"<!DOCTYPE a [<!ENTITY b 'c'>]><a>&b;</a>"])
def test_what_is_not_an_answer_has_a_problem(content):
    assert answer_read(NetworkAnswer("1"), content).problem


# ── chi scrive come prima, e le credenziali ────────────────────────────────


def test_the_form_of_0_12_has_the_queue_too():
    wire = ScriptedWire(ok({"InboxItemID": 69791}), ok(INBOX))
    transport = get_transport("hub", TransportConfig(name="billit", sandbox=True, api_key="chiave",
                                                     company_id="1005721", wire=wire))
    assert run(transport.transmit(*sale(renderer="ubl"))).provider_id == "69791"
    assert len(run(transport.list_received()).documents) == 2
    assert wire.calls == ["POST /v1/peppol/sendxml", "GET /v1/peppol/inbox"]


def test_who_writes_the_path_keeps_the_configurable_hub():
    found = transport_for_provider("billit", environment="sandbox", api_key="k", company_id="1", wire=ScriptedWire(),
                                   extra={"upload_path": "/mio"})
    assert type(found) is GenericHubTransport


def test_the_credentials_are_tried_with_a_read():
    """https://docs.billit.be/reference/account_getaccountinformation-1"""
    wire = ScriptedWire(ok({"Fullname": "x"}), ok({}, 401))
    assert run(hub(wire).check_access()) is True and wire.calls == ["GET /v1/account/accountInformation"]
    with pytest.raises(CredentialsRejected):
        run(hub(wire).check_access())


# ── col simulatore ─────────────────────────────────────────────────────────


def _simulated(scenario: str = "delivered") -> tuple[BillitTransport, Any]:
    wire = simulated_wire("billit", scenario=scenario, clock=MockClock(datetime(2026, 12, 26, 9, 30, tzinfo=UTC)))
    return hub(wire, environment="simulator"), wire


def _sent(transport: BillitTransport, number: str) -> Any:
    _, invoice = sale(number, renderer="ubl")
    invoice = replace(invoice, payments=[Payment(due_date=date(2027, 1, 31))])
    return run(transport.transmit(get_renderer("ubl").render(invoice), invoice))


def test_the_answers_come_back_in_the_queue_of_the_simulator():
    transport, _wire = _simulated("refused")
    _sent(transport, "2026/0101")
    answers = run(transport.list_answers())
    assert [(one.number, one.code, one.status) for one in answers] == [
        ("2026/0101", "AB", "delivered"), ("2026/0101", "RE", "rejected")]
    for answer in answers:
        run(transport.confirm_received(answer.provider_id))
    assert run(transport.list_answers()) == []


def test_the_answers_hide_the_invoices_until_someone_removes_them():
    transport, wire = _simulated("paid")
    for number in range(4):  # tre risposte ognuna
        _sent(transport, f"2026/020{number}")
    arrival = wire.arrive(sale("F-1", renderer="ubl")[0].content, at=datetime(2026, 12, 26, 9, 31, tzinfo=UTC))
    page = run(transport.list_received())
    assert arrival.key not in {one.provider_id for one in page.documents} and "le 10 voci" in page.message
    while answers := run(transport.list_answers()):
        for answer in answers:
            run(transport.confirm_received(answer.provider_id))
    assert arrival.key in {one.provider_id for one in run(transport.list_received()).documents}


def test_every_invoice_of_a_long_queue_is_taken_with_the_simulator():
    transport, wire = _simulated()
    for number in range(23):
        wire.arrive(sale(f"F-{number}", renderer="ubl")[0].content)

    async def taken() -> list[str]:
        return [document.invoices()[0].number async for document in transport.received(confirm=True)]

    numbers = run(taken())
    assert {f"F-{number}" for number in range(23)} <= set(numbers) and len(numbers) == len(set(numbers))
    assert run(transport.list_received()).documents == []


def test_a_refused_invoice_with_the_simulator():
    transport, wire = _simulated()
    arrival = wire.arrive(sale("F-9", renderer="ubl")[0].content)
    run(transport.send_response(arrival.key, "refused", reason="PRI"))
    assert arrival.responses == [{"word": "refuse", "reason": "PRI"}]
    with pytest.raises(ProviderError):
        run(transport.send_response(arrival.key, "refused", reason="PREZZO"))
