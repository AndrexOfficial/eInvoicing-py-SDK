"""Pagero: la lavorazione di un file, le fatture ricevute, le prove, l'azienda e la sua regione.

Le pagine, lette il 2026-12-26: https://app.swaggerhub.com/apis-docs/pagero-api/file-api/2.7.0 (l'esempio
di ``File`` e quello di ``error``), https://pagero.github.io/document-api-doc/ (1.7.3),
https://app.swaggerhub.com/apis-docs/pagero-api/company-api/1.0.1. Le risposte si provano in
``test_adapter_pagero_answers.py``.
"""
from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, date, datetime
from typing import Any

import httpx
import pytest

from einvoice import Attachment, Payment, get_renderer
from einvoice.errors import (
    CredentialsRejected,
    OutcomeUnknown,
    ProviderConfigError,
    ProviderError,
    ProviderUnreachable,
)
from einvoice.mock import MockClock
from einvoice.simulator import simulated_wire
from einvoice.transport import transport_for_provider
from einvoice.transport._tokens import forget_tokens
from einvoice.transport.adapters.pagero import PageroTransport
from einvoice.transport.base import TransportConfig
from einvoice.transport.registry import get_transport
from wire_tools import ScriptedWire, lost, ok, sale

FILE, DOCUMENT, COMPANY = ("64f976ea-ecd3-4725-a8eb-26a34a626a71", "0c1f3a86-9f1c-4f1e-8a1d-0f6f6f3f1c11",
                           "5f1b3349-e79e-44fd-97b0-feceb78b409b")
ACCESS = {"client_id": "app", "client_secret": "segreto", "username": "utente", "password": "parola"}
TOKEN = {"POST /oauth/v2/oauth-token": ok({"access_token": "gettone", "expires_in": 3600})}
API = "https://api.pageroonline.com"
NOTHING = ok({"meta": {}, "items": []})
#: Un servizio fermo: risponde 200.
PAGE = b"<!doctype html><html><body>Maintenance</body></html>"


@pytest.fixture(autouse=True)
def _no_tokens_from_another_test():
    forget_tokens()


def run(work: Any) -> Any:
    return asyncio.run(work)


def script(*replies: Any, **routes: Any) -> ScriptedWire:
    return ScriptedWire(*replies, routes={**TOKEN, **routes})


def hub(wire: Any, **config: Any) -> PageroTransport:
    found = transport_for_provider("pagero", wire=wire, **{
        "environment": "production", "company_id": COMPANY, **ACCESS, **config})
    assert isinstance(found, PageroTransport)
    return found


def _raw(content: bytes, status: int = 200, **headers: str) -> httpx.Response:
    return httpx.Response(status, content=content, headers={k.replace("_", "-"): v for k, v in headers.items()})


def _asked(wire: ScriptedWire, index: int = -1) -> tuple[str, str]:
    return wire.seen[index].method, str(wire.seen[index].url)


def _told(*, countries: tuple[str, str] = ("SE", "IT"), **more: Any) -> dict[str, Any]:
    """Un documento della Document API, coi soli campi che si leggono."""
    return {"id": DOCUMENT, "fileId": FILE, "createTime": "2026-12-24T09:15:00.250Z", "sendMode": "Production",
            "isFetched": False, "attachments": [],
            "documentInfo": {
                "direction": "Received", "documentType": "Invoice", "documentSubType": "Debit",
                "documentIdentifier": "INV093845", "issueDate": "2026-12-23", "amounts": {"currency": "EUR"},
                "senderParty": {"name": "Acme inc.", "address": {"countryCode": countries[0]}},
                "receiverParty": {"name": "Beta Srl", "address": {"countryCode": countries[1]}}}, **more}


def _status(word: str) -> dict[str, Any]:
    return {"latestBusinessStatus": {"businessStatus": word, "hasNotification": False, "description": "dal cliente"}}


async def _all(received: Any) -> list[Any]:
    return [document async for document in received]


# ── a che punto è un invio ─────────────────────────────────────────────────


@pytest.mark.parametrize("part, status, message", [
    ({"status": "Processing", "processingStatus": "AwaitingDelivery"}, "pending", None),
    ({"status": "AwaitingInteraction", "awaitingInteractionOperations": ["AddAttachments"]}, "pending", "portale"),
    ({"status": "Cancelled"}, "not_delivered", None),
    ({"status": "Error", "error": {
        "description": "Description of the error", "additionalInformation": "Additional information about the error",
        "documentErrors": [{"title": "The title", "description": "The description of the resolvable error"}]}},
     "error", "Description of the error; The description of the resolvable error; Additional information"),
])
def test_a_part_of_the_file_that_wants_attention(part, status, message):
    """«A Filepart which has been successfully processed will not be visible in the API»."""
    wire = script(ok({"meta": {}, "items": [{"id": "p1", "file": {"id": FILE}, **part}]}))
    found = run(hub(wire).fetch_status(FILE))
    assert _asked(wire) == ("GET", f"{API}/file/v2/files/{FILE}/fileparts")
    assert (found.status, found.sdi_status) == (status, part["status"])
    assert found.message is None if message is None else message in found.message


@pytest.mark.parametrize("more, status, word", [
    ({}, "delivered", "NoStatus"), (_status("InProcess"), "delivered", "InProcess"),
    (_status("Accepted"), "accepted", "Accepted"),
    (_status("Paid"), "accepted", "Paid"), (_status("Rejected"), "rejected", "Rejected"),
    (_status("Submitted"), "pending", "Submitted"), (_status("Factored"), "delivered", "Factored"),
])
def test_when_no_part_is_left_the_document_says_the_outcome(more, status, word):
    """«The status value `NoStatus` is a special case which will return all documents that do not have a
    value in latestBusinessStatus»."""
    wire = script(NOTHING, ok({"meta": {}, "items": [_told(**more)]}))
    found = run(hub(wire).fetch_status(FILE))
    assert _asked(wire) == ("GET", f"{API}/document/v1/documents?fileId={FILE}&direction=Sent&limit=1")
    assert (found.provider_id, found.status, found.sdi_status) == (FILE, status, word)


def test_a_certification_document_is_not_said_to_be_delivered():
    wire = script(NOTHING, ok({"items": [_told(sendMode="Certification")]}))
    found = run(hub(wire, environment="sandbox").fetch_status(FILE))
    assert found.status == "delivered" and "non la consegna" in found.message


def test_a_file_that_left_no_trace_decides_nothing():
    found = run(hub(script(NOTHING, NOTHING)).fetch_status(FILE))
    assert found.status == "unknown" and "90 giorni" in found.message


def test_the_files_that_failed_later_are_asked_together():
    """«Check periodically»: un operatore può dire giorni dopo che la consegna non è riuscita."""
    part = {"id": "p1", "file": {"id": FILE}, "status": "Error", "error": {"description": "Undeliverable"}}
    full = {"items": [part] * 100}
    wire = script(ok(full), ok({"items": [part]}))
    found = run(hub(wire).fetch_problems(since=datetime(2026, 12, 20, 10, tzinfo=UTC)))
    assert len(found) == 101 and (found[0].provider_id, found[0].status, found[0].message) == (
        FILE, "error", "Undeliverable")
    assert _asked(wire, 1) == ("GET", f"{API}/file/v2/fileparts?companyId={COMPANY}&sendMode=Production"
                                      "&status=AwaitingInteraction,Error&modifiedTimeFrom=2026-12-20T10%3A00%3A00Z"
                                      "&sort=createTime&offset=0&limit=100")
    assert "offset=100" in _asked(wire)[1]


# ── dopo una risposta persa ────────────────────────────────────────────────


def test_a_lost_upload_is_found_by_name_and_recognised_by_content():
    document = sale(renderer="ubl")
    listed = {"items": [{"id": "vecchio", "senderReference": document[0].filename, "createTime": "2025-12-26T08:00:00Z"},
                        {"id": FILE, "senderReference": document[0].filename, "createTime": "2026-12-26T08:00:00Z"}]}
    wire = script(lost(), ok(listed), _raw(sale("2025/0007", renderer="ubl")[0].content), _raw(document[0].content))
    transport = hub(wire)
    with pytest.raises(OutcomeUnknown):
        run(transport.transmit(*document))
    found = run(transport.recover(*document))
    assert found.result is not None and found.result.provider_id == FILE
    assert _asked(wire, 2) == ("GET", f"{API}/file/v2/files?companyId={COMPANY}&sendMode=Production"
                                      f"&documentType=Invoice&senderReference={document[0].filename}&offset=0&limit=100")
    assert wire.calls[3:] == ["GET /file/v2/files/vecchio/payload", f"GET /file/v2/files/{FILE}/payload"]


@pytest.mark.parametrize("instead", [PAGE, b"", b'{"errorCode": "503"}', b"<Fault><Code>503</Code></Fault>"],
                         ids=["page", "nothing", "error", "fault"])
def test_what_comes_in_place_of_the_file_decides_nothing(instead):
    """Preso per un file diverso direbbe «non è fra quelli inviati», e la fattura partirebbe due volte."""
    document = sale(renderer="ubl")
    wire = script(ok({"items": [{"id": FILE, "senderReference": document[0].filename}]}), _raw(instead))
    with pytest.raises(ProviderError, match=r"non porta un documento|è arrivato altro"):
        run(hub(wire).recover(*document))


def test_a_file_that_never_arrived_can_leave_again():
    found = run(hub(script(NOTHING)).recover(*sale(renderer="ubl")))
    assert found.result is None and found.safe_to_resend


def test_a_search_that_fails_does_not_say_the_file_is_missing():
    with pytest.raises(ProviderUnreachable):
        run(hub(script(lost(), lost(), lost())).recover(*sale(renderer="ubl")))


# ── le fatture ricevute ────────────────────────────────────────────────────


@pytest.mark.parametrize("environment, modes", [("production", "Production"), ("sandbox", "Test%2CCertification")])
def test_the_list_never_mixes_tests_and_real_invoices(environment, modes):
    wire = script(ok({"meta": {}, "items": [_told()]}))
    page = run(hub(wire, environment=environment).list_received(since=date(2026, 12, 1)))
    address = _asked(wire)[1]
    assert address == (f"{API}/document/v1/documents?companyId={COMPANY}&direction=Received&documentType=Invoice"
                       "&showFetchedOnly=false&createTimeFrom=2026-12-01T00%3A00%3A00Z&sort=createTime&offset=0"
                       f"&limit=100&sendMode={modes}") or address.replace(",", "%2C").endswith(f"sendMode={modes}")
    document, = page.documents
    assert (document.provider_id, document.sender, document.number, document.issued_on) == (
        DOCUMENT, "Acme inc.", "INV093845", date(2026, 12, 23))
    assert document.received_at == datetime(2026, 12, 24, 9, 15, 0, 250000, tzinfo=UTC) and page.next is None


def test_who_sees_one_company_does_not_have_to_say_which():
    wire = script(NOTHING)
    run(hub(wire, company_id=None).list_received())
    assert "companyId" not in _asked(wire)[1] and "createTimeFrom" not in _asked(wire)[1]


def _numbered(count: int, first: int = 0) -> httpx.Response:
    return ok({"items": [_told(id=f"d{first + place}", createTime=f"2026-12-24T09:{(first + place) % 60:02d}:00.000Z")
                         for place in range(count)]})


def test_past_ten_thousand_the_list_starts_again_from_a_date():
    """«The maximum value of offset + limit is 10 000»."""
    wire = script(_numbered(1000), _numbered(1000))
    transport = hub(wire)
    page = run(transport.list_received(after="|8000", limit=1000))
    assert page.next == "|9000"
    page = run(transport.list_received(after=page.next, limit=1000))
    assert "offset=9000&limit=1000" in _asked(wire)[1]
    assert page.next == "2026-12-24T09:39:00+00:00|0"
    wire.replies.append(_numbered(1))
    assert run(transport.list_received(after=page.next, limit=1000)).next is None
    assert "createTimeFrom=2026-12-24T09%3A39%3A00Z" in _asked(wire)[1] and "offset=0" in _asked(wire)[1]


INVOICE = sale(renderer="ubl")[0].content


@pytest.mark.parametrize("extra, asked", [
    ({}, ["targetdocument"]), ({"received_format": "source"}, ["sourcedocument"])])
def test_the_file_is_in_the_format_of_who_receives(extra, asked):
    wire = script(_raw(INVOICE, Content_Type="text/xml"))
    document = run(hub(wire, extra=extra).fetch_received(DOCUMENT))
    assert wire.calls[1:] == [f"GET /document/v1/documents/{DOCUMENT}/{asked[0]}"]
    assert (document.content, document.filename) == (INVOICE, f"{DOCUMENT}.xml")


@pytest.mark.parametrize("first", [ok({"errorCode": "404", "description": "Not found"}, 404), _raw(b"ISA*00*")])
def test_where_it_is_not_there_the_file_of_the_sender_is_taken(first):
    wire = script(first, _raw(INVOICE))
    document = run(hub(wire).fetch_received(DOCUMENT))
    assert document.raw == {"format": "source"} and document.content == INVOICE


def test_a_refused_access_is_not_a_missing_file():
    wire = script(ok({}, 403))
    with pytest.raises(CredentialsRejected):
        run(hub(wire).fetch_received(DOCUMENT))
    assert len(wire.seen) == 2


def test_the_attachments_that_are_not_in_the_file():
    listed = [{"id": "a1", "name": "bolla.pdf", "presentation": False, "primaryPresentation": False, "legal": False},
              {"id": "a2", "name": "originale.xml.p7m", "presentation": False, "primaryPresentation": False,
               "legal": True}]
    wire = script(ok(_told(attachments=listed)), _raw(b"%PDF-1.7"), _raw(b"0\x82"))
    found = run(hub(wire).fetch_attachments(DOCUMENT))
    assert [(one.filename, one.content, one.mime, one.description) for one in found] == [
        ("bolla.pdf", b"%PDF-1.7", "application/pdf", None),
        ("originale.xml.p7m", b"0\x82", found[1].mime, "legal")]
    assert wire.calls[-1] == f"GET /document/v1/documents/{DOCUMENT}/attachments/a2/payload"


def test_a_page_is_an_attachment_only_when_it_is_called_so():
    def listed(name: str) -> Any:
        return ok(_told(attachments=[{"id": "a1", "name": name, "legal": False}]))

    with pytest.raises(ProviderError, match="una pagina web"):
        run(hub(script(listed("bolla.pdf"), _raw(PAGE))).fetch_attachments(DOCUMENT))
    found, = run(hub(script(listed("condizioni.html"), _raw(PAGE))).fetch_attachments(DOCUMENT))
    assert (found.content, found.mime) == (PAGE, "text/html")


def test_an_invoice_is_taken_only_when_pagero_says_so():
    """``POST /documents/fetch`` ridà gli ids che ha segnato."""
    wire = script(ok({"ids": [DOCUMENT]}), ok({"ids": []}), ok(_told(isFetched=True)), ok({"ids": []}), ok(_told()))
    transport = hub(wire)
    run(transport.confirm_received(DOCUMENT))
    assert _asked(wire) == ("POST", f"{API}/document/v1/documents/fetch") and wire.body() == {"ids": [DOCUMENT]}
    run(transport.confirm_received(DOCUMENT))
    with pytest.raises(ProviderError, match="non risulta segnata"):
        run(transport.confirm_received(DOCUMENT))


# ── le prove ───────────────────────────────────────────────────────────────


def test_the_evidence_is_the_story_and_the_delivered_file():
    story = _told(businessStatusHistory=[{"businessStatus": "Accepted"}])
    wire = script(ok({"items": [_told()]}), ok(story), _raw(INVOICE))
    delivery, original = run(hub(wire).fetch_evidence(FILE))
    assert (delivery.kind, delivery.raw, delivery.provider_id) == ("delivery", story, FILE)
    assert (original.kind, original.content) == ("original", INVOICE)


def test_what_was_printed_has_only_the_story():
    wire = script(ok({"items": [_told()]}), ok(_told()), ok({}, 404))
    assert [one.kind for one in run(hub(wire).fetch_evidence(FILE))] == ["delivery"]
    assert run(hub(script(NOTHING)).fetch_evidence(FILE)) == []


@pytest.mark.parametrize("instead", [PAGE, b"", b'{"errorCode": "503"}'], ids=["page", "nothing", "error"])
def test_a_file_that_did_not_come_is_not_a_file_that_is_not_there(instead):
    """Le prove si conservano: senza l'originale sembrerebbero intere."""
    with pytest.raises(ProviderError, match="non porta un documento"):
        run(hub(script(ok({"items": [_told()]}), ok(_told()), _raw(instead))).fetch_evidence(FILE))


# ── l'azienda e la regione ─────────────────────────────────────────────────


def _companies(*regions: str) -> httpx.Response:
    return ok([{"id": COMPANY if place == 0 else f"altra-{place}", "name": "Acme inc.",
                "region": {"id": region, "baseUrl": f"https://api.{region}.pageroonline.com"}}
               for place, region in enumerate(regions)])


def test_the_access_is_checked_on_the_companies():
    wire = script(_companies("europe1", "europe2"))
    assert run(hub(wire).check_access())
    assert _asked(wire) == ("GET", f"{API}/company/v1/companies")


@pytest.mark.parametrize("regions, config, why", [
    (("europe2",), {}, r"extra=\{'region': 'europe2'\}"), (("europe1",), {"company_id": "un'altra"}, "company_id"),
    (("europe1", "europe1"), {"company_id": None}, "2 aziende")])
def test_a_company_that_is_not_there_or_is_elsewhere(regions, config, why):
    with pytest.raises(ProviderError, match=why):
        run(hub(script(_companies(*regions)), **config).check_access())


@pytest.mark.parametrize("environment", ["production", "sandbox"])
def test_every_call_goes_to_the_region_of_the_company(environment):
    """https://pagero.github.io/partners/apis/api-regional-support/: il token vale in tutte."""
    wire = script(_companies("europe2"), NOTHING)
    transport = hub(wire, extra={"region": "europe2"}, environment=environment)
    assert run(transport.check_access()) and run(transport.list_received()).documents == []
    assert [request.url.host for request in wire.seen] == [
        "sso.pageroonline.com", "api.europe2.pageroonline.com", "api.europe2.pageroonline.com"]


def test_a_region_is_a_word_and_not_an_address():
    with pytest.raises(ProviderConfigError, match="europe2"):
        hub(script(), extra={"region": "evil.example/"})


def _former(wire: Any, *, sandbox: bool, extra: dict[str, Any] | None = None) -> Any:
    """Il trasporto scritto come nella 0.12."""
    return get_transport("hub", TransportConfig(
        name="pagero", sandbox=sandbox, wire=wire, username="utente", password="parola",
        extra={"client_id": "app", "client_secret": "segreto", **(extra or {})}))


@pytest.mark.parametrize("extra", [{"region": "evil.example/"}, {"received_format": "pdf"}])
def test_in_the_form_of_0_12_the_mistake_comes_out_later(extra):
    wire = script()
    transport = _former(wire, sandbox=False, extra=extra)
    with pytest.raises(ProviderError):
        run(transport.transmit(*sale(renderer="ubl")))
    assert wire.seen == []


# ── col simulatore ─────────────────────────────────────────────────────────


NOW = datetime(2026, 12, 23, 10, 0, tzinfo=UTC)


def simulated(wire: Any) -> PageroTransport:
    return hub(wire, environment="simulator")


def _sale(**options: Any) -> Any:
    invoice = replace(sale(renderer="ubl", **options)[1], payments=[Payment(due_date=date(2027, 1, 31))])
    return get_renderer("ubl").render(invoice), invoice


@pytest.mark.parametrize("scenario, status, word", [
    ("accepted", "accepted", "Accepted"), ("paid", "accepted", "Paid"), ("refused", "rejected", "Rejected"),
    ("delivered", "delivered", "NoStatus"), ("rejected", "error", "Error"), ("stuck", "pending", "Processing")])
def test_a_sent_invoice_from_start_to_end(scenario, status, word):
    clock = MockClock(NOW)
    wire = simulated_wire("pagero", scenario=scenario, clock=clock)
    transport = simulated(wire)
    key = run(transport.transmit(*_sale())).provider_id
    clock.advance(days=20)
    found = run(transport.fetch_status(key))
    assert (found.status, found.sdi_status) == (status, word)
    assert [one.provider_id for one in run(transport.fetch_problems())] == ([key] if status == "error" else [])


def test_the_received_ones_are_taken_once_and_answered():
    clock = MockClock(NOW)
    wire = simulated_wire("pagero", clock=clock)
    transport = simulated(wire)
    documents = run(_all(transport.received(confirm=True)))
    assert documents and all(document.content and not document.problem for document in documents)
    assert run(transport.list_received()).documents == []
    run(transport.send_response(documents[0].provider_id, "refused", reason="REF", note="Manca l'ordine"))
    arrival = next(one for one in wire.arrivals if one.key == documents[0].provider_id)
    assert arrival.responses == [{"word": "RE", "reason": "REF", "note": "Manca l'ordine"}]


def test_the_attachments_of_an_arrived_invoice():
    _rendered, invoice = _sale()
    invoice = replace(invoice, attachments=[Attachment("bolla.pdf", b"%PDF-1.7 bolla", "application/pdf")])
    wire = simulated_wire("pagero", clock=MockClock(NOW))
    arrival = wire.arrive(get_renderer("ubl").render(invoice).content)
    found, = run(simulated(wire).fetch_attachments(arrival.key))
    assert (found.filename, found.content) == ("bolla.pdf", b"%PDF-1.7 bolla")


@pytest.mark.parametrize("fault", ["timeout_after", "gateway_timeout", "timeout_before"])
def test_an_answer_lost_while_sending_is_found_again(fault):
    wire = simulated_wire("pagero", scenario=f"delivered+{fault}@send", clock=MockClock(NOW))
    transport, document = simulated(wire), _sale()
    with pytest.raises(OutcomeUnknown):
        run(transport.transmit(*document))
    found = run(transport.recover(*document))
    assert (found.result is None) == (fault == "timeout_before")
    if found.result is not None:
        assert run(transport.fetch_status(found.result.provider_id)).status in ("pending", "delivered")


def test_an_expired_token_is_renewed_once():
    wire = simulated_wire("pagero", scenario="accepted+expired_token@status", clock=MockClock(NOW))
    transport = simulated(wire)
    key = run(transport.transmit(*_sale())).provider_id
    assert run(transport.fetch_status(key)).status in ("pending", "delivered", "accepted")


def test_the_form_of_0_12_uses_the_same_adapter():
    transport = _former(simulated_wire("pagero", clock=MockClock(NOW)), sandbox=True)
    assert isinstance(transport, PageroTransport)
    assert run(transport.transmit(*_sale())).provider_id
