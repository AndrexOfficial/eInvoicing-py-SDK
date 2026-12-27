"""Sovos: gli esiti di ogni paese, gli avvisi, le prove, le fatture ricevute, e il giro intero col simulatore.

Le pagine, lette il 2026-12-26, sotto https://docs.sovos.com/en/e-invoicing/: in
``compliance-network-implementation-guide`` ``germany/{send,receive}-invoices``, ``france/{send,retrieve}-invoices`` e
``france-application-response-and-status-codes``, ``italy/{send,retrieve}-invoices``, ``italy-specific-codes`` e
``lifecycles-and-use-cases``, ``response-handling/check-notifications``; in ``indirect-tax-api``
``using-webhooks-for-event-notifications``. Gli esempi copiati di lì hanno la pagina accanto.
"""
from __future__ import annotations

import base64
import json
from datetime import UTC, datetime, timedelta
from typing import Any
from xml.sax.saxutils import escape, quoteattr

import httpx
import pytest
from test_adapter_sovos import DOCUMENT, GERMAN, LIVE, NOW, SALES, _listed, _sovos, refused, run

from einvoice.enums import NotificationType
from einvoice.errors import DocumentRejected, NotSupported, OutcomeUnknown, ProviderError
from einvoice.mock import MockClock
from einvoice.simulator import simulated_wire
from einvoice.transport import transport_for_provider
from wire_tools import ScriptedWire, ok

_SCHEMA = "urn:oasis:names:specification:ubl:schema:xsd:"
CLOUD, GOVERNMENT, CHECKS = "SCICloudStatusCode", "SCIGovtStatusCode", "SCIInternalValidationStatusCode"
FILES = "https://einvoicing-api.sovos.com/download/api/v1/download"
XML, OTHER_XML = b"<FatturaElettronica/>", b"<Invoice/>"


# ── le risposte di Sovos ───────────────────────────────────────────────────


def answered(response: str, *blocks: tuple[str, ...], files: Any = (), sdi_id: str = "") -> bytes:
    """Una ApplicationResponse: i blocchi sono elenco, codice, spiegazione e dettaglio; di un file ``schemeID``,
    ``name`` e l'indirizzo, o il contenuto."""
    told = "".join(
        f'<cac:Status><cbc:StatusReasonCode listID="{listed}">{code}</cbc:StatusReasonCode>'
        f"<cbc:StatusReason>{escape(reason)}</cbc:StatusReason>{f'<cbc:Text>{escape(text[0])}</cbc:Text>' if text else ''}"
        "</cac:Status>" for listed, code, reason, *text in blocks)
    attached = "".join(
        f"<cac:DocumentReference><cbc:DocumentTypeCode name={quoteattr(name)}>{kind}</cbc:DocumentTypeCode>"
        f"<cac:Attachment>{_placed(kind, place)}</cac:Attachment></cac:DocumentReference>"
        for kind, name, place in files)
    extension = ("<ext:UBLExtensions><ext:UBLExtension><ext:ExtensionContent><ad:AdditionalData><ad:HeaderFields>"
                 f'<ad:Field name="SdiId">{sdi_id}</ad:Field></ad:HeaderFields></ad:AdditionalData>'
                 "</ext:ExtensionContent></ext:UBLExtension></ext:UBLExtensions>") if sdi_id else ""
    return (f'<ApplicationResponse xmlns="{_SCHEMA}ApplicationResponse-2" '
            f'xmlns:cac="{_SCHEMA}CommonAggregateComponents-2" xmlns:cbc="{_SCHEMA}CommonBasicComponents-2" '
            f'xmlns:ext="{_SCHEMA}CommonExtensionComponents-2" xmlns:ad="http://www.sovos.com/namespaces/additionalData">'
            f'{extension}<cac:DocumentResponse><cac:Response><cbc:ResponseCode listID="SCIResponseCode">{response}'
            f"</cbc:ResponseCode>{told}</cac:Response>{attached}</cac:DocumentResponse></ApplicationResponse>").encode()


def _placed(kind: str, place: str | bytes) -> str:
    if isinstance(place, bytes):
        return ('<cbc:EmbeddedDocumentBinaryObject mimeCode="application/xml">'
                f"{base64.b64encode(place).decode()}</cbc:EmbeddedDocumentBinaryObject>")
    return f'<cac:ExternalReference><cbc:URI schemeID="{kind}">{escape(place)}</cbc:URI></cac:ExternalReference>'


def notice(code: str, response: str = "AP", content: bytes | None = None, *, at: Any = 1798280000, key: Any = "n-1",
           arrived: bool = False, link: str = "", **metadata: Any) -> dict[str, Any]:
    """Una notifica, coi campi di italy/retrieve-invoices."""
    return {"notificationId": key, "correlationId": "49a75544", "appPrefix": "DLT", "createdDate": at,
            "metadata": {"documentId": DOCUMENT, "erpDocumentId": "2026-0001", "erpSystemId": "DefaultSystemERP",
                         "processType": "1" if arrived else "0", "taxId": "1", "sciCloudStatusCode": code,
                         "sciResponseCode": response, "sciStatusAction": "NOA", **metadata},
            **({"content": base64.b64encode(content).decode()} if content else {}),
            **({"contentUrl": link} if link else {})}


def _status(country: str, *notices: dict[str, Any]) -> Any:
    transport, wire = _sovos(_listed(*notices), country=country)
    told = run(transport.fetch_status(DOCUMENT))
    asked = wire.seen[1]
    assert (asked.method, str(asked.url)) == (
        "GET", f"{LIVE}/v1/documents/{country}/{DOCUMENT}/notifications?includeAcknowledged=true")
    return told


# ── gli esiti ──────────────────────────────────────────────────────────────

#: italy/italy-specific-codes, «The following example shows a rejection payload».
SCARTO = answered(
    "RE", (CLOUD, "400", "Rejected by the tax authority"), (GOVERNMENT, "NotificaScarto", "Notifica di scarto"),
    (GOVERNMENT, "00404", "Fattura duplicata : Fattura duplicata numero 1 del 01/04/2026, posizione nel lotto 1",
     'Verificare che il campo Numero dei "DatiGeneraliDocumento" sia unico per cedente/prestatore, tipo documento e anno'))
#: italy/send-invoices, «Handle Sovos-side errors (status code 401)».
UNREADABLE = answered("RE", (CLOUD, "401", "document.error"), (
    CHECKS, "DocumentDataInvalid", "FatturaPA document could not be parsed: unexpected element 'DatiTrasmissione'"))
#: france/send-invoices: «invoice rejected by tax authority», «Déposée carries a NON_TRANSMISE reason code» e
#: «Validation errors».
TAX_REFUSAL = answered("RE", (CLOUD, "400", "Rejected by the tax authority or the counterparty"),
                       (GOVERNMENT, "REJ_UNI", "G1.45 - BT-1, BT-2, BT-30 - Invoice uniqueness check failed"),
                       ("SCIStatusAction", "NIN", "New invoice needed"))
NOT_SENT = answered("AB", (CLOUD, "102", "Document validated successfully"), ("SCIGovStatusCode", "200", "Déposée"),
                    ("SCIMarketValidation", "NON_TRANSMISE", "Le destinataire n'a pas de plateforme agréée active."))
INVALID = answered("RE", (CLOUD, "401", "Error processing document"),
                   (CHECKS, "401", "BR-FR-11: Buyer SIREN not found in PPF Annuaire [BT-47]"))


@pytest.mark.parametrize(("country", "code", "content", "status", "word", "said"), [
    ("IT", "400", SCARTO, "rejected", "IT-NotificaScarto", "[00404] Fattura duplicata : Fattura duplicata numero 1 del "
     "01/04/2026, posizione nel lotto 1 (Verificare che il campo Numero dei \"DatiGeneraliDocumento\" sia unico per "
     "cedente/prestatore, tipo documento e anno)"),
    ("IT", "401", UNREADABLE, "rejected", "IT-401",
     "[DocumentDataInvalid] FatturaPA document could not be parsed: unexpected element 'DatiTrasmissione'"),
    ("FR", "102", NOT_SENT, "not_delivered", "FR-102/NON_TRANSMISE",
     "[200] Déposée; [NON_TRANSMISE] Le destinataire n'a pas de plateforme agréée active."),
    ("FR", "401", INVALID, "rejected", "FR-401", "[401] BR-FR-11: Buyer SIREN not found in PPF Annuaire [BT-47]"),
    ("FR", "400", TAX_REFUSAL, "pending", "FR-400/REJ",
     "[REJ_UNI] G1.45 - BT-1, BT-2, BT-30 - Invoice uniqueness check failed")])
def test_the_published_samples(country, code, content, status, word, said):
    told = _status(country, notice(code, "AB" if code == "102" else "RE", content))
    assert (told.status, told.sdi_status, told.message) == (status, word, said)
    assert "content" not in told.raw["notifications"][0]


@pytest.mark.parametrize(("country", "code", "response", "government", "status"), [
    # germany/send-invoices, «Track the document»
    ("DE", "102", "AB", None, "pending"), ("DE", "204", "IP", None, "delivered"), ("DE", "401", "RE", None, "rejected"),
    ("DE", "241", "AB", None, "delivered"), ("DE", "506", "RE", None, "not_delivered"),
    # france-application-response-and-status-codes
    ("FR", "102", "AB", "200", "pending"), ("FR", "204", "AB", "201", "pending"), ("FR", "214", "AB", "202", "pending"),
    ("FR", "215", "AP", "203", "delivered"), ("FR", "216", "AB", "204", "delivered"),
    ("FR", "203", "AP", "205", "accepted"), ("FR", "217", "CA", "206", "accepted"),
    ("FR", "218", "UQ", "207", "delivered"), ("FR", "219", "UQ", "208", "delivered"),
    ("FR", "405", "RE", "210", "rejected"), ("FR", "213", "AP", "211", "accepted"),
    ("FR", "220", "AP", "212", "accepted"), ("FR", "409", "RE", "221", "rejected"),
    # italy/lifecycles-and-use-cases
    ("IT", "209", "AP", "RicevutaConsegna", "delivered"),
    ("IT", "209", "AP", "AttestazioneTrasmissioneFattura", "not_delivered"),
    ("IT", "400", "RE", "NotificaScarto", "rejected"), ("IT", "209", "AP", "NotificaEsito", "accepted"),
    ("IT", "405", "RE", "NotificaEsito", "rejected"), ("IT", "203", "AP", "NotificaDecorrenzaTermini", "accepted"),
    ("IT", "203", "AP", None, "pending"), ("IT", "500", "IP", None, "pending"), ("IT", "503", "RE", None, "error")])
def test_every_documented_code(country, code, response, government, status):
    assert _status(country, notice(code, response, sciGovtStatusCode=government)).status == status


def test_the_number_of_sdi():
    """``/ad:HeaderFields/ad:Field[@name='SdiId']``, di italy-specific-codes."""
    content = answered("AP", (CLOUD, "209", "Workflow completed"), (GOVERNMENT, "RicevutaConsegna", "Consegnata"),
                       sdi_id="278754")
    told = _status("IT", notice("105", "IP", key="a"), notice("209", content=content, at=1798290000, key="b"))
    assert (told.status, told.sdi_id, told.sdi_status) == ("delivered", "278754", "IT-RicevutaConsegna")


@pytest.mark.parametrize(("country", "notices", "status"), [
    # Il giro di lavoro finito non dice com'è andata: il 209 arriva anche dopo uno scarto.
    ("IT", [notice("400", "RE", SCARTO, at=1), notice("209", at=2)], "rejected"),
    ("IT", [notice("209", at=2)], "unknown"),
    # Un errore di rete dopo una consegna non la cancella.
    ("IT", [notice("209", sciGovtStatusCode="RicevutaConsegna", at=1), notice("500", "IP", at=2)], "delivered"),
    ("FR", [notice("102", "AB", at=1), notice("204", "AB", at=2), notice("409", "RE", at=3)], "rejected"),
    # «createdDate» arriva in secondi, in millisecondi, o come testo: vale lui, e non l'ordine dell'elenco.
    ("FR", [notice("203", at=1798290000), notice("218", "UQ", at="1798280000000")], "accepted"),
    ("FR", [notice("218", "UQ", at=1798290000000), notice("203", at=1798280000)], "delivered"),
    ("FR", [notice("215", at=1), notice("405", "RE", at=2), notice("213", at=3)], "rejected"),
    # Un'altra notifica nell'elenco parla di un documento arrivato.
    ("DE", [notice("102", "AB", at=1), notice("215", at=2, arrived=True)], "pending")])
def test_which_notification_decides(country, notices, status):
    assert _status(country, *notices).status == status


def test_the_tax_copy_refused_after_the_delivery():
    """«The invoice reached the buyer (215), but the PPF rejected the regulatory data extract»."""
    told = _status("FR", notice("215", at=1), notice("400", "RE", TAX_REFUSAL, at=2))
    assert (told.status, told.sdi_status) == ("delivered", "FR-215")
    assert "il fisco ha respinto i dati" in told.message and "REJ_UNI" in told.message


@pytest.mark.parametrize("answer", [_listed(), refused(404, "document.notFound")])
def test_no_notification_says_nothing(answer):
    """Restano sette giorni; senza gli eventi configurati non ci sono proprio."""
    transport, _wire = _sovos(answer)
    told = run(transport.fetch_status(DOCUMENT))
    assert told.status == "unknown" and "sette giorni" in told.message


# ── i contenuti a un indirizzo ─────────────────────────────────────────────


def _linked(*replies: httpx.Response, link: str = f"{FILES}/notification/P4pob2kF") -> tuple[Any, ScriptedWire]:
    transport, wire = _sovos(_listed(notice("401", "RE", link=link)), *replies, country="IT")
    return run(transport.fetch_status(DOCUMENT)), wire


def test_an_open_link_is_read_without_the_token():
    """«By default, Sovos configures your attachments as open download links»."""
    told, wire = _linked(httpx.Response(200, content=UNREADABLE))
    assert "DocumentDataInvalid" in told.message
    assert "authorization" not in wire.seen[2].headers


def test_a_secure_link_wants_the_token():
    told, wire = _linked(httpx.Response(401), httpx.Response(200, content=UNREADABLE))
    assert "DocumentDataInvalid" in told.message
    assert [request.headers.get("authorization") for request in wire.seen[2:]] == [None, "Bearer t9Pdc4gKoj"]


@pytest.mark.parametrize("link", ["https://sovos.com.example/download/1", "https://files.example/1"])
def test_the_token_never_goes_elsewhere(link):
    """L'esito c'è lo stesso: manca il motivo."""
    told, wire = _linked(httpx.Response(401), link=link)
    assert told.status == "rejected" and len(wire.seen) == 3
    assert "authorization" not in wire.seen[2].headers


# ── gli avvisi ─────────────────────────────────────────────────────────────

#: L'esempio di using-webhooks-for-event-notifications: il contenuto sta a un indirizzo e il paese non è scritto.
PUSHED = {
    "appPrefix": "DLT", "contentUrl": "https://uat-einvoicing-api-emea.sovos.com/download/api/v1/download/notification/P",
    "correlationId": "822431a1-ef99-4ef7-8dfa-38f9c6b6b0af-mock", "createdDate": 1770290583638,
    "eventType": "document.received", "metadata": {
        "documentId": "4e9528cdc7cbe2e5444a70b9a4314bcb", "erpDocumentId": "#BC-UAT-MOCK582230",
        "erpSystemId": "TestSystemId", "processType": "0", "productId": "WA_SPARK__2.0", "sciCloudStatusCode": "100",
        "sciGovtStatusCode": None, "sciResponseCode": "IP", "sciStatusAction": "NOA", "taxId": "WA_SPARK_TaxId",
        "transactionId": "7d7f0b4f-f60f-4be3-931f-b5ba8ab26ca6"},
    "notificationId": "bd92d169-7ec0-4f21-a7eb-e2238070d9d7", "orgId": "faf412ed-bb3f-4e2c-9c7e-6bcf280e1ccf"}


def _told(country: str, code: str, response: str = "AP", **metadata: Any) -> dict[str, Any]:
    about = {**PUSHED["metadata"], "sciCloudStatusCode": code, "sciResponseCode": response, **metadata}
    return {**PUSHED, "metadata": about}


@pytest.mark.parametrize(("country", "payload", "kind", "positive"), [
    ("DE", _told("DE", "204", "IP"), NotificationType.DELIVERED, True),
    ("DE", _told("DE", "401", "RE"), NotificationType.REJECTED, False),
    ("FR", _told("FR", "203"), NotificationType.OUTCOME, True),
    ("FR", _told("FR", "405", "RE"), NotificationType.OUTCOME, False),
    ("IT", _told("IT", "209", sciGovtStatusCode="AttestazioneTrasmissioneFattura"), NotificationType.NOT_DELIVERED, True),
    ("IT", _told("IT", "203", sciGovtStatusCode="NotificaDecorrenzaTermini"), NotificationType.DEADLINE_PASSED, True)])
def test_an_outcome_pushed_by_sovos(country, payload, kind, positive):
    transport, wire = _sovos(country=country)
    read = transport.parse_notification(payload)
    assert (read.type, read.positive, read.provider_id) == (kind, positive, "4e9528cdc7cbe2e5444a70b9a4314bcb")
    assert read.at == datetime(2026, 2, 5, 11, 23, 3, 638000, tzinfo=UTC) and wire.seen == []


@pytest.mark.parametrize(("country", "payload"), [
    ("DE", PUSHED), ("IT", _told("IT", "209")), ("FR", _told("FR", "400", "RE", sciGovtStatusCode="REJ_COH")),
    ("DE", _told("DE", "215", processType="1")), ("DE", {}), ("DE", {"metadata": None})])
def test_what_is_not_an_outcome(country, payload):
    transport, _wire = _sovos(country=country)
    assert transport.parse_notification(payload) is None


def test_an_invoice_pushed_by_sovos():
    transport, _wire = _sovos()
    arrived = transport.parse_received(_told("DE", "215", processType="1"))
    assert (arrived.provider_id, arrived.environment) == (PUSHED["notificationId"], "production")
    assert transport.parse_received(PUSHED) is None
    assert transport.parse_received(_told("DE", "100", "IP", processType="1")) is None


# ── le prove ───────────────────────────────────────────────────────────────


def test_what_to_keep_of_a_delivered_invoice():
    """«For legal compliance, store Legal.xml»; il PDF e la copia per il gestionale restano fuori."""
    done = answered("AP", (CLOUD, "209", "Workflow completed"), (GOVERNMENT, "RicevutaConsegna", "Consegnata"), files=[
        ("Legal", "Legal.xml", f"{FILES}/uno/plain"), ("Integration", "CanonicalInvoice.xml", f"{FILES}/due/plain"),
        ("PDF", "Pdf.pdf", f"{FILES}/tre/plain")])
    ended = answered("AP", (CLOUD, "209", "Workflow completed"))  # il giro finito, senza una notifica di SdI
    transport, wire = _sovos(_listed(notice("105", "IP", answered("IP", (CLOUD, "105", "x")), key="a"),
                                     notice("209", content=done, key="b"), notice("209", content=ended, key="c")),
                             httpx.Response(200, content=XML), country="IT")
    receipt, original = run(transport.fetch_evidence(DOCUMENT))
    assert (receipt.kind, receipt.content) == ("receipt", done) and "RicevutaConsegna" in receipt.filename
    assert (original.kind, original.content) == ("original", XML)
    assert [str(request.url) for request in wire.seen[2:]] == [f"{FILES}/uno/plain"]


# ── ciò che arriva ─────────────────────────────────────────────────────────

#: L'esempio di belgium/inbound-notifications-for-belgium: gli stessi nomi di germany/receive-invoices.
MADE_AVAILABLE = answered("AP", files=[
    ("Integration", "ALL-PEPPOLSCI-1.0-INVOICE-1.0", f"{FILES}/uno/plain"),
    ("Legal", "ALL-PEPPOLBISUBL-3.0-INVOICE-1.0", f"{FILES}/due/plain"), ("PDF", "", f"{FILES}/tre/plain")])


def _one(raw: dict[str, Any]) -> httpx.Response:
    return ok({"timestamp": 1601669463, "status": 200, "success": True, "data": {"notification": raw}})


def test_the_queue_page_by_page():
    first = _listed(notice("215", arrived=True, key="n-1"), notice("100", "IP", arrived=True, key="n-2"))
    pages = json.loads(first.content)
    pages["data"]["pageState"] = {"page": 1, "perPage": 2, "totalEntries": 3}
    transport, wire = _sovos(ok(pages), _listed(), extra={"inbound_erp_system_id": "ARRIVI"})
    page = run(transport.list_received(limit=2))
    assert [(one.provider_id, one.confirmed) for one in page.documents] == [("n-1", False)], "la seconda non è pronta"
    assert page.documents[0].received_at == datetime(2026, 12, 26, 10, 13, 20, tzinfo=UTC)
    asked = wire.seen[1]
    assert (asked.method, asked.url.path) == ("GET", "/v1/notifications/DE")
    assert dict(asked.url.params) == {"sourceSystemId": "ARRIVI", "taxId": "DE136695976", "processType": "1",
                                      "page": "1", "perPage": "2", "includeAcknowledged": "false"}
    assert run(transport.list_received(after=page.next, limit=2)).next is None
    assert wire.seen[2].url.params["page"] == "2"


def test_what_arrived_since_a_day_taken_or_not():
    old, new = (notice("209", arrived=True, key=key, at=int(at.timestamp())) for key, at in (
        ("vecchia", NOW - timedelta(days=5)), ("nuova", NOW - timedelta(hours=2))))
    transport, wire = _sovos(_listed(old, new), country="IT")
    page = run(transport.list_received(since=NOW - timedelta(days=1)))
    assert [(one.provider_id, one.confirmed) for one in page.documents] == [("nuova", None)]
    assert wire.seen[1].url.params["includeAcknowledged"] == "true"


@pytest.mark.parametrize(("country", "content", "links", "expected"), [
    ("DE", MADE_AVAILABLE, ["due/plain"], XML),
    ("DE", answered("AP", files=[("PDF", "", f"{FILES}/tre/plain"), ("Integration", "SCI", f"{FILES}/uno/plain")]),
     ["uno/plain"], XML),
    ("IT", answered("AP", files=[("InvoiceReceipt", "InvoiceReceipt.xml", f"{FILES}/ricevuta"),
                                 ("Legal", "Legal.xml", OTHER_XML)]), [], OTHER_XML),
    # france/retrieve-invoices: «The content field is a Base64-encoded invoice document».
    ("FR", OTHER_XML, [], OTHER_XML)])
def test_the_file_of_a_received_invoice(country, content, links, expected):
    code = "209" if country == "IT" else "215"
    transport, wire = _sovos(_one(notice(code, content=content, arrived=True)),
                             *[httpx.Response(200, content=XML)] * len(links), country=country)
    document = run(transport.fetch_received("n-1"))
    assert (document.content, document.provider_id) == (expected, "n-1") and document.filename.endswith(".xml")
    assert [str(request.url) for request in wire.seen[1:]] == [
        f"{LIVE}/v1/notifications/{country}/n-1", *(f"{FILES}/{link}" for link in links)]


@pytest.mark.parametrize("content", [
    None, answered("AP", files=[("InvoiceReceipt", "InvoiceReceipt.xml", f"{FILES}/ricevuta")]),
    answered("AP", files=[("PDF", "Pdf.pdf", f"{FILES}/tre/plain")])])
def test_a_notification_without_the_invoice(content):
    """Quali allegati ci sono lo decide la configurazione presso Sovos: un altro file non passa per la fattura."""
    transport, _wire = _sovos(_one(notice("209", content=content, arrived=True)), country="IT")
    with pytest.raises(ProviderError, match="Legal"):
        run(transport.fetch_received("n-1"))


def test_a_notification_marked_as_read():
    """italy/retrieve-invoices, «Acknowledge the notification»."""
    transport, wire = _sovos(ok({"timestamp": 1601673284, "status": 200, "success": True,
                                 "message": "Notifications acknowledged successfully."}), country="IT")
    run(transport.confirm_received("ba056226-a111e24acd51"))
    asked = wire.seen[1]
    assert (asked.method, str(asked.url)) == ("PUT", f"{LIVE}/v1/notifications/IT")
    assert wire.body(1) == [{"status": "read", "notificationId": "ba056226-a111e24acd51"}]


@pytest.mark.parametrize("country", ["DE", "IT"])
def test_an_answer_to_the_seller_leaves_only_from_france(country):
    """Per gli altri paesi le guide non dicono come si risponde. La Francia è in ``test_adapter_sovos_answers.py``."""
    transport, wire = _sovos(country=country)
    for ask in (transport.send_response("n-1", "accepted"), transport.respond_to(XML, "accepted")):
        with pytest.raises(NotSupported, match="solo per la Francia"):
            run(ask)
    assert "respond" not in transport.operations and wire.seen == []


# ── col simulatore ─────────────────────────────────────────────────────────

MONDAY = datetime(2026, 12, 28, 9, tzinfo=UTC)
NUMBERS = {"DE": "DE136695976", "FR": "FR40303265045", "IT": "IT01234567897"}


def _simulated(country: str = "DE", scenario: Any = "auto", company: str = "") -> tuple[Any, Any]:
    wire = simulated_wire("sovos", scenario=scenario, clock=MockClock(MONDAY),
                          **({"company_id": company} if company else {}))
    return transport_for_provider("sovos", environment="simulator", wire=wire, company_id=NUMBERS[country]), wire


@pytest.mark.parametrize(("country", "scenario", "status", "legal"), [
    ("DE", "auto", "delivered", False), ("DE", "rejected", "rejected", False), ("DE", "accepted", "delivered", False),
    ("FR", "auto", "delivered", True), ("FR", "accepted", "accepted", True), ("FR", "refused", "rejected", True),
    ("FR", "rejected", "rejected", False), ("IT", "auto", "delivered", True), ("IT", "rejected", "rejected", False),
    ("IT", "not_delivered", "not_delivered", False)])
def test_an_invoice_goes_round_in_every_country(country, scenario, status, legal):
    """L'originale fra le prove c'è dove una guida lo dice: Francia al 204, Italia al 209."""
    transport, wire = _simulated(country, scenario)
    sent = run(transport.transmit(*SALES[country]))
    told = run(transport.fetch_status(sent.provider_id))
    assert told.status == status and wire.document(sent.provider_id).content == SALES[country][0].content
    seen = [transport.parse_notification(hook.payload) for hook in wire.webhooks()]
    assert seen and None not in seen and {one.provider_id for one in seen} == {sent.provider_id}
    kept = run(transport.fetch_evidence(sent.provider_id))
    assert [one.content for one in kept if one.kind == "original"] == [SALES[country][0].content] * legal
    assert "receipt" in {one.kind for one in kept}


async def _all(documents: Any) -> list[Any]:
    return [document async for document in documents]


@pytest.mark.parametrize(("country", "root"), [("DE", b"Invoice"), ("FR", b"Invoice"), ("IT", b"FatturaElettronica")])
def test_the_invoices_that_arrive(country, root):
    transport, wire = _simulated(country, company=NUMBERS[country])
    found = run(_all(transport.received(confirm=True)))
    assert len(found) == len(wire.arrivals) > 0 and all(root in one.content for one in found)
    assert run(_all(transport.received(confirm=True))) == [], "segnate, escono dalla coda"
    assert len(run(_all(transport.received(since=MONDAY - timedelta(days=8))))) == len(found)
    wire.advance(days=1, minutes=1)
    later = run(_all(transport.received(since=MONDAY - timedelta(days=8))))
    assert [one.received_at.date() for one in later] == [MONDAY.date() + timedelta(days=1)], "una letta resta un giorno"


def test_a_lost_answer_with_the_simulator():
    transport, wire = _simulated(scenario="timeout_after")
    with pytest.raises(OutcomeUnknown) as unknown:
        run(transport.transmit(*GERMAN))
    found = run(transport.recover(*GERMAN, raw=unknown.value.raw))
    assert found.result.provider_id == wire.documents[0].key
    assert run(transport.transmit(*GERMAN)).provider_id == found.result.provider_id, "la stessa chiave"
    assert len(wire.documents) == 1


async def _asked(wire: Any, transport: Any, method: str, path: str, **sent: Any) -> httpx.Response:
    """Una richiesta scritta a mano, con un token buono."""
    headers = {**transport._access.headers(await transport._access.token()), **sent.pop("headers", {})}
    async with wire.http() as client:
        return await client.request(method, f"{transport.base}{path}", headers=headers, **sent)


def _sent_body(wire: Any) -> dict[str, str]:
    """Il corpo dell'ultimo invio."""
    return json.loads([one.request_body for one in wire.log if one.operation == "send"][-1])


@pytest.mark.parametrize(("country", "old", "new", "status", "said"), [
    ("DE", b"<sbd:Identifier>Outbound<", b"<sbd:Identifier>Default<", 400, "ProcessType"),
    ("DE", b"DE-CIUS-UBL-INVOICE-1.0", b"DE-CIUS-CII-INVOICE-1.0", 400, "EmbeddedDocument"),
    ("DE", b"DE-CIUS-UBL-INVOICE-1.0", b"FR-CIUSUBL-1.0-INVOICE-1.0", 400, "Mapping.InputSchema"),
    ("DE", b"<sbd:TypeVersion>2.1<", b"<sbd:TypeVersion>2.0<", 400, "TypeVersion"),
    ("FR", b"<sbd:InstanceIdentifier>FR</sbd:InstanceIdentifier>", b"<sbd:Identifier>FR</sbd:Identifier>", 400, "Code"),
    ("IT", b"<sbd:Identifier>1.2.3<", b"<sbd:Identifier><", 400, "Version"),
    ("DE", b"DE136695976<", b"DE999999999<", 412, "")])
def test_the_simulator_reads_the_envelope_by_itself(country, old, new, status, said):
    transport, wire = _simulated(country, company=NUMBERS[country])
    run(transport.transmit(*SALES[country]))
    first = _sent_body(wire)
    envelope = base64.b64decode(first["data"])
    assert old in envelope
    answer = run(_asked(wire, transport, "POST", "/v1/documents", headers={"X-Sovos-Correlation-Id": "c-1"}, json={
        "data": base64.b64encode(envelope.replace(old, new)).decode(), "dataEncoding": "base64"}))
    assert answer.status_code == status and said in answer.json()["errors"][0]["message"]
    assert len(wire.documents) == 1


def test_the_simulator_wants_what_sovos_wants():
    transport, wire = _simulated("IT")
    run(transport.transmit(*SALES["IT"]))
    body = _sent_body(wire)
    answer = run(_asked(wire, transport, "POST", "/v1/documents", json=body))
    assert answer.status_code == 400 and "X-Sovos-Correlation-Id" in answer.json()["errors"][0]["message"]
    transport, wire = _simulated()
    key = {"x-idempotency-Key": "la-stessa"}
    body = _document_of(transport, wire)
    first, second = (run(_asked(wire, transport, "POST", "/v1/documents", json=body, headers=key)) for _ in range(2))
    assert first.status_code == 202 and first.content == second.content, "la prima risposta, per un giorno"
    other = run(_asked(wire, transport, "POST", "/v1/documents", json={**body, "altro": 1}, headers=key))
    assert (other.status_code, other.json()["errors"][0]["subCode"]) == (409, "idempotency.doesNotMatch")


def _document_of(transport: Any, wire: Any) -> dict[str, str]:
    run(transport.transmit(*GERMAN))
    return _sent_body(wire)


def test_a_refusal_of_the_simulator_reaches_the_caller():
    transport, _wire = _simulated(scenario="rejected")
    sent = run(transport.transmit(*GERMAN))
    assert "[MOCK-REJECTED]" in run(transport.fetch_status(sent.provider_id)).message
    stranger, _wire = _simulated(company="DE999999999")
    with pytest.raises(ProviderError, match="companyNotRegistered") as told:
        run(stranger.transmit(*GERMAN))
    assert not isinstance(told.value, DocumentRejected)


def test_the_answer_of_the_first_day_only():
    """Il giorno dopo la stessa chiave vale come nuova."""
    transport, wire = _simulated()
    first = run(transport.transmit(*GERMAN)).provider_id
    wire.advance(hours=25)
    assert run(transport.transmit(*GERMAN)).provider_id != first
