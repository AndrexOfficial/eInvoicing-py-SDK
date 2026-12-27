"""Banqup (Unifiedpost), contro le pagine di https://docs.btx.banqup.com/docs/, lette il 2026-12-26.

L'ordine delle chiamate, i corpi e le risposte sono quelli delle ricette ``recipes/e-invoicing/generate-ubl`` e
``create-send-sales-invoices``. Dove la ricetta non arriva valgono la pagina dell'operazione, sotto
``einvoicing/einvoicing_core/``, e le guide ``api-guides/e-invoicing/document-validation`` e ``sales-invoice-flow``.
Lo stato, ciò che arriva, le risposte e il simulatore stanno in ``test_adapter_unifiedpost_received.py``.
"""
from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import date
from decimal import Decimal
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest

from einvoice import Address, AllowanceCharge, DocumentType, Invoice, LineItem, Party, Payment, get_renderer
from einvoice.countries import XRECHNUNG_CUSTOMIZATION
from einvoice.errors import (
    CredentialsRejected,
    DocumentRejected,
    OutcomeUnknown,
    ProviderError,
    ProviderUnreachable,
    RateLimited,
    ValidationError,
)
from einvoice.transport import transport_for_provider
from wire_tools import ScriptedWire, lost, ok, sale

HOSTS = {"sandbox": "https://api.cve.btx.eu.banqup.com", "production": "https://api.btx.eu.banqup.com"}
KEYS = {"client_id": "app", "client_secret": "segreto"}

# ── le risposte delle ricette ──────────────────────────────────────────────
SPACE = "l2a801ff-41d8-40c5-9911-035c0cce8b47"
CUSTOMER = "476786b9-348f-4b02-a260-b03ca2468b91"
DOCUMENT = "l3ab7b1e-c9c7-4af3-8cf3-e6dc0ebc0823"
#: L'indirizzo firmato della ricetta, con la firma accorciata.
PLACE = ("https://storage.googleapis.com/gcs-hjctqakd-eu-datastore-dev/penc9c7-4af3-8cf3-e6dc0ebc0823/5007f1ed-cd3a-"
         "41ca-a4a0-be56d7fde73b?X-Goog-Algorithm=GOOG4-RSA-SHA256&X-Goog-Credential=sw-btxdata-a8cd63-dev-eu%40pj-bu-"
         "btxdata-dev-eu.iam.gserviceaccount.com%2F20260901%2Fauto%2Fstorage%2Fgoog4_request&X-Goog-Date=20260901T085159Z"
         "&X-Goog-Expires=3600&X-Goog-SignedHeaders=content-type%3Bhost&X-Goog-Signature=3c92138aa34387023e5dbc22e303c70e")
TOKEN = ok({"access_token": "eyJhbGciOiJSUzI1NiIsInR5cCI6IkpXVCJ9", "token_type": "Bearer"})
KNOWN = ok({"id": CUSTOMER, "type": "BUSINESS", "displayName": "Unifiedpost Group", "connectionStatus": "CREATED"}, 201)
CHECKED = {"status": "COMPLETED", "validationId": "029494d4-1749-48cb-9377-04d857c2d54p"}


def _document(state: str = "AWAITING_VALIDATION", delivery: str = "", **more: Any) -> dict[str, Any]:
    status = {"pay": "UNPAID", "document": state, **({"delivery": delivery} if delivery else {})}
    return {"id": DOCUMENT, "spaceId": SPACE, "folder": "SALES", "status": status, "category": "INVOICE",
            "metadata": {"documentNumber": "ABC250226", "issueDate": "2026-08-01"}, "tags": [],
            "retentionTime": "2029-01-14T17:58:47Z", "readOnly": False, **more}


def _placed(status: str = "AWAITING_UPLOAD", **more: Any) -> dict[str, Any]:
    return {"id": "9007f1ed-cd3a-41ca-a4a0-be56d7fde73b", "documentId": DOCUMENT, "type": "eu.peppol.bis3",
            "filename": "sales_invoice.xml", "contentType": "application/xml", "size": 32184, "metadata": {},
            "status": status, "main": True, "uploadUrl": PLACE, "original": True, **more}


def _checked(state: str = "AWAITING_VALIDATION", **errors: list[str]) -> httpx.Response:
    """Il documento con la convalida: senza errori, o coi codici dati (``__`` sta per il punto)."""
    results = {code.replace("__", "."): {"level": "ERROR", "locations": [
        {"type": "field", "path": path, "parameters": {}} for path in paths]} for code, paths in errors.items()}
    return ok({**_document(state), "validationData": {"validated": not errors and state == "VALIDATED", "spaceExtensions": {
        "com.unifiedpost.btx.documents.validators": {"general": {**CHECKED, **({"results": results} if results else {})}},
        "com.unifiedpost.btx.connectors.validators": {"peppol": CHECKED, "dataExtraction": CHECKED}}}})


CREATED, REPRESENTED, UPLOADED, ACCEPTED = ok(_document(), 201), ok(_placed(), 201), httpx.Response(200), httpx.Response(202)
VALIDATED = _checked("VALIDATED")
#: Le risposte fino al file caricato, fino alla convalida, e tutte.
FILED = (TOKEN, KNOWN, CREATED, REPRESENTED, UPLOADED)
GOOD = (*FILED, ACCEPTED, VALIDATED)
SENT = (*GOOD, ACCEPTED)
#: La forma di un errore, nella pagina di ogni operazione.
REFUSAL = {"status": 400, "error": "BAD_REQUEST", "requestId": "a78150d2-7913-4ea6-933f-286cadac6745",
           "timestamp": "2018-08-27 12:34:50+00:00", "type": "about:blank", "title": "Bad Request",
           "detail": "Bad Request message details."}
TAKEN = ok({**REFUSAL, "status": 409, "title": "Conflict"}, 409)


def _transport(wire: ScriptedWire, environment: str = "sandbox", **given: Any) -> Any:
    return transport_for_provider("unifiedpost", wire=wire, environment=environment,
                                  **{**KEYS, "company_id": SPACE, **given})


def _recipe(**changes: Any) -> tuple[Any, Any]:
    """La vendita della ricetta: 250 € scontati di 50, con l'IVA al 20%."""
    invoice = replace(Invoice(
        number="ABC250226", date=date(2026, 8, 1), currency="EUR",
        seller=Party(name="BamBam", vat_number="0479909676", country_code="BE",
                     address=Address("12 Bloemen", "1000", "Brussels", country="BE")),
        buyer=Party(name="Unifiedpost Group", vat_number="0400282475", country_code="BE",
                    address=Address("Nitzsche Lodge", "3110", "Fernandahaven", country="BE")),
        lines=[LineItem("Coffee beans", Decimal(1), Decimal(250), Decimal(20), unit_of_measure="EA",
                        article_code="SERV-001", discounts=[AllowanceCharge(Decimal(50))])],
        payments=[Payment(due_date=date(2026, 9, 1))]), **changes)
    return get_renderer("ubl").render(invoice), invoice


def run(work: Any) -> Any:
    return asyncio.run(work)


def _send(wire: ScriptedWire, document: tuple[Any, Any] | None = None, **given: Any) -> Any:
    return run(_transport(wire, **given).transmit(*(document or _recipe())))


# ── l'invio ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("environment", ["sandbox", "production"])
def test_the_calls_of_the_recipe(environment):
    rendered, invoice = _recipe()
    wire = ScriptedWire(*SENT)
    result = run(_transport(wire, environment).transmit(rendered, invoice))
    base, space = HOSTS[environment], f"spaces/{SPACE}"
    document = f"{space}/documents/{DOCUMENT}"
    assert [(one.method, str(one.url)) for one in wire.seen] == [
        ("POST", f"{base}/oauth2/client_credential/gettoken"),
        ("POST", f"{base}/network/core/business/v4/{space}/network/connections:getOrCreate"),
        ("POST", f"{base}/documents/core/transaction/v2/{space}/documents"),
        ("POST", f"{base}/documents/core/transaction/v1/{document}/representations"),
        ("PUT", PLACE),
        ("POST", f"{base}/documents/core/v1/{document}:validate"),
        ("GET", f"{base}/documents/core/transaction/v2/{document}?include=validationData"),
        ("POST", f"{base}/documents/core/v2/{document}:send")]
    signing, _customer, _created, _place, upload, _validate, _read, send = wire.seen
    assert {name: value for name, (value,) in parse_qs(signing.content.decode()).items()} == {
        "grant_type": "client_credentials", **KEYS}
    assert wire.body(3) == {"type": "eu.peppol.bis3", "filename": rendered.filename, "contentType": "application/xml",
                            "fileSize": len(rendered.content), "main": True, "original": True}
    assert upload.content == rendered.content and upload.headers["content-type"] == "application/xml"
    assert "authorization" not in upload.headers, "l'indirizzo firmato è di un altro servizio"
    assert all(one.headers["authorization"] == "Bearer eyJhbGciOiJSUzI1NiIsInR5cCI6IkpXVCJ9"
               for one in (*wire.seen[1:4], *wire.seen[5:]))
    assert wire.body(5) == {"dryRun": False}
    assert wire.body(7) == {"connectorOverride": {"name": "peppol", "namespace": "com.unifiedpost.btx.connectors"}}
    assert send.headers["content-type"] == "application/json"
    assert (result.status, result.provider_id, result.environment) == ("submitted", DOCUMENT, environment)


def test_the_customer_and_the_document_come_from_the_file():
    """I totali, l'IVA e la riga sono quelli dell'esempio «Create document with JSON»."""
    wire = ScriptedWire(*SENT)
    _send(wire)
    known = {"be:vat": "BE0400282475", "global:participantId": "9925:BE0400282475"}
    where = {"streetName": "Nitzsche Lodge", "townName": "Fernandahaven", "postCode": "3110", "country": "BE"}
    assert wire.body(1) == {
        "type": "BUSINESS", "relationTypes": ["CUSTOMER"], "legalName": "Unifiedpost Group",
        "tradeName": "Unifiedpost Group", "globalIdentifiers": known, "addresses": {"main": where}, "tags": [],
        "metadata": {}}
    sent = wire.body(2)
    key, head, (line,) = sent.pop("externalKey"), sent.pop("metadata"), sent.pop("lines")
    assert 0 < len(key) <= 255 and sent == {
        "category": "INVOICE", "folder": "SALES", "status": {"pay": "UNPAID", "document": "AWAITING_VALIDATION"},
        "connections": [{"id": CUSTOMER, "relationType": "CUSTOMER"}]}
    schemas = "https://btx.unifiedpost.com/btx/datastore/document"
    assert head == {
        "$schema": f"{schemas}/document_metadata/v1/document-metadata-schema.json", "documentNumber": "ABC250226",
        "issueDate": "2026-08-01", "dueDate": "2026-09-01", "invoiceType": "380", "currencyCode": "EUR",
        "buyerReference": "ABC250226",
        "supplier": {"legalName": "BamBam", "tradeName": "BamBam",
                     "address": {"streetName": "12 Bloemen", "townName": "Brussels", "postCode": "1000", "country": "BE"},
                     "globalIdentifiers": {"be:vat": "BE0479909676", "global:participantId": "9925:BE0479909676"}},
        "customer": {"legalName": "Unifiedpost Group", "tradeName": "Unifiedpost Group", "address": where,
                     "globalIdentifiers": known},
        "paymentMeans": [{"code": "30", "paymentReference": {"value": "ABC250226", "type": "UNSTRUCTURED"}}],
        "documentTotals": {"linesNetAmount": "200.00", "netAmount": "200.00", "vatAmount": "40.00",
                           "grossAmount": "240.00", "payableAmount": "240.00"},
        "vatDetails": [{"netAmount": "200.00", "vatAmount": "40.00", "vatPercentage": "20.00", "vatCategory": "S"}]}
    assert line.pop("metadata")["allowances"][0]["netAmount"] == "50.00"
    assert line == {
        "$schema": f"{schemas}/document_line/v1/document-line-schema.json", "quantity": "1.00", "unit": "EA",
        "netAmount": "200.00", "currency": "EUR", "vatDetails": {"vatCategory": "S", "vatPercentage": "20.00"},
        "pricing": {"itemNetPrice": "250.00", "itemPriceQuantity": "1"},
        "productIdentifiers": {"itemId": "SERV-001", "itemName": "Coffee beans"}}


def test_a_credit_note_has_its_category_and_the_same_signs():
    """Gli importi dello schema non hanno il segno meno."""
    wire = ScriptedWire(*SENT)
    _send(wire, _recipe(document_type=DocumentType.CREDIT_NOTE))
    sent = wire.body(2)
    assert (sent["category"], sent["metadata"]["invoiceType"]) == ("CREDIT_NOTE", "381")
    assert sent["metadata"]["documentTotals"]["payableAmount"] == "240.00" and sent["lines"][0]["quantity"] == "1.00"


def test_the_same_file_has_the_same_key():
    wire = ScriptedWire(*SENT, *SENT[1:], *SENT[1:])
    transport = _transport(wire)
    for number in ("1", "1", "2"):
        run(transport.transmit(*_recipe(number=number)))
    first, again, other = (wire.body(index)["externalKey"] for index in (2, 9, 16))
    assert first == again != other


@pytest.mark.parametrize("connector, sent", [
    ("", None), ("com.unifiedpost.btx.connectors:email",
                 {"connectorOverride": {"name": "email", "namespace": "com.unifiedpost.btx.connectors"}})])
def test_the_channel_can_be_another_one(connector, sent):
    """Senza canale il corpo manca, e sceglie Banqup: «an absent body […] the first viable connector»."""
    wire = ScriptedWire(*SENT)
    _send(wire, extra={"connector": connector})
    assert (wire.body(7) if wire.seen[7].content else None) == sent


@pytest.mark.parametrize("change, told", [
    ({"lines": [LineItem("Coffee beans", 2, 100, 20), LineItem("Reso", 1, -10, 20)]}, "nella riga 2"),
    ({"rounding": Decimal("-0.02")}, "nell'arrotondamento")])
def test_a_negative_value_is_refused_before_calling(change, told):
    wire = ScriptedWire()
    with pytest.raises(ValidationError, match=told):
        _send(wire, _recipe(**change))
    assert wire.seen == []


@pytest.mark.parametrize("name, options, told", [
    ("ubl", {"customization": XRECHNUNG_CUSTOMIZATION}, "un profilo nazionale"), ("fatturapa", {}, "UBL")])
def test_a_file_of_another_format_is_refused_before_calling(name, options, told):
    """La ricetta nomina solo ``eu.peppol.bis3``."""
    wire = ScriptedWire()
    with pytest.raises(ValidationError, match=told):
        _send(wire, sale(renderer=name, **options))
    assert wire.seen == []


# ── ciò che non è partito, e ciò che forse è partito ───────────────────────


@pytest.mark.parametrize("replies, kind, told", [
    ([lost()], ProviderUnreachable, ""),
    ([ok({"error": "invalid_client"}, 401)], CredentialsRejected, ""),
    ([TOKEN, lost()], ProviderUnreachable, ""),
    ([TOKEN, ok({"title": "Unprocessable Entity"}, 422)], ProviderError, "Unprocessable Entity"),
    ([TOKEN, ok({"type": "BUSINESS"}, 201)], ProviderError, "identificativo del cliente"),
    ([TOKEN, KNOWN, lost()], ProviderUnreachable, ""),
    ([TOKEN, KNOWN, httpx.Response(500)], ProviderError, "HTTP 500"),
    ([TOKEN, KNOWN, ok({"folder": "SALES"}, 201)], ProviderError, "identificativo del documento"),
    ([TOKEN, KNOWN, httpx.Response(200, text="<html></html>")], ProviderError, "identificativo del documento"),
    ([TOKEN, KNOWN, ok(REFUSAL, 400), ok({"documents": []})], DocumentRejected, "Bad Request message details"),
    ([TOKEN, KNOWN, ok(REFUSAL, 400), httpx.Response(503), httpx.Response(503), httpx.Response(503)],
     ProviderUnreachable, "HTTP 503")])
def test_a_document_that_was_not_created(replies, kind, told):
    wire = ScriptedWire(*replies)
    with pytest.raises(ProviderError) as found:
        _send(wire)
    assert type(found.value) is kind and told in str(found.value) and wire.replies == []
    assert "document_id" not in found.value.raw


@pytest.mark.parametrize("replies, kind, told", [
    ([lost()], ProviderUnreachable, ""), ([ok(REFUSAL, 400)], ProviderError, "Bad Request message details"),
    ([ok(_placed(uploadUrl=None), 201)], ProviderError, "indirizzo https"),
    ([ok(_placed(uploadUrl="http://storage.example/x"), 201)], ProviderError, "indirizzo https"),
    ([REPRESENTED, lost()], ProviderUnreachable, "nessuna risposta"),
    ([REPRESENTED, httpx.Response(403, text="SignatureDoesNotMatch")], ProviderError, "HTTP 403"),
    ([REPRESENTED, httpx.Response(503)], ProviderUnreachable, "HTTP 503"),
    ([REPRESENTED, UPLOADED, lost()], ProviderUnreachable, ""),
    ([REPRESENTED, UPLOADED, ACCEPTED, lost(), lost(), lost()], ProviderUnreachable, ""),
    ([REPRESENTED, UPLOADED, ACCEPTED, VALIDATED, lost(httpx.ConnectError)], ProviderUnreachable, ""),
    ([REPRESENTED, UPLOADED, ACCEPTED, VALIDATED, ok({}, 429, Retry_After="7")], RateLimited, "7 s"),
    ([REPRESENTED, UPLOADED, ACCEPTED, VALIDATED, httpx.Response(403)], CredentialsRejected, "")])
def test_a_document_that_stays_there_without_leaving(replies, kind, told):
    """Il documento c'è già: l'errore ne porta l'identificativo."""
    wire = ScriptedWire(TOKEN, KNOWN, CREATED, *replies)
    with pytest.raises(ProviderError) as found:
        _send(wire)
    assert type(found.value) is kind and told in str(found.value) and wire.replies == []
    assert found.value.raw["document_id"] == DOCUMENT
    assert "X-Goog" not in f"{found.value} {found.value.raw}", "chi conosce quell'indirizzo ci può scrivere"


@pytest.mark.parametrize("reply", [
    lost(), httpx.Response(500), httpx.Response(502), httpx.Response(200, text="<html><body>Onderhoud</body></html>")])
def test_a_document_that_may_have_left(reply):
    wire = ScriptedWire(*GOOD, reply)
    with pytest.raises(OutcomeUnknown) as found:
        _send(wire)
    assert found.value.raw["document_id"] == DOCUMENT and len(wire.seen) == 8, "un invio non si ripete da solo"


def test_a_token_that_ended_is_asked_again():
    """«Request a new token when you receive a 401»: il documento già creato resta quello."""
    wire = ScriptedWire(*FILED, httpx.Response(401), ok({"access_token": "nuovo"}), ACCEPTED, VALIDATED, ACCEPTED)
    assert _send(wire).provider_id == DOCUMENT
    assert [one.headers.get("authorization") for one in wire.seen[7:]] == ["Bearer nuovo"] * 3


# ── la convalida ───────────────────────────────────────────────────────────


def test_a_validation_in_the_queue_is_waited_for(no_waiting):
    """«202 Accepted […] does not confirm that the document was validated»."""
    wire = ScriptedWire(*FILED, ACCEPTED, _checked(), _checked("VALIDATING"), VALIDATED, ACCEPTED)
    assert _send(wire).status == "submitted" and no_waiting == [1, 2]


def test_a_validation_that_does_not_end_sends_nothing(no_waiting):
    wire = ScriptedWire(*FILED, ACCEPTED, *[_checked("VALIDATING")] * 5)
    with pytest.raises(ProviderUnreachable, match="non è finita in 15 secondi") as found:
        _send(wire)
    assert sum(no_waiting) == 15 and found.value.raw["document_id"] == DOCUMENT


@pytest.mark.parametrize("answer, told, errors", [
    (_checked(document__field__invalid=["documentTotals.netAmount", "lines.0.netAmount"]),
     r"un dato non è valido \(documentTotals.netAmount, lines.0.netAmount\) \[document.field.invalid\]",
     {"document.field.invalid": ["documentTotals.netAmount", "lines.0.netAmount"]}),
    (_checked(document__number__duplicate=[]), "c'è già un documento con questo numero", {"document.number.duplicate": []}),
    (_checked(document__sequence__duplicate=["documentNumber"]), r"document.sequence.duplicate \(documentNumber\)",
     {"document.sequence.duplicate": ["documentNumber"]}),
    (_checked(document__connection=["customer"], document__semanticError=["BR-CO-25"]),
     r"una regola di Peppol non è rispettata \(BR-CO-25\)",
     {"document.connection": ["customer"], "document.semanticError": ["BR-CO-25"]}),
    (_checked("INVALID"), "INVALID", {"INVALID": []})])
def test_a_document_the_validation_refuses_is_removed(answer, told, errors):
    """Resterebbe a occupare il numero: «No other document with the same number and year»."""
    wire = ScriptedWire(*FILED, ACCEPTED, answer, httpx.Response(204))
    with pytest.raises(DocumentRejected, match=told) as found:
        _send(wire)
    assert found.value.raw["errors"] == errors
    assert (wire.seen[-1].method, str(wire.seen[-1].url)) == (
        "DELETE", f"{HOSTS['sandbox']}/documents/core/transaction/v2/spaces/{SPACE}/documents/{DOCUMENT}")


@pytest.mark.parametrize("told", [
    None, [], "x", {"v": 5}, {"v": {"general": "x"}}, {"v": {"general": {"results": [1]}}},
    {"v": {"general": {"results": {"a.b": 5}}}}])
def test_errors_in_another_form_do_not_hide_the_refusal(told):
    answer = ok({**_document("INVALID"), "validationData": {"spaceExtensions": told}})
    with pytest.raises(DocumentRejected) as found:
        _send(ScriptedWire(*FILED, ACCEPTED, answer, httpx.Response(204)))
    assert found.value.raw["errors"] == {"INVALID": []}


@pytest.mark.parametrize("reply", [httpx.Response(409), lost()])
def test_a_refused_document_that_stays_there_is_told(reply):
    wire = ScriptedWire(*FILED, ACCEPTED, _checked(document__field__missing=["dueDate"]), reply)
    result = _send(wire)
    assert (result.status, result.provider_id, result.resumable) == ("rejected", DOCUMENT, False)
    assert DOCUMENT in result.message and "dal pannello" in result.message
    assert result.raw["errors"] == {"document.field.missing": ["dueDate"]}


@pytest.mark.parametrize("code", ["document__connection", "document__connection__delivery__channel__missing"])
def test_an_error_of_the_customer_leaves_the_document(code):
    """La fattura può andare bene com'è: si sistema l'anagrafica e si riprende."""
    result = _send(ScriptedWire(*FILED, ACCEPTED, _checked(**{code: []})))
    assert (result.status, result.provider_id, result.resumable) == ("error", DOCUMENT, True)
    assert "Sistemarlo nell'anagrafica" in result.message


def test_a_warning_of_the_validation_stops_nothing():
    """«Does not block processing»."""
    warned = {**CHECKED, "results": {"document.connection.selfBilling.mandate.missing": {"level": "WARNING"}}}
    answer = ok({**_document("VALIDATED"), "validationData": {"spaceExtensions": {"x.validators": {"general": warned}}}})
    assert _send(ScriptedWire(*FILED, ACCEPTED, answer, ACCEPTED)).status == "submitted"


# ── la consegna ────────────────────────────────────────────────────────────


def test_a_channel_that_cannot_deliver_is_told():
    """«422 The connectorOverride names a connector that […] cannot deliver this document. Nothing is changed»."""
    result = _send(ScriptedWire(*GOOD, ok({"title": "Unprocessable Entity"}, 422)))
    assert (result.status, result.provider_id, result.resumable) == ("error", DOCUMENT, True)
    assert "Il canale scelto (peppol) non può consegnarla" in result.message


@pytest.mark.parametrize("state, status, resumable", [
    (_document("VALIDATED", "SENDING"), "submitted", False), (_document("VALIDATED", "SENT"), "submitted", False),
    (_document("VALIDATED"), "error", True), (_document("VALIDATED", "DELIVERY_FAILED"), "error", True)])
def test_a_conflict_on_the_delivery(state, status, resumable):
    """«A document whose delivery status is sending, sent or received is refused with 409 as well»."""
    problem = ok({"title": "Conflict", "detail": "x", "properties": {"code": "VALIDATION_IN_PROGRESS"}}, 409)
    result = _send(ScriptedWire(*GOOD, problem, ok(state)))
    assert (result.status, result.resumable, result.provider_id) == (status, resumable, DOCUMENT)
    assert ("VALIDATION_IN_PROGRESS" in (result.message or "")) is resumable


# ── lo stesso file un'altra volta ──────────────────────────────────────────


def _key(document: tuple[Any, Any]) -> str:
    return _transport(ScriptedWire())._idempotency_key(document[0])


def _listed(*documents: dict[str, Any]) -> httpx.Response:
    return ok({"documents": list(documents), "currentPage": 0, "pageSize": 200})


@pytest.mark.parametrize("status", [400, 409, 422])
@pytest.mark.parametrize("files, left", [
    ([], [REPRESENTED, UPLOADED]), ([_placed()], [UPLOADED]), ([_placed("PROCESSED")], []),
    ([_placed("VIRUS_ERROR")], [REPRESENTED, UPLOADED]),
    ([_placed("PROCESSED", type="com.unifiedpost.btx.pdf:invoice:1.0", original=False)], [REPRESENTED, UPLOADED])])
def test_a_repeated_document_starts_again_from_where_it_was(status, files, left):
    """Quale stato dia una chiave già usata non è pubblicato: il documento si cerca."""
    document = _recipe()
    again = _document(externalKey=_key(document))
    wire = ScriptedWire(TOKEN, KNOWN, ok(REFUSAL, status), _listed(_document(externalKey="altra"), again),
                        ok({"document_representations": files}), *left, ACCEPTED, VALIDATED, ACCEPTED)
    result = _send(wire, document)
    assert (result.status, result.provider_id, wire.replies) == ("submitted", DOCUMENT, [])
    asked = wire.seen[3].url
    assert asked.path.endswith(f"/v2/spaces/{SPACE}/documents") and dict(asked.params) == {
        "folder": "SALES", "documentNumber[istart]": "ABC250226", "issueDate[eq]": "2026-08-01", "page": "0",
        "pageSize": "200"}


@pytest.mark.parametrize("word, status", [
    ("SENDING", "submitted"), ("READY_TO_SEND", "submitted"), ("SENT", "submitted"), ("RECEIVED", "submitted"),
    ("DELIVERY_REJECTED", "rejected")])
def test_a_document_that_has_already_left_is_not_sent_again(word, status):
    document = _recipe()
    wire = ScriptedWire(TOKEN, KNOWN, TAKEN, _listed(_document("VALIDATED", word, externalKey=_key(document))))
    result = _send(wire, document)
    assert (result.status, result.provider_id, result.resumable) == (status, DOCUMENT, False)


def test_a_refused_document_of_before_is_not_removed():
    """Non è nato con questa chiamata: chi l'ha creato può averne bisogno."""
    document = _recipe()
    wire = ScriptedWire(TOKEN, KNOWN, TAKEN, _listed(_document(externalKey=_key(document))),
                        ok({"document_representations": [_placed("PROCESSED")]}), ACCEPTED,
                        _checked(document__field__missing=["dueDate"]))
    assert _send(wire, document).status == "rejected" and "DELETE" not in {one.method for one in wire.seen}


# ── un invio dall'esito sconosciuto ────────────────────────────────────────


@pytest.mark.parametrize("found, state, safe", [
    ([], "not_received", True), ([{"externalKey": "altra"}], "not_received", True), ([{}], "unknown", True),
    ([{"delivery": "SENDING"}], "received", False), ([{"delivery": "DELIVERY_FAILED"}], "received", False)])
def test_a_lost_document_is_looked_for(found, state, safe):
    document = _recipe()
    listed = [_document("VALIDATED", one.get("delivery", ""), externalKey=one.get("externalKey") or _key(document))
              for one in found]
    answer = run(_transport(ScriptedWire(TOKEN, _listed(*listed))).recover(*document))
    assert (answer.state, answer.safe_to_resend) == (state, safe)
    if state == "received":
        assert answer.result.provider_id == DOCUMENT


def test_the_search_goes_on_until_a_short_page():
    """Il filtro sul numero è un prefisso, e la chiave non ha un filtro suo."""
    document = _recipe()
    full, others = _listed(*[_document(externalKey="altra")] * 200), ScriptedWire(TOKEN)
    wire = ScriptedWire(TOKEN, full, _listed(_document("VALIDATED", "SENT", externalKey=_key(document))))
    assert run(_transport(wire).recover(*document)).state == "received" and wire.seen[2].url.params["page"] == "1"
    others.routes = {f"GET /spaces/{SPACE}/documents": full}
    with pytest.raises(ProviderError, match="più di 2000"):
        run(_transport(others).recover(*document))


@pytest.mark.parametrize("reply", [httpx.Response(200, text="<html></html>"), ok({"currentPage": 0}), ok(REFUSAL, 400)])
def test_a_search_that_does_not_answer_is_not_a_no(reply):
    with pytest.raises(ProviderError):
        run(_transport(ScriptedWire(TOKEN, reply)).recover(*_recipe()))


def test_a_delivery_that_failed_is_tried_again_with_the_same_document():
    """«The document can be sent again»."""
    document = _recipe()
    failed = _document("VALIDATED", "DELIVERY_FAILED", externalKey=_key(document))
    wire = ScriptedWire(TOKEN, _listed(failed), KNOWN, TAKEN, _listed(failed),
                        ok({"document_representations": [_placed("PROCESSED")]}), ACCEPTED, VALIDATED, ACCEPTED)
    result = run(_transport(wire).resend(*document))
    assert (result.status, result.provider_id) == ("submitted", DOCUMENT) and wire.calls[-1].endswith(":send")
    arrived = _document("VALIDATED", "SENT", externalKey=_key(document))
    wire = ScriptedWire(TOKEN, _listed(arrived))
    assert run(_transport(wire).resend(*document)).provider_id == DOCUMENT and len(wire.seen) == 2
