"""Esker prende una fattura francese, e un invio dall'esito sconosciuto si ritrova.

Le richieste e le risposte sono quelle delle pagine sotto
https://doc.esker.com/eskerondemand/cv_ly/en/manager/Content/, lette il 2026-12-26: ``REST/POST_token.html``,
``REST/PDP/Flow API/v1.3.0/`` (Overview, POST_frb2b_v1_flows, POST_frb2b_v1_flows_search), e
``Processes/PDP/ComplianceChecks.html``. La forma delle due parti è quella dello swagger della norma XP Z12-013.
La fattura è ``UC1_F202500003_00-INV_20250701_EN16931_UBL_Commentee.xml``, ridotta all'osso, di
https://github.com/fnfempe/France_RFE. Stati, ricezione e risposte sono in ``test_adapter_esker_after.py``.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from contract_tools import form, parts
from einvoice import Invoice
from einvoice.errors import (
    CredentialsRejected,
    DocumentRejected,
    OutcomeUnknown,
    ProviderConfigError,
    ProviderError,
    ProviderUnreachable,
    RateLimited,
    SandboxUnavailable,
    ValidationError,
)
from einvoice.formats.base import RenderedDocument
from einvoice.parsing import parse_invoice
from einvoice.transport import TransportConfig, get_transport, transport_for_provider
from einvoice.transport.adapters.esker import EskerTransport
from wire_tools import ScriptedWire, lost, ok, sale

LIVE = "https://fr8.pdp-esker.fr"
FLOWS = "/api/frb2b/flow-service/v1/flows"
APP = {"client_id": "chiave-1", "client_secret": "segreto"}
NOW = datetime(2025, 7, 2, 9, 0, tzinfo=UTC)
#: L'esempio di POST_token: ``expires_in`` è 3000, cioè 50 minuti.
TOKEN = ok({"access_token": "gettone", "expires_in": 3000, "token_type": "Bearer", "scope": "EskerApi"})
FLOW = "a1b2c3d4-0000-4000-8000-1234567890ab"
#: Le note che la riforma vuole, nel modo di una UBL.
_NOTES = {"PMD": "Pénalité : trois fois le taux d'intérêt légal.", "PMT": "Indemnité forfaitaire : 40 €.",
          "AAB": "Pas d'escompte."}


def _ubl_party(role: str, address: str, name: str, siren: str, vat: str) -> str:
    return f"""<cac:{role}><cac:Party><cbc:EndpointID schemeID="0225">{address}</cbc:EndpointID>
<cac:PostalAddress><cbc:StreetName>35 rue d'ici</cbc:StreetName><cbc:CityName>PARIS</cbc:CityName>
<cbc:PostalZone>75018</cbc:PostalZone><cac:Country><cbc:IdentificationCode>FR</cbc:IdentificationCode></cac:Country>
</cac:PostalAddress><cac:PartyTaxScheme><cbc:CompanyID>{vat}</cbc:CompanyID><cac:TaxScheme><cbc:ID>VAT</cbc:ID>
</cac:TaxScheme></cac:PartyTaxScheme><cac:PartyLegalEntity><cbc:RegistrationName>{name}</cbc:RegistrationName>
<cbc:CompanyID schemeID="0002">{siren}</cbc:CompanyID></cac:PartyLegalEntity></cac:Party></cac:{role}>"""


_S20 = """<cbc:ID>S</cbc:ID><cbc:Percent>20.00</cbc:Percent><cac:TaxScheme><cbc:ID>VAT</cbc:ID></cac:TaxScheme>"""
UBL = f"""<?xml version="1.0" encoding="UTF-8"?>
<Invoice xmlns="urn:oasis:names:specification:ubl:schema:xsd:Invoice-2"
 xmlns:cac="urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2"
 xmlns:cbc="urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2">
<cbc:CustomizationID>urn:cen.eu:en16931:2017</cbc:CustomizationID><cbc:ProfileID>S1</cbc:ProfileID>
<cbc:ID>F202500003</cbc:ID><cbc:IssueDate>2025-07-01</cbc:IssueDate><cbc:DueDate>2025-07-31</cbc:DueDate>
<cbc:InvoiceTypeCode>380</cbc:InvoiceTypeCode>
{"".join(f"<cbc:Note>#{code}#{text}</cbc:Note>" for code, text in _NOTES.items())}
<cbc:DocumentCurrencyCode>EUR</cbc:DocumentCurrencyCode>
{_ubl_party("AccountingSupplierParty", "100000009_STATUTS", "LE VENDEUR", "100000009", "FR88100000009")}
{_ubl_party("AccountingCustomerParty", "200000008", "LE CLIENT", "200000008", "FR37200000008")}
<cac:TaxTotal><cbc:TaxAmount currencyID="EUR">2000.00</cbc:TaxAmount><cac:TaxSubtotal>
<cbc:TaxableAmount currencyID="EUR">10000.00</cbc:TaxableAmount><cbc:TaxAmount currencyID="EUR">2000.00</cbc:TaxAmount>
<cac:TaxCategory>{_S20}</cac:TaxCategory></cac:TaxSubtotal></cac:TaxTotal>
<cac:LegalMonetaryTotal><cbc:LineExtensionAmount currencyID="EUR">10000.00</cbc:LineExtensionAmount>
<cbc:TaxExclusiveAmount currencyID="EUR">10000.00</cbc:TaxExclusiveAmount>
<cbc:TaxInclusiveAmount currencyID="EUR">12000.00</cbc:TaxInclusiveAmount>
<cbc:PayableAmount currencyID="EUR">12000.00</cbc:PayableAmount></cac:LegalMonetaryTotal>
<cac:InvoiceLine><cbc:ID>1</cbc:ID><cbc:InvoicedQuantity unitCode="HUR">250</cbc:InvoicedQuantity>
<cbc:LineExtensionAmount currencyID="EUR">10000.00</cbc:LineExtensionAmount><cac:Item><cbc:Name>SERVICE_FOURNI1</cbc:Name>
<cac:ClassifiedTaxCategory>{_S20}</cac:ClassifiedTaxCategory></cac:Item>
<cac:Price><cbc:PriceAmount currencyID="EUR">40.00</cbc:PriceAmount></cac:Price></cac:InvoiceLine>
</Invoice>
"""


def _cii_party(role: str, address: str, name: str, siren: str) -> str:
    return f"""<ram:{role}><ram:Name>{name}</ram:Name><ram:SpecifiedLegalOrganization>
<ram:ID schemeID="0002">{siren}</ram:ID></ram:SpecifiedLegalOrganization><ram:PostalTradeAddress>
<ram:CountryID>FR</ram:CountryID></ram:PostalTradeAddress><ram:URIUniversalCommunication>
<ram:URIID schemeID="0225">{address}</ram:URIID></ram:URIUniversalCommunication></ram:{role}>"""


#: La stessa fattura in CII, con ciò che la piattaforma controlla.
CII = f"""<?xml version="1.0" encoding="UTF-8"?>
<rsm:CrossIndustryInvoice xmlns:rsm="urn:un:unece:uncefact:data:standard:CrossIndustryInvoice:100"
 xmlns:ram="urn:un:unece:uncefact:data:standard:ReusableAggregateBusinessInformationEntity:100"
 xmlns:udt="urn:un:unece:uncefact:data:standard:UnqualifiedDataType:100"><rsm:ExchangedDocumentContext>
<ram:BusinessProcessSpecifiedDocumentContextParameter><ram:ID>S1</ram:ID></ram:BusinessProcessSpecifiedDocumentContextParameter>
<ram:GuidelineSpecifiedDocumentContextParameter><ram:ID>urn:cen.eu:en16931:2017</ram:ID></ram:GuidelineSpecifiedDocumentContextParameter>
</rsm:ExchangedDocumentContext><rsm:ExchangedDocument><ram:ID>F202500003</ram:ID><ram:TypeCode>380</ram:TypeCode>
<ram:IssueDateTime><udt:DateTimeString format="102">20250701</udt:DateTimeString></ram:IssueDateTime>
{"".join(f"<ram:IncludedNote><ram:Content>{text}</ram:Content><ram:SubjectCode>{code}</ram:SubjectCode></ram:IncludedNote>"
         for code, text in _NOTES.items())}
</rsm:ExchangedDocument><rsm:SupplyChainTradeTransaction><ram:ApplicableHeaderTradeAgreement>
{_cii_party("SellerTradeParty", "100000009_STATUTS", "LE VENDEUR", "100000009")}
{_cii_party("BuyerTradeParty", "200000008", "LE CLIENT", "200000008")}
</ram:ApplicableHeaderTradeAgreement><ram:ApplicableHeaderTradeDelivery/><ram:ApplicableHeaderTradeSettlement>
<ram:InvoiceCurrencyCode>EUR</ram:InvoiceCurrencyCode><ram:ApplicableTradeTax>
<ram:CalculatedAmount>2000.00</ram:CalculatedAmount><ram:TypeCode>VAT</ram:TypeCode><ram:BasisAmount>10000.00</ram:BasisAmount>
<ram:CategoryCode>S</ram:CategoryCode><ram:RateApplicablePercent>20.00</ram:RateApplicablePercent></ram:ApplicableTradeTax>
<ram:SpecifiedTradeSettlementHeaderMonetarySummation><ram:LineTotalAmount>10000.00</ram:LineTotalAmount>
<ram:TaxBasisTotalAmount>10000.00</ram:TaxBasisTotalAmount><ram:TaxTotalAmount currencyID="EUR">2000.00</ram:TaxTotalAmount>
<ram:GrandTotalAmount>12000.00</ram:GrandTotalAmount><ram:DuePayableAmount>12000.00</ram:DuePayableAmount>
</ram:SpecifiedTradeSettlementHeaderMonetarySummation></ram:ApplicableHeaderTradeSettlement>
</rsm:SupplyChainTradeTransaction></rsm:CrossIndustryInvoice>
"""
MODEL = parse_invoice(UBL.encode())


def changed(text: str, *pairs: tuple[str, str]) -> bytes:
    """La fattura con altri pezzi al posto dei suoi."""
    for before, after in pairs:
        assert before in text, before
        text = text.replace(before, after)
    return text.encode()


def invoice(content: str | bytes = UBL, name: str = "F202500003.xml") -> tuple[RenderedDocument, Invoice]:
    """Gli argomenti di ``transmit``."""
    content = content.encode() if isinstance(content, str) else content
    return RenderedDocument("ubl", content, "application/xml", name), MODEL


def _esker(*replies: Any, environment: str = "production", **given: Any) -> tuple[Any, ScriptedWire]:
    wire = ScriptedWire(TOKEN, *replies)
    wire.now = lambda: NOW  # type: ignore[attr-defined]
    return transport_for_provider("esker", environment=environment, wire=wire, **{"extra": APP, **given}), wire


def flow(key: str = FLOW, **changes: Any) -> dict[str, Any]:
    """Un flusso, come lo danno POST flows/search e GET flows/{flowId}."""
    return {"submittedAt": "2025-07-01T13:10:00.000Z", "updatedAt": "2025-07-01T13:10:04.000Z", "flowId": key,
            "trackingId": "", "name": "F202500003.xml", "flowType": "CustomerInvoice", "flowDirection": "Out",
            "flowSyntax": "UBL", "flowProfile": "Basic", "processingRule": "B2B", "processingRuleSource": "Computed",
            "acknowledgement": {"status": "Ok", "details": []}, **changes}


def refused(code: str, message: str = "string", status: str = "Error") -> dict[str, Any]:
    """L'esito di un flusso che la piattaforma non ha preso."""
    return {"status": status, "details": [
        {"level": "Error", "item": "string", "reasonCode": code, "reasonMessage": message}]}


def found(*flows: dict[str, Any], total: int | None = None, **more: Any) -> httpx.Response:
    """La risposta di una ricerca: «206 … the total number of results exceeds the limit»."""
    total = len(flows) if total is None else total
    return ok({"total": total, "limit": 100, "filters": {}, "results": list(flows), **more},
              200 if total <= len(flows) else 206)


def taken(**changes: Any) -> httpx.Response:
    """L'esempio della risposta 202."""
    return ok({"flowId": FLOW, "submittedAt": "2026-09-03T15:33:11.232Z", "trackingId": "string",
               "name": "F202500003.xml", "flowSyntax": "UBL", "flowProfile": "Basic", "processingRule": "B2B",
               "sha256": "string", **changes}, 202)


def said(status: int, code: str | None, message: str | None = None, **headers: str) -> httpx.Response:
    """Il corpo di un errore."""
    return ok({"errorMessage": message, "errorCode": code}, status, **headers)


def run(work: Any) -> Any:
    return asyncio.run(work)


# ── l'invio ────────────────────────────────────────────────────────────────


def test_the_token_and_the_invoice_go_as_the_pages_say():
    """«grant_type=client_credentials&client_id=<api key identifier>&client_secret=<api key>», poi ``flowInfo`` e
    ``file``. «trackingId … Maximum length: 64 characters», «sha256 … is checked once received»."""
    transport, wire = _esker(taken())
    result = run(transport.transmit(*invoice()))
    signed, sent = wire.seen
    assert (signed.method, str(signed.url)) == ("POST", f"{LIVE}/api/v1/token")
    assert form(signed) == {"grant_type": "client_credentials", **APP} and "authorization" not in signed.headers
    assert (sent.method, str(sent.url)) == ("POST", f"{LIVE}{FLOWS}")
    assert sent.headers["authorization"] == "Bearer gettone"
    told = parts(sent)
    assert set(told) == {"flowInfo", "file"}
    assert (told["file"].filename, told["file"].kind, told["file"].content) == (
        "F202500003.xml", "application/xml", UBL.encode())
    about = json.loads(told["flowInfo"].content)
    assert told["flowInfo"].kind == "application/json" and 0 < len(about.pop("trackingId")) <= 64
    assert about == {"name": "F202500003.xml", "flowSyntax": "UBL",
                     "sha256": hashlib.sha256(UBL.encode()).hexdigest()}
    assert (result.status, result.provider_id, result.environment) == ("submitted", FLOW, "production")
    assert result.raw["submittedAt"] == "2026-09-03T15:33:11.232Z"


def test_the_other_syntaxes():
    """«CII (invoice), UBL (invoice), Factur-X (invoice)»: di un PDF conta la fattura che porta."""
    pdf = (b"%PDF-1.7\n1 0 obj\n<< /Type /EmbeddedFile >>\nstream\n" + CII.encode() + b"\nendstream\nendobj\n%%EOF\n")
    for content, name, syntax, kind in ((CII.encode(), "f.xml", "CII", "application/xml"),
                                        (pdf, "f.pdf", "Factur-X", "application/pdf")):
        transport, wire = _esker(taken())
        run(transport.transmit(*invoice(content, name)))
        told = parts(wire.seen[-1])
        assert json.loads(told["flowInfo"].content)["flowSyntax"] == syntax
        assert (told["file"].filename, told["file"].kind, told["file"].content) == (name, kind, content)


def test_what_the_caller_adds_does_not_touch_what_identifies_the_flow():
    """``flowProfile``: «Basic, CIUS, ExtendedCTCFR, Undefined». Chi ha più organizzazioni manda ``Organization-Id``."""
    extra = {**APP, "headers": {"Organization-Id": "org-7"},
             "extra_fields": {"flowProfile": "CIUS", "trackingId": "mio", "sha256": "mio"}}
    transport, wire = _esker(taken(), extra=extra)
    run(transport.transmit(*invoice()))
    about = json.loads(parts(wire.seen[1])["flowInfo"].content)
    assert about["flowProfile"] == "CIUS" and "mio" not in about.values()
    assert wire.seen[1].headers["organization-id"] == "org-7"


def test_a_file_that_is_no_invoice_stays_here():
    transport, wire = _esker()
    for content in (b"%PDF-1.7\n%%EOF", b"<a/>", sale()[0].content):
        with pytest.raises(ValidationError):
            run(transport.transmit(*invoice(content)))
    assert wire.seen == []


#: Che cosa manca, e come si dice. «A rejected invoice number cannot be used again».
_LACKING = [
    ("cadre", "BR-FR-08", "<cbc:ProfileID>S1<", "<cbc:ProfileID>urn:fdc:peppol.eu:2017:poacc:billing:01:1.0<",
     "<ram:ID>S1</ram:ID>", "<ram:ID>urn:altro</ram:ID>"),
    ("number", "BR-FR-01", "<cbc:ID>F202500003<", "<cbc:ID>F 2025/0003<", "<ram:ID>F202500003<", "<ram:ID>F 3<"),
    ("PMD", "BR-FR-05", "#PMD#", "", "<ram:SubjectCode>PMD<", "<ram:SubjectCode>REG<"),
    ("PMT", "BR-FR-05", "#PMT#", "", "<ram:SubjectCode>PMT<", "<ram:SubjectCode>REG<"),
    ("AAB", "BR-FR-05", "#AAB#", "", "<ram:SubjectCode>AAB<", "<ram:SubjectCode>REG<"),
    ("SIREN", "BR-FR-10", 'schemeID="0002">100000009<', 'schemeID="0009">100000009<',
     'schemeID="0002">100000009<', 'schemeID="0009">100000009<'),
    ("sender", "0225", 'schemeID="0225">100000009_', 'schemeID="0009">100000009_',
     'schemeID="0225">100000009_', 'schemeID="0009">100000009_'),
    ("recipient", "BR-FR-12", 'schemeID="0225">200000008<', 'schemeID="0225"><',
     'schemeID="0225">200000008<', 'schemeID="0225"><'),
]


@pytest.mark.parametrize("environment", ["production", "sandbox"])
@pytest.mark.parametrize(("rule", "ubl", "cii"), [
    pytest.param(rule, (before, after), (cii_before, cii_after), id=name)
    for name, rule, before, after, cii_before, cii_after in _LACKING])
def test_what_the_french_rules_refuse_does_not_leave(rule, ubl, cii, environment):
    given = {"confirm_test_credentials": True} if environment == "sandbox" else {}
    for text, pair in ((UBL, ubl), (CII, cii)):
        transport, wire = _esker(taken(), environment=environment, **given)
        with pytest.raises(ValidationError, match=rule) as told:
            run(transport.transmit(*invoice(changed(text, pair))))
        assert wire.seen == [] and "100000009" not in str(told.value) and "F202500003" not in str(told.value)


@pytest.mark.parametrize("pairs", [
    (("<cbc:IdentificationCode>FR<", "<cbc:IdentificationCode>IT<"), ("#PMD#", "")),
    (("#AAB#", "#BAR#OUTOFSCOPE</cbc:Note><cbc:Note>"), ("<cbc:ProfileID>S1<", "<cbc:ProfileID>altro<"))],
    ids=["seller-abroad", "out-of-scope"])
def test_the_rules_are_not_for_everyone(pairs):
    """«Checks are only applied to invoices whose seller is located in France», e non a «OUTOFSCOPE»."""
    transport, wire = _esker(taken())
    assert run(transport.transmit(*invoice(changed(UBL, *pairs)))).provider_id == FLOW and len(wire.seen) == 2


def test_a_self_billed_invoice_is_sent_by_who_buys():
    """L'indirizzo francese serve a chi manda: in un'autofattura è chi compra."""
    billed = (("<cbc:InvoiceTypeCode>380<", "<cbc:InvoiceTypeCode>389<"),)
    transport, _wire = _esker(taken())
    run(transport.transmit(*invoice(changed(UBL, *billed, ('schemeID="0225">100000009_', 'schemeID="9957">FR8810_')))))
    with pytest.raises(ValidationError, match="di chi compra"):
        run(transport.transmit(*invoice(changed(UBL, *billed, ('schemeID="0225">200000008', 'schemeID="9957">FR37')))))


# ── ciò che va storto ──────────────────────────────────────────────────────


def test_a_receipt_without_the_flow():
    transport, _wire = _esker(taken(flowId=""))
    with pytest.raises(OutcomeUnknown, match="Cercarlo") as told:
        run(transport.transmit(*invoice()))
    assert told.value.raw["submittedAt"] == "2026-09-03T15:33:11.232Z"


def test_a_lost_answer():
    """Persa quella del token non è partito niente; persa quella dell'invio non si sa, e non si ripete da sé."""
    wire = ScriptedWire(lost(), lost(), lost(), lost())
    transport = transport_for_provider("esker", environment="production", wire=wire, extra=APP)
    with pytest.raises(ProviderUnreachable):
        run(transport.transmit(*invoice()))
    assert set(wire.calls) == {"POST /api/v1/token"}
    transport, wire = _esker(lost())
    with pytest.raises(OutcomeUnknown):
        run(transport.transmit(*invoice()))
    assert wire.calls == ["POST /api/v1/token", f"POST {FLOWS}"]


@pytest.mark.parametrize(("status", "code", "kind"), [
    (400, "BAD_REQUEST", DocumentRejected), (403, "FORBIDDEN_ACCESS", CredentialsRejected),
    (429, "TOO_MANY_REQUESTS", RateLimited), (500, "INTERNAL_ERROR", OutcomeUnknown),
    (503, "RESOURCE_ERROR", ProviderUnreachable)])
def test_a_refusal_says_what_esker_says(status, code, kind):
    """«{"errorMessage": "Bad request. …", "errorCode": "BAD_REQUEST"}»."""
    transport, wire = _esker(said(status, code, "The request is invalid."))
    with pytest.raises(kind) as told:
        run(transport.transmit(*invoice()))
    assert type(told.value) is kind and f"{code}: The request is invalid." in str(told.value) and len(wire.seen) == 2


def test_credentials_that_are_wrong():
    """Il 401 dell'accesso ha «errorMessage: null»."""
    wire = ScriptedWire(said(401, "UNAUTHORIZED"))
    transport = transport_for_provider("esker", environment="production", wire=wire, extra=APP)
    with pytest.raises(CredentialsRejected) as told:
        run(transport.transmit(*invoice()))
    assert "segreto" not in str(told.value) and wire.calls == ["POST /api/v1/token"]


def test_an_expired_token_is_renewed():
    """«If you receive an HTTP error status code 401, you have to authenticate again»."""
    transport, wire = _esker(said(401, "UNAUTHORIZED"), ok({"access_token": "nuovo", "expires_in": 3000}), taken())
    assert run(transport.transmit(*invoice())).provider_id == FLOW
    assert wire.calls == ["POST /api/v1/token", f"POST {FLOWS}"] * 2
    assert wire.seen[-1].headers["authorization"] == "Bearer nuovo"


# ── ritrovare un invio ─────────────────────────────────────────────────────


def _tracked(request: httpx.Request) -> str:
    return str(json.loads(parts(request)["flowInfo"].content)["trackingId"])


def test_a_lost_invoice_is_found_by_its_tracking_identifier():
    """Lo stesso file ha sempre lo stesso ``trackingId``, anche in un altro processo."""
    transport, wire = _esker(lost())
    with pytest.raises(OutcomeUnknown) as told:
        run(transport.transmit(*invoice()))
    key = _tracked(wire.seen[-1])
    again, asked = _esker(found(flow(trackingId=key), flow("di-un-altro", trackingId="altro")))
    recovery = run(again.recover(*invoice(), raw=told.value.raw))
    assert (recovery.state, recovery.result.provider_id) == ("received", FLOW)
    assert (asked.calls[1], asked.body()) == (f"POST {FLOWS}/search", {"limit": 100, "where": {"trackingId": key}})
    other, seen = _esker(taken())
    run(other.transmit(*invoice(changed(UBL, ("F202500003", "F202500004")))))
    assert _tracked(seen.seen[-1]) != key


def test_the_flow_that_was_taken_is_the_good_one():
    """Mandata due volte, la seconda è respinta: «The status of the original invoice is not affected»."""
    transport, wire = _esker(lost())
    with pytest.raises(OutcomeUnknown):
        run(transport.transmit(*invoice()))
    key = _tracked(wire.seen[-1])
    copy = flow("la-copia", trackingId=key, acknowledgement=refused("AlreadyExistingFlow"))
    transport, _wire = _esker(found(copy, flow(trackingId=key)), found(copy))
    assert run(transport.recover(*invoice())).result.provider_id == FLOW
    assert run(transport.recover(*invoice())).result.provider_id == "la-copia", "è lui, e lo stato dirà perché"


def test_a_flow_that_is_not_there_can_be_sent_again():
    transport, _wire = _esker(found())
    recovery = run(transport.recover(*invoice()))
    assert (recovery.state, recovery.safe_to_resend) == ("unknown", True)


def test_a_search_that_does_not_answer_says_nothing():
    """Un elenco che non arriva non è un elenco vuoto."""
    for reply in (ok({"total": 0}), ok({"results": [{"name": "senza identificativo"}]})):
        transport, _wire = _esker(reply)
        with pytest.raises(ProviderError):
            run(transport.recover(*invoice()))
    transport, wire = _esker(lost(), said(503, "RESOURCE_ERROR"), found())
    assert run(transport.recover(*invoice())).state == "unknown"
    assert wire.calls[1:] == [f"POST {FLOWS}/search"] * 3, "una ricerca non scrive niente, e si ripete"


# ── l'accesso, gli ambienti, la forma della 0.12 ───────────────────────────


def test_the_access_is_tried_with_a_search():
    """L'``healthcheck`` non dice se le credenziali vanno: «Checks whether the API service is up and running»."""
    transport, wire = _esker(found(flow(), total=40))
    assert run(transport.check_access()) is True
    assert wire.calls[1:] == [f"POST {FLOWS}/search"] and wire.body() == {
        "limit": 1, "where": {"flowType": ["SupplierInvoice", "CustomerInvoice"], "flowDirection": ["In"]}}


def test_the_test_account_is_at_the_same_address():
    """«(For QA and PROD environments) Set the URI of the PA API to https://fr8.pdp-esker.fr/api/v1»: che il conto
    sia di prova lo dice chi chiama."""
    with pytest.raises(SandboxUnavailable, match="confirm_test_credentials"):
        run(_esker(environment="sandbox")[0].check_access())
    transport, wire = _esker(taken(), environment="sandbox", confirm_test_credentials=True)
    result = run(transport.transmit(*invoice()))
    assert str(wire.seen[1].url) == f"{LIVE}{FLOWS}" and (result.environment, result.real) == ("sandbox", False)


def test_what_is_missing_is_said_at_once():
    with pytest.raises(ProviderConfigError, match="client_secret"):
        transport_for_provider("esker", environment="production", extra={"client_id": "chiave-1"})


def test_the_former_way_of_writing_it():
    """Nella forma della 0.12 vale l'indirizzo della scheda, e quello di altri resta di altri."""
    wire = ScriptedWire(TOKEN, taken())
    config = TransportConfig(name="esker", wire=wire, sandbox=False, extra=APP)
    transport = get_transport("hub", config)
    assert isinstance(transport, EskerTransport) and run(transport.transmit(*invoice())).provider_id == FLOW
    assert str(wire.seen[1].url) == f"{LIVE}{FLOWS}"
    wire = ScriptedWire(ok({"id": "7"}))
    transport = get_transport("hub", TransportConfig(
        name="esker", api_key="chiave", base_url="https://hub.example/api", wire=wire, sandbox=False))
    assert not isinstance(transport, EskerTransport)
    assert run(transport.transmit(*invoice())).provider_id == "7" and wire.seen[0].url.host == "hub.example"
