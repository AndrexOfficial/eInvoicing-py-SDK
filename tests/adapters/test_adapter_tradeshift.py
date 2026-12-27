"""Tradeshift: il profilo del documento, lo stato, le fatture ricevute, la risposta.

Gli esempi sono quelli di https://developers.tradeshift.com/rest/docs/api, letta il 2026-12-26.
"""
from __future__ import annotations

import asyncio
import re
from dataclasses import replace
from datetime import UTC, date, datetime
from typing import Any
from xml.etree import ElementTree as ET

import httpx
import pytest

from einvoice import DocumentType, Payment, get_renderer
from einvoice.errors import (
    CredentialsRejected,
    DocumentRejected,
    NotSupported,
    OutcomeUnknown,
    ProviderError,
    ProviderUnreachable,
)
from einvoice.mock import MockClock
from einvoice.simulator import simulated_wire
from einvoice.transport import transport_for_provider
from einvoice.transport.adapters.tradeshift import TradeshiftTransport
from einvoice.transport.base import TransportConfig
from einvoice.transport.registry import get_transport
from wire_tools import ScriptedWire, lost, ok, sale

API = "https://api.tradeshift.com/tradeshift/rest/external"
SANDBOX = "https://api-sandbox.tradeshift.com/tradeshift/rest/external"
PROFILES = {"invoice": "ubl.invoice.2.1.de", "credit_note": "ubl.creditnote.2.1.de"}
DOCUMENT, OURS, THEIRS = ("7f8959f0-3372-4a5e-b764-7fb42f1ff494", "58a5b768-08be-48ec-a06d-6874fde8cf46",
                          "a74cd946-6a08-11eb-9439-0242ac130002")
NOW = datetime(2026, 12, 26, 9, 0, tzinfo=UTC)
UUID = r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}"
_CAC, _CBC = (f"{{urn:oasis:names:specification:ubl:schema:xsd:Common{name}Components-2}}"
              for name in ("Aggregate", "Basic"))

SENT = b"""<DocumentDispatchResponse xmlns="http://tradeshift.com/api/public/1.0">
    <DocumentId>e4f2e813-dfff-4609-8317-912da569238e</DocumentId>
    <DispatchId>52109541-64b9-4dce-980b-46d972cc8bfd</DispatchId>
</DocumentDispatchResponse>"""
METADATA = """<DocumentMetadata xmlns="http://tradeshift.com/api/public/1.0">
    <DocumentId>1592a9a0-02b9-11e7-93ae-92361f002671</DocumentId>
    <DocumentType mimeType="text/xml" documentProfileId="tradeshift.invoice.ubl.1.0" type="invoice"/>
    <State>DRAFT</State>
    <Created>2017-03-06T23:08:12.535+01:00</Created>
    <Tags/>
    <DispatchState>FAILED</DispatchState>
    <Received>false</Received>
    <ProcessState>PENDING</ProcessState>
    <DeliveryState>FAILED</DeliveryState>
    <UnifiedState>FAILED_DELIVERY</UnifiedState>
    <OwnerCompanyAccountId>70dcbb97-c3bf-41cb-a5df-1fc542cb8989</OwnerCompanyAccountId>
</DocumentMetadata>"""
DISPATCH = {"DispatchId": "2ecdb6ac-b133-4c7c-80aa-650391af98f6", "ObjectId": "383eb7da-31dd-5c4e-878c-026443e46067",
            "Created": "2016-09-02T01:07:21.461Z", "SenderUserId": "63ef84c2-83c0-473b-a634-3a57d8109b39",
            "DispatchState": "COMPLETED", "LastStateChange": "2016-09-02T01:07:21.461Z",
            "ReceiverConnectionId": "44dc8810-e582-5252-963b-20fd0754765f", "DispatchChannel": "EMAIL"}
LISTED = {
    "itemsPerPage": 25, "itemCount": 14, "indexing": False, "numPages": 1, "pageId": 0, "Document": [{
        "DocumentId": DOCUMENT, "ID": "5",
        "DocumentType": {"mimeType": "text/xml", "documentProfileId": "nes.p5.invoice.ubl.2.1.dk", "type": "invoice"},
        "State": "LOCKED", "LastEdit": "2017-03-01T15:07:14.421+01:00", "Tags": {"Tag": []},
        "ItemInfos": [{"type": "document.total", "value": "1.25"}, {"type": "document.currency", "value": "DKK"},
                      {"type": "document.issuedate", "value": "2017-03-01"}],
        "SentReceivedTimestamp": "2017-03-01T15:15:40.478+01:00", "ProcessState": "PENDING",
        "UnifiedState": "DELIVERED", "Deleted": False}]}
ERROR = b"""<ResponseError xmlns="http://tradeshift.com/api/1.0">
    <ErrorCode>BadRequest</ErrorCode>
    <Message>Could not resolve type nonExistentType</Message>
    <ErrorDetail><Key>message</Key><Value>Could not resolve type nonExistentType</Value></ErrorDetail>
    <ErrorDetail><Key>stacktrace</Key><Value>com.tradeshift.commons.exception.BadRequestException</Value></ErrorDetail>
</ResponseError>"""


def run(work: Any) -> Any:
    return asyncio.run(work)


def hub(wire: Any, **config: Any) -> TradeshiftTransport:
    found = transport_for_provider("tradeshift", wire=wire, **{
        "environment": "production", "api_key": "gettone", "extra": {"document_types": PROFILES}, **config})
    assert isinstance(found, TradeshiftTransport)
    return found


def xml(content: bytes | str, status: int = 200) -> httpx.Response:
    body = content.encode() if isinstance(content, str) else content
    return httpx.Response(status, content=body, headers={"Content-Type": "text/xml"})


def _asked(wire: ScriptedWire, index: int = -1) -> tuple[str, str]:
    return wire.seen[index].method, str(wire.seen[index].url)


async def _all(received: Any) -> list[Any]:
    return [document async for document in received]


# ── un invio ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("environment, base", [("production", API), ("sandbox", SANDBOX)])
@pytest.mark.parametrize("kind, profile", [
    (DocumentType.INVOICE, "ubl.invoice.2.1.de"), (DocumentType.CREDIT_NOTE, "ubl.creditnote.2.1.de")])
def test_a_document_leaves_with_its_identifier_and_its_profile(environment, base, kind, profile):
    document, wire = sale(renderer="ubl", kind=kind), ScriptedWire(xml(SENT, 201))
    result = run(hub(wire, environment=environment).transmit(*document))
    request = wire.seen[0]
    assert re.fullmatch(rf"{re.escape(base)}/documents/dispatcher\?documentId={UUID}"
                        rf"&documentProfileId={re.escape(profile)}", str(request.url))
    assert (request.method, request.content) == ("POST", document[0].content)
    assert [request.headers[name] for name in ("authorization", "content-type", "accept")] == [
        "Bearer gettone", "text/xml", "text/xml"]
    assert (result.status, result.provider_id) == ("submitted", "e4f2e813-dfff-4609-8317-912da569238e")


@pytest.mark.parametrize("extra", [{}, {"document_types": {"credit_note": "ubl.creditnote.2.1.de"}}])
def test_without_a_profile_nothing_leaves(extra):
    wire = ScriptedWire()
    transport = hub(wire, extra=extra)
    with pytest.raises(ProviderError, match="documentProfileId"):
        run(transport.transmit(*sale(renderer="ubl")))
    assert wire.seen == []
    # Chi riceve soltanto non ne ha bisogno.
    wire.replies = [ok(LISTED)]
    assert len(run(transport.list_received()).documents) == 1


def test_a_refusal_says_the_message_and_not_the_trace_of_the_program():
    with pytest.raises(DocumentRejected, match="Could not resolve type") as refused:
        run(hub(ScriptedWire(xml(ERROR, 400))).transmit(*sale(renderer="ubl")))
    assert "BadRequestException" not in str(refused.value)


def test_a_refusal_in_json_with_its_validation_errors():
    """La forma di ``TradeshiftException``, e quella di ``ValidationError`` nella stessa pagina."""
    told = {"ErrorCode": "ValidationFailed", "Message": "Document validation has failed", "ErrorDetail": [],
            "ValidationError": [{"ErrorCode": "E1", "SubErrorCode": "S1", "Index": 0, "Message": "Buyer is missing"}],
            "RequestId": "2c941598-489c-4fac-8543-03cb921feaf7"}
    with pytest.raises(DocumentRejected, match="Document validation has failed; Buyer is missing"):
        run(hub(ScriptedWire(ok(told, 400))).transmit(*sale(renderer="ubl")))


@pytest.mark.parametrize("reply", [lost(), xml(b"<html><body>Manutenzione</body></html>"), xml(b"", 502)])
def test_an_answer_that_does_not_come_leaves_the_outcome_unknown(reply):
    with pytest.raises(OutcomeUnknown):
        run(hub(ScriptedWire(reply)).transmit(*sale(renderer="ubl")))


def test_a_lost_document_is_found_with_the_identifier_it_left_with():
    document, wire = sale(renderer="ubl"), ScriptedWire(lost(), xml(sale(renderer="ubl")[0].content), xml(METADATA))
    transport = hub(wire)
    with pytest.raises(OutcomeUnknown):
        run(transport.transmit(*document))
    found = run(transport.recover(*document))
    left = wire.seen[0].url.params["documentId"]
    assert _asked(wire, 1) == ("GET", f"{API}/documents/{left}")
    assert _asked(wire, 2) == ("GET", f"{API}/documents/{left}/metadata")
    assert (found.state, found.result.provider_id) == ("received", "1592a9a0-02b9-11e7-93ae-92361f002671")


def test_a_document_that_did_not_arrive_can_leave_again():
    """«Document with the specified id was not found or it is deleted»."""
    wire = ScriptedWire(xml(ERROR, 404))
    assert run(hub(wire).recover(*sale(renderer="ubl"))).state == "not_received"


@pytest.mark.parametrize("instead", [b"<html><body>Manutenzione</body></html>", b"", b"{}"], ids=["page", "none", "json"])
def test_what_comes_in_place_of_the_document_does_not_say_it_arrived(instead):
    """Un servizio fermo risponde 200 a tutto: una fattura mai arrivata sembrerebbe al sicuro."""
    document = sale(renderer="ubl")
    for replies in ([xml(instead)] * 2, [xml(document[0].content), xml(instead)]):
        with pytest.raises(ProviderError, match="non porta i dati del documento"):
            run(hub(ScriptedWire(*replies)).recover(*document))


@pytest.mark.parametrize("reply, error", [
    (xml(ERROR, 401), CredentialsRejected), (xml(b"", 500), ProviderError)])
def test_a_search_without_an_answer_says_nothing_about_the_document(reply, error):
    with pytest.raises(error):
        run(hub(ScriptedWire(reply)).recover(*sale(renderer="ubl")))


# ── il controllo prima dell'invio ──────────────────────────────────────────


@pytest.mark.parametrize("options, query", [
    ({}, "documentProfileId=ubl.invoice.2.1.de"),
    ({"receiver": THEIRS}, f"documentProfileId=ubl.invoice.2.1.de&receiverCompanyId={THEIRS}")])
def test_a_document_can_be_checked_without_sending_it(options, query):
    document, wire = sale(renderer="ubl"), ScriptedWire(httpx.Response(204))
    assert run(hub(wire).validate_document(*document, **options)) == []
    assert _asked(wire) == ("POST", f"{API}/documents/validate?{query}")
    request = wire.seen[0]
    assert (request.headers["accept"], request.headers["content-type"]) == ("text/plain", "text/xml")
    assert request.content == document[0].content


@pytest.mark.parametrize("reply, said", [
    (xml(ERROR, 400), ["Could not resolve type nonExistentType"]),
    (httpx.Response(400, content=b"Not a UBL document"), ["Not a UBL document"])])
def test_the_errors_of_a_check_are_listed(reply, said):
    assert run(hub(ScriptedWire(reply)).validate_document(*sale(renderer="ubl"))) == said


@pytest.mark.parametrize("reply, error", [
    (httpx.Response(412), ProviderError), (lost(), ProviderUnreachable),
    (httpx.Response(200, content=b"<html></html>"), ProviderError)])
def test_a_check_that_was_not_done_is_not_a_valid_document(reply, error):
    with pytest.raises(error) as refused:
        run(hub(ScriptedWire(reply)).validate_document(*sale(renderer="ubl")))
    assert not isinstance(refused.value, OutcomeUnknown | DocumentRejected)


# ── a che punto è ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("word, status", [
    ("IN_TRANSIT", "pending"), ("PENDING_NOT_A_CONTACT", "pending"), ("SENT", "submitted"),
    ("DELIVERED", "delivered"), ("OVERDUE", "delivered"), ("DISPUTED_BY_RECEIVER", "delivered"),
    ("ACCEPTED", "accepted"), ("PAID_UNCONFIRMED", "accepted"), ("PAID_CONFIRMED", "accepted"),
    ("REJECTED_BY_RECEIVER", "rejected"), ("UNDETERMINED", "unknown"), ("CANCELED", "unknown"),
    ("REPLACED", "unknown"), ("REJECTED_BY_SENDER", "unknown")])
def test_the_state_of_a_document(word, status):
    wire = ScriptedWire(xml(METADATA.replace("FAILED_DELIVERY", word)))
    found = run(hub(wire).fetch_status(DOCUMENT))
    assert _asked(wire) == ("GET", f"{API}/documents/{DOCUMENT}/metadata")
    assert (found.status, found.sdi_status, len(wire.seen)) == (status, word, 1)


@pytest.mark.parametrize("told", [
    {**DISPATCH, "DispatchState": "FAILED", "Reason": "Recipient not found"},
    [{**DISPATCH, "DispatchState": "FAILED", "Error": {"Message": "Recipient not found"}}]])
def test_a_failed_delivery_has_its_reason(told):
    """«technical information containing the reason why a dispatch failed»: il campo non ha un nome nella pagina."""
    wire = ScriptedWire(xml(METADATA), ok(told))
    found = run(hub(wire).fetch_status(DOCUMENT))
    assert _asked(wire) == ("GET", f"{API}/documents/dispatches?documentId={DOCUMENT}")
    assert wire.seen[1].headers["accept"] == "application/json"
    assert (found.status, found.message) == ("not_delivered", "Recipient not found")


@pytest.mark.parametrize("reply", [
    ok([]), ok(DISPATCH), xml(b"", 404), xml(ERROR), httpx.Response(200, content=b"<html>Errore</html>")])
def test_the_state_is_said_even_when_the_reason_is_missing(reply):
    found = run(hub(ScriptedWire(xml(METADATA), reply)).fetch_status(DOCUMENT))
    assert (found.status, found.message) == ("not_delivered", None)


def test_the_proof_of_a_delivery_is_the_dispatch_when_it_is_completed():
    def written(state: str) -> httpx.Response:
        fields = {**DISPATCH, "DispatchState": state}
        return xml("<Dispatch xmlns='http://tradeshift.com/api/public/1.0'>"
                   + "".join(f"<{name}>{value}</{name}>" for name, value in fields.items()) + "</Dispatch>")

    wire = ScriptedWire(written("COMPLETED"), written("PROCESSING"), written("FAILED"), xml(b"", 404))
    transport = hub(wire)
    proof, = run(transport.fetch_evidence(DOCUMENT))
    assert _asked(wire) == ("GET", f"{API}/documents/{DOCUMENT}/dispatches/latest")
    assert wire.seen[0].headers["accept"] == "text/xml"
    assert (proof.kind, proof.at, proof.raw["DispatchChannel"]) == (
        "delivery", datetime(2016, 9, 2, 1, 7, 21, 461000, tzinfo=UTC), "EMAIL")
    assert b"COMPLETED" in proof.content and proof.filename.endswith(".xml")
    assert [run(transport.fetch_evidence(DOCUMENT)) for _again in range(3)] == [[], [], []]


# ── ciò che arriva ─────────────────────────────────────────────────────────


def test_the_invoices_still_to_be_taken():
    wire = ScriptedWire(ok(LISTED))
    page = run(hub(wire).list_received(since=date(2026, 12, 1)))
    assert _asked(wire) == ("GET", (
        f"{API}/documents?stag=inbox&type=invoice&type=creditnote&withouttag=einvoice"
        "&createdAfter=2026-11-30T22%3A00%3A00Z&ascending=true&populatePersonInfo=false&page=0&limit=100"))
    assert wire.seen[0].headers["accept"] == "application/json"
    found, = page.documents
    assert (found.provider_id, found.number, found.issued_on) == (DOCUMENT, "5", date(2017, 3, 1))
    assert found.received_at == datetime(2017, 3, 1, 14, 15, 40, 478000, tzinfo=UTC) and page.next is None


def test_a_full_page_has_another_one_after():
    item = LISTED["Document"][0]
    wire = ScriptedWire(ok({"Document": [item, item]}), ok({"Document": [item]}))
    transport = hub(wire)
    first = run(transport.list_received(limit=2))
    second = run(transport.list_received(after=first.next, limit=2))
    assert "createdAfter" not in wire.seen[0].url.params
    assert [request.url.params["page"] for request in wire.seen] == ["0", "1"] and second.next is None


@pytest.mark.parametrize("infos", [None, [], "x", [{"type": "document.issuedate"}], [5], {"type": "document.total"}])
def test_a_document_without_its_date_is_listed_all_the_same(infos):
    item = {**LISTED["Document"][0], "ItemInfos": infos}
    found, = run(hub(ScriptedWire(ok({"Document": [item]}))).list_received()).documents
    assert found.issued_on is None


def test_an_answer_without_the_list_is_not_an_empty_inbox():
    with pytest.raises(ProviderError, match="elenco"):
        run(hub(ScriptedWire(xml(ERROR))).list_received())


def test_a_received_invoice_is_opened_and_then_tagged():
    """«To avoid pulling the same document again and again, you can tag the invoice, and then poll for only
    documents without this tag»."""
    document, wire = sale(renderer="ubl")[0], ScriptedWire(xml(sale(renderer="ubl")[0].content), httpx.Response(201))
    transport = hub(wire)
    found = run(transport.fetch_received(DOCUMENT))
    assert _asked(wire) == ("GET", f"{API}/documents/{DOCUMENT}") and wire.seen[0].headers["accept"] == "text/xml"
    assert (found.content, found.filename) == (document.content, f"{DOCUMENT}.xml")
    run(transport.confirm_received(DOCUMENT))
    assert _asked(wire) == ("PUT", f"{API}/documents/{DOCUMENT}/tags/einvoice") and wire.seen[1].content == b""


# ── la risposta ────────────────────────────────────────────────────────────


def _answering(**changed: Any) -> dict[str, Any]:
    return {f"GET /documents/{DOCUMENT}": xml(sale(renderer="ubl")[0].content),
            "GET /account/info": ok({"CompanyName": "Beta", "CompanyAccountId": OURS}),
            "GET /sendercompany": httpx.Response(200, content=THEIRS.encode()),
            "PUT /statechange": httpx.Response(204), **changed}


def test_an_invoice_is_accepted_with_an_application_response():
    """L'esempio di ``ApplicationResponse`` della pagina."""
    wire = ScriptedWire(routes=_answering())
    run(hub(wire).send_response(DOCUMENT, "accepted", reason="REF", note="Va bene"))
    assert [_asked(wire, index) for index in range(4)] == [
        ("GET", f"{API}/documents/{DOCUMENT}"), ("GET", f"{API}/account/info"),
        ("GET", f"{API}/documents/{DOCUMENT}/sendercompany"), ("PUT", f"{API}/documents/{DOCUMENT}/statechange")]
    assert [request.headers["accept"] for request in wire.seen[1:3]] == ["application/json", "text/plain"]
    assert wire.seen[3].headers["content-type"] == "text/xml"
    root = ET.fromstring(wire.seen[3].content)
    assert root.tag == "{urn:oasis:names:specification:ubl:schema:xsd:ApplicationResponse-2}ApplicationResponse"
    told = [(element.tag.rpartition("}")[2], (element.text or "").strip(), dict(element.attrib))
            for element in root.iter() if (element.text or "").strip()]
    assert re.fullmatch(UUID, told[3][1]) and re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d",
                                                           f"{told[4][1]} {told[5][1]}")
    assert told[:3] + told[6:] == [
        ("UBLVersionID", "2.0", {}),
        ("CustomizationID", "urn:tradeshift.com:ubl-2.0-customizations:2010-06", {}),
        ("ProfileID", "urn:www.cenbii.eu:profile:bii04:ver1.0", {
            "schemeID": "CWA 16073:2010", "schemeAgencyID": "CEN/ISSS WS/BII", "schemeVersionID": "1"}),
        ("ID", OURS, {"schemeID": "TS:ID"}), ("Name", "ACME Srl", {}),
        ("ID", THEIRS, {"schemeID": "TS:ID"}), ("Name", "Trattoria da Mario", {}),
        ("ReferenceID", "1", {}),
        ("ResponseCode", "BusinessAccept", {"listID": "urn:tradeshift.com:api:1.0:responsecode"}),
        ("Description", "REF; Va bene", {}),
        ("ID", "2026/0007", {}), ("IssueDate", "2026-12-26", {}),
        ("DocumentTypeCode", "Invoice", {"listID": "urn:tradeshift.com:api:1.0:documenttypecode"})]
    assert [child.tag.rpartition("}")[2] for child in root] == [
        "UBLVersionID", "CustomizationID", "ProfileID", "ID", "IssueDate", "IssueTime", "SenderParty",
        "ReceiverParty", "DocumentResponse"]
    assert root.find(f"{_CAC}DocumentResponse/{_CAC}Response/{_CBC}ResponseCode") is not None


def test_a_page_is_not_an_answer_that_left():
    """«204: The state change was applied successfully»: una pagina di manutenzione risponde 200."""
    page = httpx.Response(200, content=b"<!doctype html><html><body>Maintenance</body></html>")
    with pytest.raises(ProviderError, match="una pagina web"):
        run(hub(ScriptedWire(routes=_answering(**{"PUT /statechange": page}))).send_response(DOCUMENT, "accepted"))


@pytest.mark.parametrize("response, error", [
    ("refused", NotSupported), ("paid", NotSupported), ("disputed", NotSupported), ("forse", ValueError)])
def test_the_answers_without_a_published_code_stop_before_calling(response, error):
    wire = ScriptedWire()
    with pytest.raises(error):
        run(hub(wire).send_response(DOCUMENT, response, reason="REF"))
    assert wire.seen == []


def test_a_credit_note_is_not_answered_with_the_code_of_an_invoice():
    note = sale(renderer="ubl", kind=DocumentType.CREDIT_NOTE)[0]
    wire = ScriptedWire(routes=_answering(**{f"GET /documents/{DOCUMENT}": xml(note.content)}))
    with pytest.raises(NotSupported, match="nota di credito"):
        run(hub(wire).send_response(DOCUMENT, "accepted"))
    assert [request.method for request in wire.seen] == ["GET"]


@pytest.mark.parametrize("changed", [
    {"GET /sendercompany": httpx.Response(204)}, {"GET /account/info": ok({"CompanyName": "Beta"})}])
def test_an_answer_that_cannot_name_the_two_companies_does_not_leave(changed):
    """204: «property "senderCompanyId" was not found and no value is returned»."""
    wire = ScriptedWire(routes=_answering(**changed))
    with pytest.raises(ProviderError, match="Non è partita"):
        run(hub(wire).send_response(DOCUMENT, "accepted"))
    assert all(request.method == "GET" for request in wire.seen)


# ── dall'inizio alla fine, nel simulatore ──────────────────────────────────


def _sale(**options: Any) -> Any:
    invoice = replace(sale(renderer="ubl", **options)[1], payments=[Payment(due_date=date(2027, 1, 31))])
    return get_renderer("ubl").render(invoice), invoice


def _trial(scenario: str = "auto", **config: Any) -> tuple[TradeshiftTransport, Any, MockClock]:
    clock = MockClock(NOW)
    wire = simulated_wire("tradeshift", scenario=scenario, clock=clock)
    return hub(wire, environment="simulator", **config), wire, clock


@pytest.mark.parametrize("scenario, status, word", [
    ("accepted", "accepted", "ACCEPTED"), ("paid", "accepted", "PAID_CONFIRMED"),
    ("refused", "rejected", "REJECTED_BY_RECEIVER"), ("delivered", "delivered", "DELIVERED"),
    ("not_delivered", "not_delivered", "FAILED_DELIVERY"), ("stuck", "pending", "IN_TRANSIT")])
def test_a_sent_invoice_from_start_to_end(scenario, status, word):
    transport, _wire, clock = _trial(scenario)
    key = run(transport.transmit(*_sale())).provider_id
    clock.advance(days=20)
    found = run(transport.fetch_status(key))
    assert (found.status, found.sdi_status) == (status, word)
    assert bool(found.message) == (status == "not_delivered")
    assert bool(run(transport.fetch_evidence(key))) == (status in ("accepted", "rejected", "delivered"))


@pytest.mark.parametrize("profile", ["ubl.creditnote.2.1.de", "nonExistentType"])
def test_the_simulator_refuses_a_profile_of_another_document(profile):
    transport, _wire, _clock = _trial(extra={"document_types": {"invoice": profile}})
    said, = run(transport.validate_document(*_sale()))
    assert "documentProfileId" in said
    with pytest.raises(DocumentRejected, match="documentProfileId"):
        run(transport.transmit(*_sale()))


def test_the_simulator_checks_a_document_without_keeping_it():
    transport, wire, _clock = _trial()
    assert run(transport.validate_document(*_sale(), receiver=THEIRS)) == [] and not wire.documents
    with pytest.raises(ProviderError, match="connessione"):
        run(transport.validate_document(*_sale(), receiver="ACME"))


def test_the_received_ones_are_taken_once_and_accepted():
    transport, wire, _clock = _trial()
    documents = run(_all(transport.received(confirm=True)))
    assert documents and all(document.content and document.issued_on for document in documents)
    assert run(transport.list_received()).documents == []
    run(transport.send_response(documents[0].provider_id, "accepted"))
    arrival = next(one for one in wire.arrivals if one.key == documents[0].provider_id)
    assert arrival.responses == [{"word": "BusinessAccept", "note": "Invoice accepted"}]


@pytest.mark.parametrize("fault", ["timeout_after", "gateway_timeout", "timeout_before"])
def test_an_answer_lost_while_sending_is_found_again(fault):
    transport, wire, _clock = _trial(f"delivered+{fault}@send")
    document = _sale()
    with pytest.raises(OutcomeUnknown):
        run(transport.transmit(*document))
    found = run(transport.recover(*document))
    assert found.state == ("not_received" if fault == "timeout_before" else "received")
    if found.result is not None:
        assert found.result.provider_id == next(iter(wire.documents)).key


def test_an_expired_token_is_said():
    transport, _wire, _clock = _trial("accepted+expired_token@status")
    key = run(transport.transmit(*_sale())).provider_id
    with pytest.raises(CredentialsRejected):
        run(transport.fetch_status(key))


def test_the_form_of_0_12_uses_the_same_adapter():
    wire = ScriptedWire(xml(SENT, 201))
    transport = get_transport("hub", TransportConfig(
        name="tradeshift", api_key="gettone", sandbox=True, wire=wire, extra={"document_types": PROFILES}))
    assert isinstance(transport, TradeshiftTransport)
    assert run(transport.transmit(*sale(renderer="ubl"))).provider_id == "e4f2e813-dfff-4609-8317-912da569238e"
    assert str(wire.seen[0].url).startswith(f"{SANDBOX}/documents/dispatcher?")
