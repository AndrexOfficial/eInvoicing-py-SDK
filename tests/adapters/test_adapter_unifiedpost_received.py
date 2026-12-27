"""Banqup (Unifiedpost): lo stato, ciò che arriva, le risposte, la forma della 0.12 e il simulatore.

Le pagine sono quelle di https://docs.btx.banqup.com/docs/, lette il 2026-12-26: la ricetta
``recipes/e-invoicing/process-purchase-invoices`` per ciò che arriva, ``api-guides/e-invoicing/sales-invoice-flow``
per gli stati, ``einvoicing/einvoicing_core/{approve,dispute,refuse}-document`` per le risposte. L'invio sta in
``test_adapter_unifiedpost.py``.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime
from typing import Any
from urllib.parse import urlsplit

import httpx
import pytest
from test_adapter_unifiedpost import (
    CUSTOMER,
    DOCUMENT,
    HOSTS,
    KEYS,
    SENT,
    SPACE,
    TOKEN,
    _document,
    _listed,
    _recipe,
    _transport,
    run,
)

from einvoice import get_renderer
from einvoice.errors import (
    CredentialsRejected,
    DocumentRejected,
    NotSupported,
    ProviderConfigError,
    ProviderError,
    ProviderUnreachable,
)
from einvoice.mock import MockClock
from einvoice.simulator import simulated_wire, simulator_of
from einvoice.simulator.model import SimRequest
from einvoice.transport import transport_for_provider
from einvoice.transport.adapters.unifiedpost import UnifiedpostTransport
from einvoice.transport.base import TransportConfig
from einvoice.transport.registry import get_transport
from wire_tools import ScriptedWire, lost, ok, sale

CORE = f"{HOSTS['sandbox']}/documents/core"
STORE = "https://storage.googleapis.com/gcs-rxjekoxh-eu-datastore-uat/transaction/da3484f2-cd58-4036-85b1-f833d0c841da"

# ── le risposte della ricetta ──────────────────────────────────────────────
PURCHASE = {
    "id": "213d22ab-0a81-475c-b545-2e6e48c2197b", "spaceId": SPACE, "source": "documentprocessor", "folder": "PURCHASES",
    "status": {"pay": "UNPAID", "document": "VALIDATED", "processing": "GENERATED_DOCUMENT_NUMBER"},
    "category": "INVOICE", "metadata": {
        "documentNumber": "ABC000008", "issueDate": "2025-09-23", "dueDate": "2025-10-23", "currencyCode": "EUR",
        "supplier": {"legalName": "BamBam", "globalIdentifiers": {"global:participantId": "0208:0805372241"}}},
    "tags": ["SEEN"], "timestamps": {"createdAt": "2025-10-10T11:47:58.535376Z"}}
#: I tre file: com'è arrivato, la copia leggibile, e quello che Banqup riscrive da sé.
ORIGINAL = {
    "id": "ca23a28b-135c-243f-a767-f83802f081fc", "type": "legal_xml", "filename": "sales_invoice.xml",
    "contentType": "application/xml", "size": 45330, "status": "VIRUS_SCANNED", "main": True, "original": True,
    "uploadUrl": f"{STORE}/2d4b7560-88ef-458e-8bfd-a7c17cb7cc83/ca23a28b-135c-442f-a767-f83802f081fc?GoogleAccessId="
                 "sw-btxdata-3fac8c-uat-eu@pj-bu-btxdata-uat-eu.iam.gserviceaccount.com&Expires=1762942936&Signature="
                 "EUEh8UvR4Fw6gWg6zWLE9j9pC9n0G8TA0MCkrZNMItkNzqdq5W7mS0rOrE6wjzJgYgGpr6RSihUB3ETJ1PFTd7%2FDXYd5h%3D%3D"}
READABLE = {**ORIGINAL, "id": "9e9286cf-a974-481c-a32a-81e3a7692a68", "type": "com.unifiedpost.btx.pdf:invoice:1.0",
            "filename": "copy.pdf", "contentType": "application/pdf", "main": False, "original": False,
            "uploadUrl": f"{STORE}/2d4b8560/9e9288cf?Expires=1762942936&Signature=Vmd"}
REWRITTEN = {**ORIGINAL, "id": "92782eb5-90b3-4a23-9f31-f4b160ab4739", "type": "eu.peppol.bis3:invoice:2024.11",
             "filename": "bis3.xml", "main": False, "original": False,
             "uploadUrl": f"{STORE}/2d4b7560-98ef/92787eb5?Expires=1762942936&Signature=mVc3"}


def _files(*files: dict[str, Any]) -> httpx.Response:
    return ok({"document_representations": list(files), "currentPage": 0, "pageSize": 20})


# ── lo stato e l'accesso ───────────────────────────────────────────────────


@pytest.mark.parametrize("state, delivery, status, told", [
    ("VALIDATED", "SENDING", "pending", "SENDING"), ("VALIDATED", "READY_TO_SEND", "pending", "READY_TO_SEND"),
    ("VALIDATED", "SENT", "delivered", "SENT"), ("VALIDATED", "RECEIVED", "delivered", "RECEIVED"),
    ("VALIDATED", "DELIVERY_FAILED", "not_delivered", "DELIVERY_FAILED"),
    ("VALIDATED", "DELIVERY_REJECTED", "rejected", "DELIVERY_REJECTED"),
    ("FULLY_APPROVED", "SENT", "accepted", "FULLY_APPROVED"), ("REFUSED", "RECEIVED", "rejected", "REFUSED"),
    ("DISPUTED", "SENT", "delivered", "DISPUTED"), ("CANCELED", "SENT", "unknown", "CANCELED"),
    ("AWAITING_VALIDATION", "", "pending", "AWAITING_VALIDATION"), ("INVALID", "", "rejected", "INVALID"),
    ("VALIDATED", "", "pending", "VALIDATED"), ("DRAFT", "", "unknown", "DRAFT")])
def test_the_status_of_a_document(state, delivery, status, told):
    """La consegna e il documento hanno uno stato ciascuno: conta di più ciò che ha detto il cliente."""
    wire = ScriptedWire(TOKEN, ok(_document(state, delivery)))
    found = run(_transport(wire).fetch_status(DOCUMENT))
    assert (found.status, found.sdi_status) == (status, told)
    assert found.resumable is (told in ("DELIVERY_FAILED", "AWAITING_VALIDATION", "VALIDATED"))
    assert str(wire.seen[1].url) == (
        f"{CORE}/transaction/v2/spaces/{SPACE}/documents/{DOCUMENT}?include=processingData")


def test_the_access_is_tried_by_reading():
    wire = ScriptedWire(TOKEN, _listed())
    assert run(_transport(wire).check_access())
    assert (wire.seen[1].method, str(wire.seen[1].url)) == (
        "GET", f"{CORE}/transaction/v2/spaces/{SPACE}/documents?pageSize=1")
    for reply, kind in ((httpx.Response(403), CredentialsRejected), (ok({"title": "Not Found"}, 404), ProviderError)):
        with pytest.raises(kind):
            run(_transport(ScriptedWire(TOKEN, reply)).check_access())


@pytest.mark.parametrize("missing", ["client_id", "client_secret", "company_id"])
def test_every_credential_is_needed(missing):
    with pytest.raises(ProviderConfigError, match=missing):
        _transport(ScriptedWire(), **{missing: None})


# ── ciò che arriva ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("asked, since", [
    ({}, None), ({"since": datetime(2025, 10, 1, 8, 30, tzinfo=UTC)}, "2025-10-01T08:30:00Z")])
def test_the_list_of_the_purchases(asked, since):
    wire = ScriptedWire(TOKEN, _listed(PURCHASE))
    page = run(_transport(wire).list_received(**asked))
    url = wire.seen[1].url
    assert (wire.seen[1].method, str(url).partition("?")[0]) == ("GET", f"{CORE}/transaction/v2/spaces/{SPACE}/documents")
    assert dict(url.params) == {
        "folder": "PURCHASES", "category": "INVOICE,CREDIT_NOTE", "include": "timestamps", "sortBy": "createdAt.asc",
        "page": "0", "pageSize": "100", **({"createdAt[gte]": since} if since else {})}
    document, = page.documents
    assert (document.provider_id, document.number, document.sender, document.issued_on, document.confirmed) == (
        PURCHASE["id"], "ABC000008", "BamBam", date(2025, 9, 23), None)
    assert document.received_at == datetime(2025, 10, 10, 11, 47, 58, 535376, tzinfo=UTC) and page.next is None


def test_the_list_goes_on_after_a_full_page():
    wire = ScriptedWire(TOKEN, _listed(*[PURCHASE] * 200), _listed())
    transport = _transport(wire)
    first = run(transport.list_received(limit=500))
    assert wire.seen[1].url.params["pageSize"] == "200", "di più non ne dà"
    assert run(transport.list_received(after=first.next, limit=500)).documents == []
    assert (first.next, wire.seen[2].url.params["page"]) == ("1", "1")


@pytest.mark.parametrize("files, chosen", [
    ([ORIGINAL, READABLE, REWRITTEN], ORIGINAL), ([READABLE, REWRITTEN, ORIGINAL], ORIGINAL),
    ([READABLE, REWRITTEN], REWRITTEN), ([READABLE], READABLE),
    ([{**ORIGINAL, "status": "VIRUS_SCANNING"}, REWRITTEN], REWRITTEN),
    ([REWRITTEN, {**READABLE, "type": "fr.ctc:factur-x-en16931", "original": True}],
     {**READABLE, "type": "fr.ctc:factur-x-en16931", "original": True})])
def test_the_file_is_the_one_that_arrived(files, chosen):
    """Gli altri li scrive Banqup. L'indirizzo è di un altro servizio, e il token non ci va."""
    content = b"%PDF-1.7" if chosen["contentType"] == "application/pdf" else sale(renderer="ubl")[0].content
    wire = ScriptedWire(TOKEN, _files(*files), httpx.Response(200, content=content))
    found = run(_transport(wire).fetch_received(PURCHASE["id"]))
    assert str(wire.seen[1].url) == f"{CORE}/transaction/v1/spaces/{SPACE}/documents/{PURCHASE['id']}/representations"
    assert str(wire.seen[2].url) == chosen["uploadUrl"] and "authorization" not in wire.seen[2].headers
    assert (found.content, found.filename) == (content, chosen["filename"])
    assert found.raw["representation"]["id"] == chosen["id"] and "Signature" not in str(found.raw)


@pytest.mark.parametrize("replies, kind, told", [
    ([_files()], ProviderError, "non ha ancora un file"),
    ([_files({**ORIGINAL, "status": "VIRUS_ERROR"}, {**READABLE, "status": "PROCESSING", "uploadUrl": None})],
     ProviderError, "non ha ancora un file"),
    ([ok({"currentPage": 0})], ProviderError, ""),
    ([_files(ORIGINAL), httpx.Response(403, text="ExpiredToken")], ProviderError, "chiede un indirizzo nuovo"),
    ([_files(ORIGINAL), lost(), lost(), lost()], ProviderUnreachable, "nessuna risposta"),
    ([_files(ORIGINAL), httpx.Response(200, text="<html></html>")], ProviderError, "non è un XML"),
    ([_files({**ORIGINAL, "uploadUrl": "http://path/to/file.xml"})], ProviderError, "indirizzo https")])
def test_a_file_that_does_not_come(replies, kind, told):
    wire = ScriptedWire(TOKEN, *replies)
    with pytest.raises(ProviderError) as found:
        run(_transport(wire).fetch_received(PURCHASE["id"]))
    assert type(found.value) is kind and told in str(found.value) and wire.replies == []
    assert "Signature" not in f"{found.value} {found.value.raw}"


def test_there_is_no_mark_and_no_proof():
    """Un documento ricevuto non ha un segno di lettura, e le prove di consegna non sono pubblicate."""
    transport = _transport(ScriptedWire())
    assert transport.operations == {"send", "status", "recover", "access", "receive", "respond"}
    for work in (transport.confirm_received(PURCHASE["id"]), transport.fetch_evidence(DOCUMENT)):
        with pytest.raises(NotSupported):
            run(work)


# ── le risposte ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("response, given, call, body", [
    ("accepted", {}, "approve", None), ("accepted", {"reason": "OTHER", "note": "Va bene"}, "approve", None),
    ("disputed", {"reason": "INCORRECT_VAT_RATE"}, "dispute", {"reason": "INCORRECT_VAT_RATE"}),
    ("disputed", {"reason": "INCORRECT_VAT_RATE", "note": "21%"}, "dispute",
     {"reason": "INCORRECT_VAT_RATE", "otherReason": "21%"}),
    ("disputed", {"reason": "Il prezzo", "note": "10 €"}, "dispute", {"reason": "OTHER", "otherReason": "Il prezzo; 10 €"}),
    ("disputed", {"note": "Manca un collo"}, "dispute", {"reason": "OTHER", "otherReason": "Manca un collo"}),
    ("refused", {"reason": "INCORRECT_VAT_RATE", "note": "21%"}, "refuse", {"reason": "INCORRECT_VAT_RATE"})])
def test_the_answers_of_the_recipe(response, given, call, body):
    wire = ScriptedWire(TOKEN, httpx.Response(202))
    run(_transport(wire).send_response(PURCHASE["id"], response, **given))
    assert (wire.seen[1].method, str(wire.seen[1].url)) == (
        "POST", f"{CORE}/v1/spaces/{SPACE}/documents/{PURCHASE['id']}:{call}")
    assert (wire.body(1) if wire.seen[1].content else None) == body


@pytest.mark.parametrize("response, reason, kind", [
    ("refused", "", ValueError), ("refused", "Il prezzo", ValueError), ("refused", "OTHER", ValueError),
    ("disputed", "", ValueError), ("paid", "", NotSupported), ("sì", "", ValueError)])
def test_an_answer_that_cannot_be_given(response, reason, kind):
    """L'elenco dei motivi è chiuso, e «OTHER» c'è solo per contestare."""
    wire = ScriptedWire()
    with pytest.raises(kind):
        run(_transport(wire).send_response(PURCHASE["id"], response, reason=reason))
    assert wire.seen == []


@pytest.mark.parametrize("reply, kind", [
    (ok({"title": "Conflict"}, 409), ProviderError), (httpx.Response(403), CredentialsRejected),
    (lost(), ProviderUnreachable)])
def test_an_answer_that_did_not_go(reply, kind):
    with pytest.raises(ProviderError) as found:
        run(_transport(ScriptedWire(TOKEN, reply)).send_response(PURCHASE["id"], "accepted"))
    assert type(found.value) is kind


# ── la forma della 0.12 ────────────────────────────────────────────────────


@pytest.mark.filterwarnings("ignore::einvoice.errors.SandboxNotApplied")
@pytest.mark.parametrize("given, environment", [
    ({"sandbox": True}, "sandbox"), ({"sandbox": False}, "production"),
    ({"sandbox": False, "base_url": f"{HOSTS['sandbox']}/"}, "sandbox")])
def test_the_form_of_the_past_sends_where_it_signs_in(given, environment):
    wire = ScriptedWire(*SENT)
    transport = get_transport("hub", TransportConfig(
        name="unifiedpost", company_id=SPACE, extra=dict(KEYS), wire=wire, **given))
    assert isinstance(transport, UnifiedpostTransport)
    assert run(transport.transmit(*_recipe())).provider_id == DOCUMENT
    hosts = {urlsplit(str(one.url)).netloc for one in wire.seen}
    assert hosts == {urlsplit(HOSTS[environment]).netloc, "storage.googleapis.com"}


@pytest.mark.filterwarnings("ignore::einvoice.errors.SandboxNotApplied")
def test_the_key_of_the_past_is_a_token():
    """Nella 0.12 la scheda chiedeva solo una chiave, che viaggiava come ``Bearer``."""
    wire = ScriptedWire(*SENT[1:])
    transport = get_transport("hub", TransportConfig(name="unifiedpost", api_key="token", company_id=SPACE, wire=wire))
    assert run(transport.transmit(*_recipe())).provider_id == DOCUMENT
    assert {one.headers.get("authorization") for one in wire.seen} == {"Bearer token", None}


@pytest.mark.filterwarnings("ignore::einvoice.errors.SandboxNotApplied")
def test_the_form_of_the_past_says_what_is_missing_at_the_first_call():
    wire = ScriptedWire()
    transport = get_transport("hub", TransportConfig(name="unifiedpost", extra=dict(KEYS), wire=wire))
    for work in (transport.transmit(*_recipe()), transport.fetch_status(DOCUMENT), transport.list_received()):
        with pytest.raises(ProviderError, match="company_id"):
            run(work)
    assert wire.seen == []


# ── il simulatore ──────────────────────────────────────────────────────────


def _simulated(scenario: Any = "auto") -> tuple[Any, Any]:
    clock = MockClock(datetime(2026, 12, 7, 9, 0, tzinfo=UTC))
    wire = simulated_wire("unifiedpost", scenario=scenario, clock=clock, credentials={**KEYS, "company_id": SPACE})
    return _transport(wire, "simulator"), wire


def _asks(transport: Any, wire: Any) -> Any:
    """Una richiesta scritta a mano, col token di quel trasporto."""
    def answer(method: str, path: str, body: Any = None, **headers: str) -> Any:
        given = {"Authorization": f"Bearer {transport._access._shelf.token.value}", **headers}
        request = httpx.Request(method, f"{HOSTS['production']}{path}", json=body)
        return wire.provider.handle(SimRequest.build(method, str(request.url), given, request.content))
    return answer


def test_the_simulator_refuses_what_is_not_of_the_pages():
    transport, wire = _simulated()
    result = run(transport.transmit(*_recipe()))
    answer, documents = _asks(transport, wire), f"/documents/core/transaction/v2/spaces/{SPACE}/documents"
    sent = wire.log.of("create")[0].request_body
    created = httpx.Response(200, content=sent).json()
    assert answer("POST", documents, created).status == 409, "la chiave c'è già"
    fresh = {**created, "externalKey": "altra"}
    for wrong in ({**fresh, "category": "FATTURA"}, {**fresh, "folder": "VENDITE"}, {**fresh, "externalKey": "x" * 256},
                  {**fresh, "status": {"document": "VALIDATED"}},
                  {**fresh, "connections": [{"id": CUSTOMER, "relationType": "CUSTOMER"}]}):
        assert answer("POST", documents, wrong).status == 400
    assert {answer("POST", documents, fresh, Authorization=given).status for given in ("", "Bearer SIM-altro")} == {401}
    assert answer("GET", documents.replace(SPACE, "altro")).status == 404, "lo spazio è di qualcun altro"
    assert answer("POST", f"/network/core/business/v4/spaces/{SPACE}/network/connections:getOrCreate", {}).status == 422

    core, second = "/documents/core", answer("POST", documents, fresh).json()["id"]
    one = f"spaces/{SPACE}/documents/{second}"
    assert answer("POST", f"{core}/v2/{one}:send").json()["properties"]["code"] == "DOCUMENT_NOT_VALIDATED"
    assert answer("POST", f"{core}/transaction/v1/{one}/representations", {"type": "eu.peppol.bis3"}).status == 400
    assert answer("POST", f"{core}/v1/{one}:validate", {"dryRun": "no"}).status == 400
    assert answer("POST", f"{core}/v1/{one}:validate", {"dryRun": False}).status == 202
    found = answer("GET", f"{core}/transaction/v2/{one}?include=validationData").json()["validationData"]
    results = found["spaceExtensions"]["com.unifiedpost.btx.documents.validators"]["general"]["results"]
    assert set(results) == {"document.field.missing", "document.number.duplicate"}, "manca il file, e il numero è preso"
    assert answer("DELETE", f"{core}/transaction/v2/{one}").status == 204
    assert answer("GET", f"{core}/transaction/v2/{one}").status == 404

    first = f"spaces/{SPACE}/documents/{result.provider_id}"
    assert answer("POST", f"{core}/v2/{first}:send").status == 409, "la consegna è già cominciata"
    assert answer("POST", f"{core}/v2/{first}:send", {"connectorOverride": {
        "name": "fax", "namespace": "com.unifiedpost.btx.connectors"}}).status == 422
    assert answer("DELETE", f"{core}/transaction/v2/{first}").status == 409


def test_the_file_goes_to_its_address_once_and_as_declared():
    transport, wire = _simulated()
    rendered, _invoice = _recipe()
    run(transport.transmit(*_recipe()))
    upload = wire.log.of("upload")[0]
    assert upload.request_headers.get("authorization") is None
    link = httpx.Response(200, content=wire.log.of("representation")[0].response_body).json()["uploadUrl"]

    def put(content: bytes, **headers: str) -> int:
        given = {"Content-Type": "application/xml", **headers}
        return wire.provider.handle(SimRequest.build("PUT", link, given, content)).status

    assert put(rendered.content) == 200
    assert put(rendered.content + b" ") == 400, "«The 'fileSize' must match the size of the file exactly»"
    assert put(rendered.content, **{"Content-Type": "text/xml"}) == 403
    assert put(rendered.content, Authorization="Bearer x") == 400


def test_a_total_that_does_not_add_up_is_refused():
    """Il simulatore rifà i conti sul JSON, e non solo sul file."""
    transport, wire = _simulated()
    rendered, invoice = _recipe()
    net, other = b">200.00</cbc:TaxExclusiveAmount", b">199.00</cbc:TaxExclusiveAmount"
    with pytest.raises(DocumentRejected, match=r"documentTotals.netAmount"):
        run(transport.transmit(replace(rendered, content=rendered.content.replace(net, other)), invoice))
    assert not wire.documents and run(transport.transmit(rendered, invoice)).status == "submitted", "il numero è libero"


def test_a_failed_delivery_is_tried_again():
    transport, wire = _simulated(["not_delivered", "auto"])
    first = run(transport.transmit(*_recipe()))
    assert run(transport.fetch_status(first.provider_id)).status == "not_delivered"
    again = run(transport.resend(*_recipe()))
    assert again.provider_id == first.provider_id and len(wire.documents) == 1
    assert run(transport.fetch_status(first.provider_id)).status == "delivered"


def test_what_arrives_is_read_and_answered():
    transport, wire = _simulated()

    async def everything() -> list[Any]:
        return [document async for document in transport.received()]

    first, *_others = found = run(everything())
    assert len(found) == len(wire.arrivals) and first.invoices()[0].number == first.number
    assert first.raw["metadata"]["documentNumber"] == first.number
    run(transport.send_response(first.provider_id, "disputed", note="Manca un collo"))
    assert wire.arrivals[0].responses == [{"word": "dispute", "reason": "OTHER", "note": "Manca un collo"}]
    path = f"/documents/core/v1/spaces/{SPACE}/documents/{first.provider_id}"
    answer = _asks(transport, wire)
    assert answer("POST", f"{path}:refuse", {"reason": "OTHER"}).status == 400
    assert answer("POST", f"{path}:approve", {"reason": "OTHER"}).status == 400
    assert answer("POST", f"{path}:approve").status == 202


def test_a_trial_needs_nothing():
    transport = transport_for_provider("unifiedpost", environment="simulator")
    document = _recipe()
    result = run(transport.transmit(*document))
    assert result.status == "submitted" and simulator_of(transport).document(result.provider_id)
    assert run(transport.fetch_status(result.provider_id)).status == "delivered"
    assert run(transport.recover(*document)).result.provider_id == result.provider_id
    assert run(transport.check()).ready
    assert get_renderer("ubl").render(document[1]).content == document[0].content
