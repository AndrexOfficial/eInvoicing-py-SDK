"""Saphety: lo stato fino all'archivio, i documenti ricevuti, le risposte, i file conservati.

Le pagine, lette il 2026-12-26, sotto
https://dcn-solution.saphety.com/Dcn.Sandbox.Client/assets/api-docs/notebooks/: get-document,
get-document-status-transitions, get-document-formats, search-inbound-electronic-invoices,
receive-electronic-invoices, set-inbound-document-status. L'invio, l'accesso e le parole della
richiesta sono in ``tests/test_presets_platforms.py``.
"""
from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta, timezone
from typing import Any

import httpx
import pytest

from einvoice import DocumentReference, DocumentType, Payment, get_renderer
from einvoice.errors import (
    CredentialsRejected,
    NotSupported,
    OutcomeUnknown,
    ProviderError,
    ProviderUnreachable,
)
from einvoice.simulator import simulated_wire, simulator_of
from einvoice.transport import TransportConfig, get_transport, transport_for_provider
from einvoice.transport.adapters.saphety import SaphetyTransport
from wire_tools import ScriptedWire, lost, ok, sale

HOST = "https://dcn-solution.saphety.com"
LIVE, TEST = f"{HOST}/Dcn.Business.WebApi", f"{HOST}/Dcn.Sandbox.WebApi"
#: «Receiving document testing»: un ambiente a parte.
QUALITY = "https://dcn-solution-qa.saphety.com/Dcn.Business.WebApi"
REQUEST, ARCHIVED = "c5a88c1a-219b-4218-a157-edd5c5e62b06", "c720b060-6849-40ee-a2cd-143c3e32486e"
RECEIVED = "b50d6a51-26c4-4060-b45b-ed4b1f104cc7"
UBL = sale(renderer="ubl")[0].content
LINK = "https://invoicenetwork.saphety.com/Dcn.Sandbox.WebApi/api/Content/stream?token=%2BdA%2FJ17"


def _said(data: Any, *errors: Any, status: int = 200) -> httpx.Response:
    """La busta di ogni risposta."""
    return ok({"CorrelationId": "f6ef8ee6-9e28-4612-bec4-7502e05415a0", "IsValid": not errors,
               "Errors": list(errors), "Data": data}, status)


TOKEN = _said("gettone")


def _saphety(*replies: Any, environment: str = "production", **given: Any) -> tuple[Any, ScriptedWire]:
    wire = ScriptedWire(TOKEN, *replies)
    config = {"company_id": "PT510000000", "username": "utente", "password": "parola", **given}
    return transport_for_provider("saphety", environment=environment, wire=wire, **config), wire


def _asked(word: str = "Finished", archived: str | None = ARCHIVED, errors: tuple[str, ...] = ()) -> httpx.Response:
    return _said({"AsyncStatus": word, "ErrorList": list(errors), "OutboundFinancialDocumentId": archived})


def _document(integration: str = "Received", notification: str = "Delivered") -> httpx.Response:
    """L'esempio di «Get the invoice integration status»."""
    return _said({
        "Id": ARCHIVED, "VirtualOperatorCode": None, "CompanyIntlVatCode": "PT507641230", "DocumentType": "INVOICE",
        "DocumentDate": "2020-12-31 00:00:00", "DocumentNumber": "FTSCN 2020/00000346",
        "ReceiverIntlVatCode": "PT507957547", "DocumentStatus": "Final", "DocumentSource": "Integration",
        "DocumentLink": "", "DocumentTotal": 11.07, "CurrencyCode": "EUR", "NotificationStatus": notification,
        "IntegrationStatus": integration, "IntegrationDate": "2021-01-03 00:00:00", "Errors": None})


def _moved(to: str, day: str, *reasons: dict[str, Any]) -> dict[str, Any]:
    """Una voce di «status transitions»."""
    return {"Id": "a6a82dfc-652b-4ac7-aaeb-0cb21058f0b9", "OutboundFinancialDocumentId": ARCHIVED,
            "IntegrationStatus": to, "PreviousStatus": "Sending", "StatusDate": f"2021-11-04 {day}",
            "Reason": list(reasons) or None}


def _why(code: str, *values: str) -> dict[str, Any]:
    return {"Code": code, "Field": None, "Values": list(values)}


def _entry(key: str = RECEIVED, state: str = "Not_Sent") -> dict[str, Any]:
    """L'esempio di «Search for electronic invoices»."""
    return {"Id": key, "VirtualOperatorCode": "Saphety", "CompanyIntlVatCode": "PT510000000",
            "DocumentType": "Invoice", "DocumentDate": "2024-09-20 00:00:00", "DocumentNumber": "FT SN2402/1002",
            "SenderIntlVatCode": "PT510000000", "SenderName": "Teste AP Buyer", "DocumentStatus": "Final",
            "DocumentSource": "Integration", "DocumentLink": LINK, "DocumentTotal": 167.21, "CurrencyCode": "EUR",
            "IntegrationStatus": state, "IntegrationDate": "2024-12-20 12:38:58", "Errors": None,
            "CreationDate": "2024-12-20 12:36:13", "IsDocumentBlocked": False}


def run(work: Any) -> Any:
    return asyncio.run(work)


async def _all(documents: Any) -> list[Any]:
    return [document async for document in documents]


# ── lo stato ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize(("environment", "base"), [("production", LIVE), ("sandbox", TEST)])
def test_the_status_goes_on_to_the_archive(environment, base):
    """«With “OutboundFinancialDocumentId” you can query the system for invoice notification status»."""
    transport, wire = _saphety(_asked(), _document("Sent"), environment=environment)
    status = run(transport.fetch_status(REQUEST))
    assert [str(request.url) for request in wire.seen[1:]] == [
        f"{base}/api/CountryFormatAsyncRequest/{REQUEST}", f"{base}/api/OutboundFinancialDocument/{ARCHIVED}"]
    assert {request.headers["authorization"] for request in wire.seen[1:]} == {"Bearer gettone"}
    assert (status.provider_id, status.status, status.sdi_status) == (REQUEST, "submitted", "Sent")
    assert status.raw["Data"]["OutboundFinancialDocumentId"] == ARCHIVED
    assert status.raw["OutboundFinancialDocument"]["DocumentNumber"] == "FTSCN 2020/00000346"


@pytest.mark.parametrize(("word", "status"), [
    ("Not_Sent", "pending"), ("Sent", "submitted"), ("Paid", "accepted"), ("Received", "delivered"),
    ("Rejected", "rejected"), ("Error", "rejected"), ("Returned", "unknown")])
def test_every_state_of_the_archive(word, status):
    """La pagina elenca sette stati; «Returned» è solo nella cronologia, senza dire che cosa vuol dire."""
    transport, _wire = _saphety(_asked(), _document(word), _said([_moved(word, "11:54:51")]))
    told = run(transport.fetch_status(REQUEST))
    assert (told.status, told.sdi_status) == (status, word)


@pytest.mark.parametrize("reply", [_asked("Queued", None), _asked("Running", None),
                                   _asked("Error", None, ("CIUS-PT: NIF",))])
def test_an_invoice_that_is_not_in_the_archive_yet_is_not_looked_for_there(reply):
    transport, wire = _saphety(reply)
    told = run(transport.fetch_status(REQUEST))
    assert len(wire.seen) == 2 and told.status in ("pending", "rejected")
    assert told.message == ("CIUS-PT: NIF" if told.status == "rejected" else None)


@pytest.mark.parametrize(("email", "status", "said"), [
    ("NoEmails", "not_delivered", "BT-49"), ("Error", "not_delivered", "e-mail"), ("Sent", "submitted", None),
    ("Delivered", "delivered", None), ("Read", "delivered", None)])
def test_a_buyer_outside_the_network_is_reached_by_email(email, status, said):
    """«the integration status will always be “NotIntegrated” … may have also a notification status»."""
    transport, _wire = _saphety(_asked(), _document("NotIntegrated", email))
    told = run(transport.fetch_status(REQUEST))
    assert told.status == status and (said is None if told.message is None else said in told.message)


def test_a_reception_with_its_reason_is_an_approval():
    """«an exemple of a document that was accepted»: Received, col motivo ACCEPTED."""
    steps = [_moved("Received", "03:34:11"), _moved("Sending", "03:15:39"),
             _moved("Received", "11:35:41", _why("ACCEPTED")), _moved("Received", "11:35:41")]
    transport, wire = _saphety(_asked(), _document("Received"), _said(steps))
    assert run(transport.fetch_status(REQUEST)).status == "accepted"
    assert str(wire.seen[3].url) == f"{LIVE}/api/OutboundFinancialDocument/statusTransitions/{ARCHIVED}"


def test_a_refusal_says_why():
    """«is also advisable to look at Status Transition Reason»."""
    steps = [_moved("Rejected", "11:55:24", _why("REJECT", "Encomenda não encontrada")),
             _moved("Rejected", "10:00:00", _why("REJECT", "vecchio"))]
    transport, _wire = _saphety(_asked(), _document("Rejected"), _said(steps))
    told = run(transport.fetch_status(REQUEST))
    assert (told.status, told.message) == ("rejected", "Encomenda não encontrada")


@pytest.mark.parametrize("reply", [ok({}, 403), _said(None, "no"), _said(None), _said([])])
def test_a_history_that_cannot_be_read_does_not_hide_the_state(reply):
    transport, _wire = _saphety(_asked(), _document("Rejected"), reply)
    told = run(transport.fetch_status(REQUEST))
    assert (told.status, told.message) == ("rejected", None)


def test_an_archive_that_says_no_is_not_a_state():
    transport, _wire = _saphety(_asked(), _said(None, {"Code": "NOT_FOUND", "Field": "Id", "Values": []}))
    with pytest.raises(ProviderError, match="NOT_FOUND"):
        run(transport.fetch_status(REQUEST))


# ── chi entra, e che cosa manda ────────────────────────────────────────────


def test_a_wrong_password_can_come_with_a_200():
    """«"IsValid": true, /* false in case of erros */», anche per il token."""
    document, invoice = sale(renderer="ubl")
    for work in ("check_access", "transmit"):
        wire = ScriptedWire(_said(None, "Invalid credentials"))
        transport = transport_for_provider("saphety", environment="production", company_id="PT510000000",
                                           username="utente", password="parola", wire=wire)
        with pytest.raises(CredentialsRejected, match="Invalid credentials"):
            run(transport.check_access() if work == "check_access" else transport.transmit(document, invoice))
        assert wire.calls == ["POST /Dcn.Business.WebApi/api/Account/getToken"]
    good, _wire = _saphety()
    assert run(good.check_access()) is True


@pytest.mark.parametrize(("kind", "word"), [
    (DocumentType.INVOICE, "INVOICE"), (DocumentType.CREDIT_NOTE, "CREDIT_NOTE"),
    (DocumentType.DEBIT_NOTE, "DEBIT_NOTE"), (DocumentType.SIMPLIFIED_INVOICE, "SIMPLIFIED_INVOICE"),
    (DocumentType.SIMPLIFIED_CREDIT_NOTE, "CREDIT_NOTE")])
def test_the_address_names_the_kind_of_document(kind, word):
    """«Allowed values: INVOICE, CREDIT_NOTE, DEBIT_NOTE, INVOICE_RECEIPT, SIMPLIFIED_INVOICE»."""
    document, invoice = sale(renderer="ubl")
    earlier = [DocumentReference("invoice", "2026/0001", date(2026, 1, 9))]
    transport, wire = _saphety(_said(REQUEST))
    result = run(transport.transmit(document, replace(invoice, document_type=kind, references=earlier)))
    assert result.provider_id == REQUEST and wire.seen[1].headers["content-type"] == "application/xml"
    assert str(wire.seen[1].url) == f"{LIVE}/api/CountryFormatAsyncRequest/processDocument/PT510000000/{word}/PT"


def test_an_answer_that_never_comes_is_left_to_a_person():
    """Non c'è una pagina per cercare un documento inviato."""
    document, invoice = sale(renderer="ubl")
    transport, wire = _saphety(lost())
    with pytest.raises(OutcomeUnknown) as caught:
        run(transport.transmit(document, invoice))
    assert len(wire.seen) == 2
    found = run(transport.recover(document, invoice, raw=caught.value.raw))
    assert (found.state, found.safe_to_resend, len(wire.seen)) == ("unknown", False, 2)


# ── ciò che arriva ─────────────────────────────────────────────────────────


@pytest.mark.parametrize(("given", "base"), [
    ({}, LIVE), ({"environment": "sandbox", "sandbox_base_url": QUALITY}, QUALITY)])
def test_received_invoices_are_searched_as_the_page_says(given, base):
    """«“RestrictionCriteria” is required on payload»; «the first page is 0»."""
    transport, wire = _saphety(_said([_entry()]), **given)
    page = run(transport.list_received(since=date(2024, 12, 12), limit=10))
    asked = wire.seen[1]
    assert (asked.method, str(asked.url)) == ("POST", f"{base}/api/InboundFinancialDocument/search")
    assert (asked.headers["content-type"], asked.headers["authorization"]) == ("application/json", "Bearer gettone")
    assert wire.body(1) == {
        "RestrictionCriteria": {"CompanyIntlVatCodes": ["PT510000000"], "CreationDateStart": "2024-12-12"},
        "OrderBy": "CreationDate", "OrderDescending": False, "PageNumber": 0, "RowsPerPage": 10}
    (one,) = page.documents
    assert (one.provider_id, one.number, one.sender) == (RECEIVED, "FT SN2402/1002", "Teste AP Buyer")
    assert (one.issued_on, one.received_at) == (date(2024, 9, 20), datetime(2024, 12, 20, 12, 36, 13, tzinfo=UTC))
    assert one.confirmed is False and page.next is None and LINK not in str(one.raw)


def test_pages_go_on_while_they_are_full():
    transport, wire = _saphety(_said([_entry(f"D{n}") for n in range(20)]), _said([_entry("D20")]))
    first = run(transport.list_received())
    second = run(transport.list_received(after=first.next))
    assert (len(first.documents), len(second.documents), second.next) == (20, 1, None)
    assert [wire.body(n)["PageNumber"] for n in (1, 2)] == [0, 1]
    assert {wire.body(n)["RowsPerPage"] for n in (1, 2)} == {20}
    assert "CreationDateStart" not in wire.body(1)["RestrictionCriteria"]


@pytest.mark.parametrize(("since", "day"), [
    (datetime(2026, 7, 2, 0, 30, tzinfo=timezone(timedelta(hours=2))), "2026-07-01"),
    (datetime(2026, 7, 1, 18, 0, tzinfo=UTC), "2026-07-01"), (date(2026, 7, 1), "2026-07-01")])
def test_a_moment_starts_from_its_day(since, day):
    transport, wire = _saphety(_said([]))
    run(transport.list_received(since=since))
    assert wire.body(1)["RestrictionCriteria"]["CreationDateStart"] == day


@pytest.mark.parametrize(("state", "taken"), [
    ("Not_Sent", False), ("Sent", True), ("Accepted", True), ("Rejected", True), ("Paid", True), ("", None)])
def test_who_has_already_taken_a_document(state, taken):
    transport, _wire = _saphety(_said([_entry(state=state)]))
    assert run(transport.list_received()).documents[0].confirmed is taken


def test_an_empty_search_and_an_answer_that_is_not_one():
    transport, _wire = _saphety(_said(None), ok({"messaggio": "manutenzione"}))
    assert run(transport.list_received()).documents == []
    with pytest.raises(ProviderError, match="elenco"):
        run(transport.list_received())


def test_a_search_is_asked_again_after_a_moment_of_trouble():
    """È una POST che non scrive niente."""
    transport, wire = _saphety(ok({}, 503), _said([_entry()]))
    assert len(run(transport.list_received()).documents) == 1 and len(wire.seen) == 3
    broken, _wire = _saphety(*[ok({}, 503)] * 3)
    with pytest.raises(ProviderUnreachable):
        run(broken.list_received())


def test_a_search_needs_to_know_for_whom():
    transport = get_transport("hub", TransportConfig(
        name="saphety", environment="production", username="utente", password="parola", company_id="PT510000000",
        wire=ScriptedWire(TOKEN)))
    transport.config.company_id = None
    with pytest.raises(ProviderError, match="company_id"):
        run(transport.list_received())


def test_a_document_is_taken_by_downloading_it():
    """«will get the CIUS PT content in XML format from the system and set the document to the status “SENT”»."""
    transport, wire = _saphety(httpx.Response(200, content=UBL, headers={"Content-Type": "application/xml"}))
    document = run(transport.fetch_received(RECEIVED))
    assert (document.content, document.filename) == (UBL, f"{RECEIVED}.xml")
    assert str(wire.seen[1].url) == f"{LIVE}/api/InboundFinancialDocument/pullDocument/{RECEIVED}"
    run(transport.confirm_received(RECEIVED))
    assert len(wire.seen) == 2 and "confirm" in transport.operations


def test_a_no_in_place_of_the_file_is_not_a_file():
    transport, _wire = _saphety(_said(None, "blocked"))
    with pytest.raises(ProviderError, match="non porta un documento"):
        run(transport.fetch_received(RECEIVED))


# ── le risposte ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(("response", "given", "body"), [
    ("accepted", {}, {"Status": "Accepted"}), ("paid", {}, {"Status": "Paid"}),
    ("refused", {"reason": "Test reject document"}, {"Status": "Rejected", "Reason": "Test reject document"}),
    ("refused", {"reason": "prezzo", "note": "riga 2"}, {"Status": "Rejected", "Reason": "prezzo; riga 2"}),
    ("refused", {"note": "solo una nota"}, {"Status": "Rejected", "Reason": "solo una nota"})])
def test_a_response_is_a_patch(response, given, body):
    transport, wire = _saphety(_said({}))
    run(transport.send_response(RECEIVED, response, **given))
    assert (wire.seen[1].method, str(wire.seen[1].url)) == ("PATCH", f"{LIVE}/api/InboundFinancialDocument/status")
    assert wire.body(1) == {"Id": RECEIVED, **body}


def test_what_cannot_be_answered():
    """«By rejecting a document the reason must be sent»."""
    transport, wire = _saphety()
    with pytest.raises(ValueError, match="reason"):
        run(transport.send_response(RECEIVED, "refused"))
    with pytest.raises(NotSupported, match="Contestata"):
        run(transport.send_response(RECEIVED, "disputed", reason="prezzo"))
    assert wire.seen == []


def test_a_response_that_was_not_taken_is_not_a_success():
    transport, _wire = _saphety(_said(None, "Document not found"))
    with pytest.raises(ProviderError, match="Document not found"):
        run(transport.send_response(RECEIVED, "accepted"))


# ── i file dell'archivio ───────────────────────────────────────────────────


def _format(kind: str, link: str) -> dict[str, Any]:
    return {"OutboundFinancialDocumentId": ARCHIVED, "FormatType": kind, "ContentType": "application/xml",
            "SignatureProvider": "Xml", "DocumentLink": link}


def test_the_archive_gives_the_files_it_keeps():
    """L'esempio di «Get invoice formats»: il PDF e la UBL, ognuno a un indirizzo che si apre da solo."""
    listed = _said([_format("pdf", f"{LINK}&a=1"), _format("ubl21", LINK), _format("altro", LINK)])
    transport, wire = _saphety(_asked(), listed, httpx.Response(200, content=UBL),
                               httpx.Response(200, content=b"%PDF-1.7"))
    ubl, pdf = run(transport.fetch_evidence(REQUEST))
    assert str(wire.seen[2].url) == f"{LIVE}/api/OutboundFinancialDocument/documentFormats/{ARCHIVED}"
    assert str(wire.seen[3].url) == LINK
    assert all("authorization" not in request.headers for request in wire.seen[3:])
    assert (ubl.content, ubl.filename, ubl.kind) == (UBL, f"{REQUEST}-ubl21.xml", "original")
    assert (pdf.filename, pdf.raw) == (f"{REQUEST}-pdf.pdf", {"FormatType": "pdf"})


def test_there_is_nothing_to_keep_before_the_archive():
    transport, wire = _saphety(_asked("Running", None))
    assert run(transport.fetch_evidence(REQUEST)) == [] and len(wire.seen) == 2


def test_a_file_that_does_not_open_does_not_show_its_address():
    transport, _wire = _saphety(_asked(), _said([_format("signed", LINK)]), ok({}, 403))
    with pytest.raises(ProviderError) as caught:
        run(transport.fetch_evidence(REQUEST))
    assert "token" not in str(caught.value) and not isinstance(caught.value, CredentialsRejected)


# ── la forma della 0.12, e il simulatore ───────────────────────────────────


def test_the_form_of_the_0_12_finds_the_adapter_too():
    wire = ScriptedWire(TOKEN, _asked(), _document("Sent"))
    transport = get_transport("hub", TransportConfig(
        name="saphety", sandbox=False, username="utente", password="parola", company_id="PT510000000", wire=wire))
    assert isinstance(transport, SaphetyTransport)
    assert run(transport.fetch_status(REQUEST)).sdi_status == "Sent"


def _simulated(scenario: str = "auto", **later: Any) -> tuple[Any, Any]:
    clock = {"now": datetime(2026, 12, 4, 9, 0, tzinfo=UTC)}
    wire = simulated_wire("saphety", scenario=scenario, clock=lambda: clock["now"])
    transport = transport_for_provider("saphety", environment="simulator", company_id="PT502011378", wire=wire)
    return transport, clock


def _portuguese() -> tuple[Any, Any]:
    model = replace(sale(renderer="ubl")[1], payments=[Payment(due_date=date(2027, 1, 25))])
    return get_renderer("ubl").render(model), model


@pytest.mark.parametrize(("scenario", "status", "word"), [
    ("delivered", "delivered", "Received"), ("accepted", "accepted", "Received"), ("refused", "rejected", "Rejected"),
    ("paid", "accepted", "Paid"), ("not_delivered", "not_delivered", "NotIntegrated"),
    ("rejected", "rejected", "Error"), ("stuck", "pending", "Running")])
def test_every_outcome_in_the_simulator(scenario, status, word):
    transport, clock = _simulated(scenario)
    sent = run(transport.transmit(*_portuguese()))
    clock["now"] += timedelta(days=60)
    told = run(transport.fetch_status(sent.provider_id))
    assert (told.status, told.sdi_status) == (status, word)
    assert bool(told.message) == (scenario in ("refused", "rejected", "not_delivered"))


def test_the_whole_way_of_a_received_document_in_the_simulator():
    transport, _clock = _simulated()
    taken = run(_all(transport.received(confirm=True)))
    assert taken and not any(document.problem for document in taken)
    assert run(_all(transport.received(confirm=True))) == []
    first = taken[0]
    run(transport.send_response(first.provider_id, "refused", reason="prezzo sbagliato"))
    (arrival,) = [one for one in simulator_of(transport).arrivals if one.key == first.provider_id]
    assert arrival.responses == [{"word": "Rejected", "reason": "prezzo sbagliato"}]
    assert run(transport.list_received()).documents[0].raw["IntegrationStatus"] == "Rejected"


def test_a_token_that_expires_in_the_simulator_is_asked_again():
    transport, _clock = _simulated("expired_token@inbox")
    assert run(transport.list_received()).documents
