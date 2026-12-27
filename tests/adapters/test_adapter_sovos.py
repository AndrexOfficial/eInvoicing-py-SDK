"""Sovos: l'accesso, la busta dei tre paesi, i rifiuti, un errore già dato, un esito sconosciuto.

Le pagine, lette il 2026-12-26, sotto https://docs.sovos.com/en/e-invoicing/: ``create-a-document`` e
``send-invoices`` di ``compliance-network-implementation-guide/{germany,france,italy}``, e in
``indirect-tax-api`` ``api-authentication``, ``idempotent-requests``, ``http-status-codes``, ``api-limits``. I valori
d'esempio sono i loro. Gli esiti, le fatture ricevute e il simulatore sono in ``test_adapter_sovos_after.py``.
"""
from __future__ import annotations

import asyncio
import base64
import json
import xml.etree.ElementTree as ET
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import httpx
import pytest

from contract_tools import basic, form
from einvoice import DocumentType, Invoice, get_renderer
from einvoice.countries import XRECHNUNG_CUSTOMIZATION
from einvoice.errors import (
    CredentialsRejected,
    DocumentRejected,
    OutcomeUnknown,
    ProviderConfigError,
    ProviderError,
    ProviderUnreachable,
    RateLimited,
    ValidationError,
)
from einvoice.formats.base import RenderedDocument
from einvoice.transport import TransportConfig, get_transport, transport_for_provider
from einvoice.transport.adapters.sovos import SovosTransport
from test_mock_environment import _eu
from wire_tools import ScriptedWire, lost, ok, sale

LIVE, TEST = "https://api.sovos.com", "https://api-test.sovos.com"
DOCUMENT = "94a1e724-3771-42d0-b5c1-ffa6a982f94a"
NOW = datetime(2026, 12, 26, 10, 30, tzinfo=UTC)
#: ``api-authentication``: la durata è una stringa.
TOKEN = ok({"token_type": "Bearer", "issued_at": "1600775482546", "access_token": "t9Pdc4gKoj", "expires_in": "3599",
            "status": "approved"})
#: «202 Accepted» di italy/send-invoices.
TAKEN = ok({"success": True, "status": 202, "message": "Document Received", "timestamp": 1756042489596,
            "data": {"documentId": DOCUMENT}}, 202)
UBL, CREDIT_NOTE = (f"urn:oasis:names:specification:ubl:schema:xsd:{name}-2" for name in ("Invoice", "CreditNote"))
FATTURAPA_RULES = "https://www.fatturapa.gov.it/it/norme-e-regole/documentazione-fattura-elettronica/formato-fatturapa/"
EN16931 = "urn:cen.eu:en16931:2017"
_SBD = {"sbd": "http://www.unece.org/cefact/namespaces/StandardBusinessDocumentHeader",
        "svs": "http://www.sovos.com/namespaces/sovosDocument", "enc": "http://www.sovos.com/namespaces/base64Document"}


def run(work: Any) -> Any:
    return asyncio.run(work)


# ── le fatture ─────────────────────────────────────────────────────────────


def german(renderer: str = "ubl", *, kind: DocumentType = DocumentType.INVOICE,
           customization: str | None = XRECHNUNG_CUSTOMIZATION) -> tuple[RenderedDocument, Invoice]:
    """Una XRechnung, o senza ``customization`` una Peppol BIS."""
    invoice = replace(_eu("DE"), document_type=kind)
    options = {"customization": customization} if customization else {}
    return get_renderer(renderer, **options).render(invoice), invoice


#: Le spese di recupero, la penale per il ritardo, lo sconto (BR-FR-05).
_LEGAL_NOTES = ("PMT", "PMD", "AAB")


def french(renderer: str = "ubl", rules: str = EN16931, *, cadre: str = "B1", address: str = "303265045",
           scheme: str = "0225", kind: DocumentType = DocumentType.INVOICE) -> tuple[RenderedDocument, Invoice]:
    """Una fattura della riforma: ``ProfileID`` è il «cadre de facturation» (france/create-a-document/invoice-body),
    e le note di legge hanno il loro codice."""
    invoice = replace(_eu("FR"), document_type=kind)
    invoice.seller = replace(invoice.seller, registration_number="303265045", endpoint_id="303265045",
                             endpoint_scheme="0225")
    invoice.buyer = replace(invoice.buyer, endpoint_id=address, endpoint_scheme=scheme)
    rendered = get_renderer(renderer, customization=rules).render(invoice)
    text = rendered.content.decode()
    if renderer == "ubl":
        notes = "".join(f"<cbc:Note>#{code}#Texte</cbc:Note>" for code in _LEGAL_NOTES)
        text = text.replace("urn:fdc:peppol.eu:2017:poacc:billing:01:1.0", cadre).replace(
            "<cbc:DocumentCurrencyCode>", f"{notes}<cbc:DocumentCurrencyCode>", 1)
    else:
        notes = "".join(f"<ram:IncludedNote><ram:Content>Texte</ram:Content><ram:SubjectCode>{code}</ram:SubjectCode>"
                        "</ram:IncludedNote>" for code in _LEGAL_NOTES)
        process = ("<ram:BusinessProcessSpecifiedDocumentContextParameter>"
                   f"<ram:ID>{cadre}</ram:ID></ram:BusinessProcessSpecifiedDocumentContextParameter>") if cadre else ""
        text = text.replace("<ram:GuidelineSpecified", f"{process}<ram:GuidelineSpecified", 1).replace(
            "</ram:IssueDateTime>", f"</ram:IssueDateTime>{notes}", 1)
    return replace(rendered, content=text.encode()), invoice


def italian() -> tuple[RenderedDocument, Invoice]:
    _rendered, invoice = sale()
    invoice.buyer = replace(invoice.buyer, sdi_code="M5UXCR1")
    return get_renderer("fatturapa").render(invoice), invoice


GERMAN, FRENCH, ITALIAN = german(), french(), italian()
COMPANIES = {"DE": "DE136695976", "FR": "FR40303265045", "IT": "IT01234567897"}
SALES = {"DE": GERMAN, "FR": FRENCH, "IT": ITALIAN}


def _sovos(*replies: Any, country: str = "DE", environment: str = "production", at: datetime = NOW,
           **given: Any) -> tuple[Any, ScriptedWire]:
    wire = ScriptedWire(TOKEN, *replies)
    wire.now = lambda: at  # type: ignore[attr-defined]
    fields = {"client_id": "APIkey", "client_secret": "Secretkey", "company_id": COMPANIES[country], **given}
    return transport_for_provider("sovos", environment=environment, wire=wire, **fields), wire


def refused(status: int, code: str, message: str = "why", *, at: datetime = NOW, **headers: str) -> httpx.Response:
    """La busta di ogni errore: «timestamp» è l'istante in cui la richiesta è stata eseguita."""
    return ok({"success": False, "status": status, "message": "Bad Request", "timestamp": int(at.timestamp() * 1000),
               "errors": [{"subCode": code, "message": message}]}, status, **headers)


# ── leggere una busta ──────────────────────────────────────────────────────


def _envelope(request: httpx.Request) -> ET.Element:
    body = json.loads(request.content)
    assert set(body) == {"data", "dataEncoding"} and body["dataEncoding"] == "base64"
    return ET.fromstring(base64.b64decode(body["data"], validate=True))


def _said(root: ET.Element) -> list[tuple[str, str]]:
    """Ciò che l'intestazione dice fuori dagli ambiti, nell'ordine."""
    header = root[0]
    return [(one.tag.rpartition("}")[2], one.text or "") for part in header[:-1] for one in part.iter() if not len(one)]


def _scopes(root: ET.Element) -> list[tuple[str, ...]]:
    """Gli ambiti, nell'ordine: il tipo, ``InstanceIdentifier`` e il valore che segue, se c'è."""
    return [tuple(one.text or "" for one in scope.iter() if not len(one))
            for scope in root.iterfind("sbd:StandardBusinessDocumentHeader/sbd:BusinessScope/sbd:Scope", _SBD)]


def _file(root: ET.Element) -> tuple[bytes, dict[str, str]]:
    embedded = root.find("svs:SovosDocument/svs:SovosLegalDocument/enc:Base64Document/enc:EmbeddedDocument", _SBD)
    assert embedded is not None and embedded.text
    return base64.b64decode(embedded.text, validate=True), embedded.attrib


def _german_scopes(reference: str) -> list[tuple[str, ...]]:
    return [("Country", "", "DE"), ("CompanyCode", "", "DE136695976"), ("SenderDocumentId", "", reference),
            ("SenderSystemId", "", "DefaultSystemERP"), ("ProcessType", "", "Outbound"),
            ("BusinessProcess", "", "Default"), ("BusinessCategory", "", "B2B"),
            ("Mapping.InputSchema", "", "DE-CIUS-UBL-INVOICE-1.0")]


def _french_scopes(reference: str) -> list[tuple[str, ...]]:
    return [("Country", "FR"), ("CompanyCode", "303265045"), ("ProcessType", "Outbound"),
            ("BusinessProcess", "", "Default"), ("SenderDocumentId", reference), ("SenderSystemId", "DefaultSystemERP"),
            ("BusinessCategory", "B2B"), ("Mapping.InputSchema", "FR-CIUSUBL-1.0-INVOICE-1.0")]


def _italian_scopes(reference: str) -> list[tuple[str, ...]]:
    return [("Country", "", "IT"), ("Mapping.OutputSchema", "", "FatturaPA"), ("Version", "", "1.2.3"),
            ("MetaSchema", "", ""), ("SenderSystemId", "", "DefaultSystemERP"), ("CompanyCode", "", "01234567897"),
            ("SenderDocumentId", "", reference), ("Mapping.TransformDocument", "", "LEGAL-TO-SCI_INVOICE"),
            ("ProcessType", "", "Outbound"), ("BusinessProcess", "", "Default"), ("BusinessCategory", "", "B2B"),
            ("SubSchema", "", "")]


@pytest.mark.parametrize(("country", "sender", "receiver", "standard", "version", "kind", "scopes"), [
    ("DE", "DE136695976", "DE136695976", UBL, "2.1", "Invoice", _german_scopes),
    ("FR", "303265045", "303265045", UBL, "2.1", "Invoice", _french_scopes),
    ("IT", "01234567897", "09876543217", FATTURAPA_RULES, "1.2.3", "FatturaPA", _italian_scopes)])
def test_a_document_travels_in_the_envelope_of_its_country(country, sender, receiver, standard, version, kind, scopes):
    transport, wire = _sovos(TAKEN, country=country)
    rendered, invoice = SALES[country]
    result = run(transport.transmit(rendered, invoice))
    assert isinstance(transport, SovosTransport)
    access, sent = wire.seen
    assert (access.method, str(access.url)) == ("POST", f"{LIVE}/oauth/token")
    assert access.headers["authorization"] == basic("APIkey", "Secretkey") == "Basic QVBJa2V5OlNlY3JldGtleQ=="
    assert form(access) == {"grant_type": "client_credentials"}
    assert (sent.method, str(sent.url)) == ("POST", f"{LIVE}/v1/documents")
    root = _envelope(sent)
    reference = f"{invoice.number}-{sent.headers['x-idempotency-key'][:8]}"
    assert _said(root) == [
        ("HeaderVersion", "1.0"), ("Identifier", sender), ("Identifier", receiver), ("Standard", standard),
        ("TypeVersion", version), ("InstanceIdentifier", reference), ("Type", kind), ("MultipleType", "false"),
        ("CreationDateAndTime", "2026-12-26T00:00:00Z")]
    assert {one.get("Authority") for one in root.iterfind(".//sbd:Identifier[@Authority]", _SBD)} == {country}
    assert _scopes(root) == scopes(reference)
    content, about = _file(root)
    assert content == rendered.content
    assert about == {"id": reference if country == "FR" else "1", "fileName": "invoice.xml",
                     "mimeCode": "application/xml"}
    assert (result.status, result.provider_id) == ("submitted", DOCUMENT)


@pytest.mark.parametrize(("country", "names"), [("DE", 2), ("FR", 2), ("IT", 3)])
def test_the_headers_of_a_submission(country, names):
    """In Italia l'identificativo di correlazione è obbligatorio, e ha un nome suo."""
    transport, wire = _sovos(TAKEN, country=country)
    run(transport.transmit(*SALES[country]))
    headers = wire.seen[1].headers
    assert (headers["authorization"], headers["content-type"]) == ("Bearer t9Pdc4gKoj", "application/json")
    told = [headers[name] for name in ("x-idempotency-key", "x-correlationid", "x-sovos-correlation-id")
            if name in headers]
    assert len(told) == names and len(set(told)) == 1 and UUID(told[0])


def test_the_test_environment():
    transport, wire = _sovos(TAKEN, environment="sandbox")
    assert run(transport.transmit(*GERMAN)).environment == "sandbox"
    assert [str(request.url) for request in wire.seen] == [f"{TEST}/oauth/token", f"{TEST}/v1/documents"]


def test_the_same_document_gives_the_same_request_all_day():
    """A una chiave già usata con un altro corpo Sovos risponde ``idempotency.doesNotMatch``."""
    sent = []
    for hour in (0, 23):
        transport, wire = _sovos(TAKEN, at=NOW.replace(hour=hour, minute=59))
        run(transport.transmit(*GERMAN))
        sent.append((wire.seen[1].content, wire.seen[1].headers["x-idempotency-key"]))
    assert sent[0] == sent[1]
    transport, wire = _sovos(TAKEN)
    corrected = replace(GERMAN[0], content=GERMAN[0].content.replace(b"Seller SA", b"Seller AG"))
    run(transport.transmit(corrected, GERMAN[1]))
    assert wire.seen[1].headers["x-idempotency-key"] != sent[0][1]


def test_the_erp_system_configured_at_sovos():
    transport, wire = _sovos(TAKEN, extra={"erp_system_id": "SAP-1"})
    run(transport.transmit(*GERMAN))
    assert ("SenderSystemId", "", "SAP-1") in _scopes(_envelope(wire.seen[1]))


# ── il nome di ogni formato ────────────────────────────────────────────────

BIS = f"{EN16931}#compliant#urn:fdc:peppol.eu:2017:poacc:billing:3.0"
EXTENDED = f"{EN16931}#conformant#urn.cpro.gouv.fr:1p0:extended-ctc-fr"


@pytest.mark.parametrize(("country", "document", "schema"), [
    ("DE", german(customization=BIS), "ALL-PEPPOLBISUBL-3.0-INVOICE-1.0"),
    ("DE", german("cii"), "DE-CIUS-CII-INVOICE-1.0"),
    ("FR", french(rules=EXTENDED), "FR-CIUSUBLEXTENDED-1.0-INVOICE-1.0"),
    ("FR", french("cii"), "FR-CIUSCII-1.0-INVOICE-1.0"),
    ("FR", french("cii", EXTENDED, cadre="S1"), "FR-CIUSCIIEXTENDED-1.0-INVOICE-1.0"),
    ("FR", french(address="303265045_30326504500012"), "FR-CIUSUBL-1.0-INVOICE-1.0")])
def test_the_format_is_read_in_the_file(country, document, schema):
    transport, wire = _sovos(TAKEN, country=country)
    run(transport.transmit(*document))
    assert _scopes(_envelope(wire.seen[1]))[-1][-1] == schema


@pytest.mark.parametrize("renderer", ["ubl", "cii"])
def test_a_german_credit_note(renderer):
    """La tabella dei formati di germany/create-a-document la vuole così per ognuno."""
    transport, wire = _sovos(TAKEN)
    run(transport.transmit(*german(renderer, kind=DocumentType.CREDIT_NOTE)))
    said = dict(_said(_envelope(wire.seen[1])))
    assert (said["Standard"], said["Type"]) == (CREDIT_NOTE, "CreditNote")


def test_an_italian_invoice_to_the_public_administration():
    rendered, invoice = ITALIAN
    public = replace(rendered, content=rendered.content.replace(b"FPR12", b"FPA12"))
    transport, wire = _sovos(TAKEN, country="IT")
    run(transport.transmit(public, invoice))
    assert ("BusinessCategory", "", "B2G") in _scopes(_envelope(wire.seen[1]))


# ── l'azienda ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize(("company", "country", "document", "code"), [
    ("DE 136 695 976", None, GERMAN, "DE136695976"), ("5265877635", None, GERMAN, "5265877635"),
    ("12345678903", "DE", GERMAN, "12345678903"), ("30326504500012", "fr", FRENCH, "303265045"),
    ("303265045", "FR", FRENCH, "303265045"), ("FR303265045", None, FRENCH, "303265045"),
    ("FR30326504500012", None, FRENCH, "303265045"), ("01234567897", "IT", ITALIAN, "01234567897")])
def test_the_company_and_its_country(company, country, document, code):
    """Una Steuernummer può avere dieci cifre: nessun numero francese o italiano le ha."""
    transport, wire = _sovos(TAKEN, company_id=company, extra={"country": country} if country else {})
    run(transport.transmit(*document))
    assert dict(_said(_envelope(wire.seen[1])))["Identifier"]
    assert code in {value for scope in _scopes(_envelope(wire.seen[1])) if scope[0] == "CompanyCode" for value in scope}


@pytest.mark.parametrize(("company", "extra"), [
    ("12345678903", {}), ("303265045", {}), ("PL5265877635", {}), ("BE0202239951", {}), ("IT123", {}),
    ("DE136695976", {"country": "ES"}), ("FR40303265045", {"country": "IT"})])
def test_a_company_without_its_country_is_said_at_once(company, extra):
    with pytest.raises(ProviderConfigError) as told:
        _sovos(company_id=company, extra=extra)
    assert company not in str(told.value) and "company_id" in str(told.value)


# ── ciò che non parte ──────────────────────────────────────────────────────


def _changed(document: tuple[RenderedDocument, Invoice], old: str, new: str) -> tuple[RenderedDocument, Invoice]:
    text = document[0].content.decode()
    assert old in text
    return replace(document[0], content=text.replace(old, new).encode()), document[1]


_SIGNATURE = '<ds:Signature xmlns:ds="http://www.w3.org/2000/09/xmldsig#"/></p:FatturaElettronica>'
_THIRD = "</CessionarioCommittente><TerzoIntermediarioOSoggettoEmittente/>"


@pytest.mark.parametrize(("country", "document", "reason"), [
    ("DE", ITALIAN, "paese DE"), ("IT", GERMAN, "paese IT"), ("FR", GERMAN, "paese FR"),
    ("DE", german(customization=EN16931), "paese DE"),
    ("DE", _changed(GERMAN, 'schemeID="9930"', 'schemeID="EM"'), "Peppol"),
    ("DE", _changed(german("cii"), "URIUniversalCommunication", "Altro"), "Peppol"),
    ("FR", french(cadre="urn:altro"), "cadre de facturation"), ("FR", french("cii", cadre=""), "cadre de facturation"),
    ("FR", french(scheme="0009"), "0225"), ("FR", french(address="FR40303265045"), "0225"),
    ("FR", french(kind=DocumentType.CREDIT_NOTE), "CII"),
    ("IT", _changed(ITALIAN, "</p:FatturaElettronica>", _SIGNATURE), "firma"),
    ("IT", _changed(ITALIAN, "</CessionarioCommittente>", _THIRD), "intermediario"),
    ("IT", _changed(ITALIAN, "<FormatoTrasmissione>FPR12", "<FormatoTrasmissione>FSM10"), "paese IT")])
def test_a_file_sovos_would_refuse_stops_here(country, document, reason):
    transport, wire = _sovos(country=country)
    with pytest.raises(ValidationError, match=reason):
        run(transport.transmit(*document))
    assert wire.seen == []


def test_a_document_over_five_megabytes():
    transport, wire = _sovos()
    note = f"<cbc:Note>{'n' * 2_900_000}</cbc:Note><cbc:DocumentCurrencyCode>"
    with pytest.raises(ValidationError, match="5 MB"):
        run(transport.transmit(*_changed(GERMAN, "<cbc:DocumentCurrencyCode>", note)))
    assert wire.seen == []


# ── i rifiuti ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize(("answer", "kind", "said"), [
    (refused(400, "missingParameter", "The following required headers where missing in the request or have no values: "
                                      "[X-Sovos-Correlation-Id]."), DocumentRejected, "missingParameter"),
    (refused(412, "config.companyNotRegistered", "Onboarding incomplete"), ProviderError, "Onboarding incomplete"),
    (refused(403, "config.countryNotEnabled"), CredentialsRejected, "config.countryNotEnabled"),
    (refused(503, "serviceUnavailable"), ProviderUnreachable, "serviceUnavailable")])
def test_a_refusal_says_the_code_of_sovos(answer, kind, said):
    transport, wire = _sovos(answer)
    with pytest.raises(kind) as told:
        run(transport.transmit(*GERMAN))
    assert said in str(told.value) and not isinstance(told.value, OutcomeUnknown)
    assert told.value.raw["correlation_id"] == wire.seen[1].headers["x-correlationid"]


def test_too_many_requests_in_the_test_environment():
    """«retry-after: 3600 means you should wait 3,600 seconds»."""
    transport, _wire = _sovos(refused(429, "tooManyRequests", retry_after="3600"), environment="sandbox")
    with pytest.raises(RateLimited) as told:
        run(transport.transmit(*GERMAN))
    assert told.value.retry_after == 3600


def test_a_token_that_expires_is_renewed_and_the_key_stays():
    transport, wire = _sovos(refused(401, "authorization.invalidCredentials"), TOKEN, TAKEN)
    assert run(transport.transmit(*GERMAN)).provider_id == DOCUMENT
    assert wire.calls == ["POST /oauth/token", "POST /v1/documents"] * 2
    assert len({wire.seen[turn].headers["x-idempotency-key"] for turn in (1, 3)}) == 1


# ── un errore che Sovos aveva già dato ─────────────────────────────────────


def _keys(wire: ScriptedWire) -> list[str]:
    return [request.headers["x-idempotency-key"] for request in wire.seen if request.method == "POST"
            and request.url.path == "/v1/documents"]


def test_an_old_refusal_given_again_does_not_stop_a_new_attempt():
    """«subsequent requests with the same key always return the same result, including the errors»."""
    old = refused(412, "config.companyNotRegistered", at=NOW - timedelta(hours=3))
    first, wire = _sovos(old, TAKEN)
    assert run(first.transmit(*GERMAN)).provider_id == DOCUMENT
    keys = _keys(wire)
    assert len(set(keys)) == 2 and UUID(keys[1]).version == 4
    assert wire.seen[1].content == wire.seen[2].content, "è lo stesso documento"
    again, other = _sovos(old, TAKEN)
    run(again.transmit(*GERMAN))
    assert _keys(other) == keys, "chi riprova da un altro processo arriva alla stessa chiave"


def test_a_refusal_of_now_is_not_repeated():
    transport, wire = _sovos(refused(400, "document.malformed", at=NOW - timedelta(seconds=20)))
    with pytest.raises(DocumentRejected):
        run(transport.transmit(*GERMAN))
    assert len(_keys(wire)) == 1


def test_it_does_not_go_on_forever():
    old = [refused(400, "document.error", at=NOW - timedelta(hours=hours)) for hours in (5, 4, 3)]
    transport, wire = _sovos(*old)
    with pytest.raises(DocumentRejected):
        run(transport.transmit(*GERMAN))
    assert len(set(_keys(wire))) == 3


def _listed(*notices: dict[str, Any]) -> httpx.Response:
    return ok({"timestamp": 1601669463, "status": 200, "success": True, "message": "Notifications Listed", "data": {
        "pageState": {"page": 1, "perPage": 10, "totalEntries": len(notices)}, "notifications": list(notices)}})


def _notice(reference: str, document: str = DOCUMENT) -> dict[str, Any]:
    return {"notificationId": "f2fa3f84", "createdDate": 1798280000, "appPrefix": "INV", "content": "PEE+", "metadata": {
        "documentId": document, "erpDocumentId": reference, "processType": "0", "sciCloudStatusCode": "102"}}


def _reference(wire: ScriptedWire, number: str = "2026-0001") -> str:
    return f"{number}-{_keys(wire)[0][:8]}"


def test_an_old_server_error_is_searched_before_a_second_attempt():
    """Un 500 non dice se il documento è passato."""
    old = refused(500, "system.error", at=NOW - timedelta(hours=1))
    transport, wire = _sovos(old, lambda request: _listed(_notice(_reference(wire))))
    assert run(transport.transmit(*GERMAN)).provider_id == DOCUMENT
    assert len(_keys(wire)) == 1
    transport, wire = _sovos(old, _listed(), TAKEN)
    assert run(transport.transmit(*GERMAN)).provider_id == DOCUMENT
    assert wire.calls[1:] == ["POST /v1/documents", "GET /v1/notifications/DE", "POST /v1/documents"]


# ── un esito sconosciuto ───────────────────────────────────────────────────


@pytest.mark.parametrize("answer", [
    lost(), refused(500, "system.error"), refused(504, "timeout"), ok({"success": True, "status": 202}, 202),
    refused(409, "idempotency.inProgress"), refused(409, "document.operationUniquenessViolation")])
def test_the_document_may_have_been_taken(answer):
    """Un 409 dice che una richiesta c'è già: la prima vale."""
    transport, wire = _sovos(answer)
    with pytest.raises(OutcomeUnknown) as told:
        run(transport.transmit(*GERMAN))
    assert len(_keys(wire)) == 1 and told.value.raw


def test_the_search_after_a_lost_answer():
    """«Check notifications for that SenderDocumentId before you resubmit»."""
    transport, wire = _sovos(lost(), lambda request: _listed(
        _notice("2026-0001-altro", "un altro"), _notice(_reference(wire))))
    with pytest.raises(OutcomeUnknown) as told:
        run(transport.transmit(*GERMAN))
    found = run(transport.recover(*GERMAN, raw=told.value.raw))
    assert found.result is not None and found.result.provider_id == DOCUMENT
    asked = wire.seen[-1]
    assert (asked.method, asked.url.path, asked.content) == ("GET", "/v1/notifications/DE", b"")
    assert dict(asked.url.params) == {
        "sourceSystemId": "DefaultSystemERP", "taxId": "DE136695976", "processType": "0",
        "senderDocumentId": _reference(wire), "includeAcknowledged": "true"}
    assert "content" not in found.result.raw["notification"], "il documento non resta in memoria due volte"


def test_what_is_not_there_yet_goes_again_with_the_same_key():
    transport, wire = _sovos(lost(), _listed(), _listed(), TAKEN)
    with pytest.raises(OutcomeUnknown):
        run(transport.transmit(*GERMAN))
    found = run(transport.recover(*GERMAN))
    assert (found.state, found.safe_to_resend) == ("unknown", True)
    assert run(transport.resend(*GERMAN)).provider_id == DOCUMENT
    assert len(_keys(wire)) == 2 and len(set(_keys(wire))) == 1


# ── l'accesso ──────────────────────────────────────────────────────────────


def test_the_access_is_tried_on_the_queue_of_the_company():
    transport, wire = _sovos(_listed(), country="FR")
    assert run(transport.check_access()) is True
    asked = wire.seen[1]
    assert (asked.method, asked.url.path) == ("GET", "/v1/notifications/FR")
    assert dict(asked.url.params) == {"sourceSystemId": "DefaultSystemERP", "taxId": "303265045", "processType": "0",
                                      "page": "1", "perPage": "1"}
    assert "x-idempotency-key" not in asked.headers, "«Don't send idempotency keys using other methods»"


def test_the_former_way_of_writing_it():
    """Con la forma della 0.12 il motivo lo dice la prima chiamata, e un indirizzo di altri resta di altri."""
    wire = ScriptedWire(ok({"id": "1", "status": "sent"}))
    config = TransportConfig(name="sovos", api_key="gettone", base_url=LIVE, wire=wire, sandbox=False)
    transport = get_transport("hub", config)
    with pytest.raises(ProviderError, match="company_id") as told:
        run(transport.transmit(*GERMAN))
    assert not isinstance(told.value, ProviderConfigError) and wire.seen == []
    elsewhere = get_transport("hub", replace(config, base_url="https://hub.example/api"))
    run(elsewhere.transmit(*GERMAN))
    assert not isinstance(elsewhere, SovosTransport) and wire.calls == ["POST /api/invoices"]
