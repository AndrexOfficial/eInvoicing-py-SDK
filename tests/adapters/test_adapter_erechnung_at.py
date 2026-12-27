"""e-Rechnung.gv.at, contro le pagine del portale e i suoi due WSDL.

Lette il 2026-12-26: https://www.erechnung.gv.at/erb/en_GB/tec_delivery_ws (la busta d'esempio, le impostazioni, gli
stati HTTP), https://www.erechnung.gv.at/erb/en_GB/tec_test_ws (``test="true"``), gli allegati e il formato UBL
(``content_attachments``, ``tec_formats_ubl``), ``erb-in-invoice-201.wsdl`` ed ``erb-out-invoice-callback-100.wsdl``.
La fattura ha i dati dell'esempio ``example-peppol-ubl.xml``.
"""
from __future__ import annotations

import asyncio
import base64
from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from xml.etree import ElementTree as ET

import httpx
import pytest

from einvoice import (
    Address,
    AllowanceCharge,
    Attachment,
    BankAccount,
    DocumentReference,
    Invoice,
    LineItem,
    Party,
    Payment,
    get_renderer,
)
from einvoice.errors import (
    CredentialsRejected,
    DocumentRejected,
    NotSupported,
    OutcomeUnknown,
    ProviderConfigError,
    ProviderError,
    ProviderUnreachable,
    ValidationError,
)
from einvoice.lifecycle import InvoiceState
from einvoice.transport import TransportConfig, transport_for_provider
from einvoice.transport.adapters.erechnung_at import ErechnungAtTransport
from wire_tools import ScriptedWire, lost

LIVE, TEST = "https://txm.portal.at/at.gv.bmf.erb/V2", "https://txm.portal.at/at.gv.bmf.erb.test/V2"
SOAP = "{http://schemas.xmlsoap.org/soap/envelope/}"
WSSE = "{http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd}"
IN = "{http://erb.eproc.brz.gv.at/ws/invoicedelivery/201306/}"
NOON = datetime(2026, 12, 26, 11, 0, tzinfo=UTC)
CREDENTIALS = {"username": "your_username", "password": "your_password"}
CALLBACK = "https://erp.example.com:44300/erechnung/3f9c"
PDF = b"%PDF-1.7\n%%EOF\n"
SELLER = Party(name="Mustermann GmbH", vat_number="ATU13585627", country_code="AT", tax_code="11011011",
               email="test@example.org", address=Address("Hauptstraße 10", "8010", "Graz", country="AT"))
BUYER = Party(name="Bundesrechenzentrum GmbH", vat_number="ATU37866403", country_code="AT",
              address=Address("Hintere Zollamtsstraße 4", "1030", "Wien", country="AT"))


class _Wire(ScriptedWire):
    """Un filo con l'orologio fermo."""

    @staticmethod
    def now() -> datetime:
        return NOON


def run(work: Any) -> Any:
    return asyncio.run(work)


def bill(renderer: str = "ubl", **changes: Any) -> Any:
    """La fattura d'esempio e il suo file: gli argomenti di ``transmit``."""
    invoice = Invoice(**{
        "number": "ERB_UBL_INVOICE_001", "date": date(2023, 1, 13), "seller": SELLER, "buyer": BUYER,
        "lines": [LineItem("Abrechnung", 7, 400, 20, "DAY"), LineItem("Whatsoever", -3, 500, 20, "DAY")],
        "allowances_charges": [AllowanceCharge(is_charge=True, amount=Decimal("50"), reason="Insurance", vat_rate=20)],
        "references": [DocumentReference("order", "Z01:111599")],
        "payments": [Payment(due_date=date(2023, 2, 1),
                             account=BankAccount("AT611904300234573201", bic="TUVTAT21", holder="AccountName"))],
        **changes})
    return get_renderer(renderer).render(invoice), invoice


def portal(*replies: Any, environment: str | None = "sandbox", **given: Any) -> Any:
    return transport_for_provider("erechnung_at", wire=_Wire(*replies), environment=environment,
                                  **{**CREDENTIALS, **given})


def _seen(transport: Any) -> list[httpx.Request]:
    return transport._gate.inner.seen


def _asked(transport: Any) -> ET.Element:
    """``deliverInvoiceInvoiceInput`` dell'ultima chiamata."""
    return ET.fromstring(_seen(transport)[-1].content).find(f"{SOAP}Body/{IN}deliverInvoiceInvoiceInput")


def soap(inside: str, status: int = 200) -> httpx.Response:
    return httpx.Response(status, headers={"Content-Type": "text/xml;charset=UTF-8"}, content=(
        '<?xml version="1.0" encoding="UTF-8"?><S:Envelope xmlns:S="http://schemas.xmlsoap.org/soap/envelope/">'
        f"<S:Body>{inside}</S:Body></S:Envelope>").encode())


def output(inside: str) -> httpx.Response:
    """``deliverInvoiceInvoiceOutput``: arriva con HTTP 200 anche quando la fattura è rifiutata (manuale, p. 36)."""
    return soap(f'<ns2:deliverInvoiceInvoiceOutput xmlns:ns2="{IN[1:-1]}">{inside}</ns2:deliverInvoiceInvoiceOutput>')


#: ``DeliverySuccessType``, con tutti i campi che ha.
TAKEN = output(
    "<ns2:Success><ns2:DocumentID>4711</ns2:DocumentID><ns2:SupplierID>11011011</ns2:SupplierID>"
    "<ns2:SupplierEmail>test@example.org</ns2:SupplierEmail>"
    "<ns2:SupplierInvoiceNumber>ERB_UBL_INVOICE_001</ns2:SupplierInvoiceNumber><ns2:OrderID>Z01:111599</ns2:OrderID>"
    "</ns2:Success>")


def _fault(code: str, *said: str) -> httpx.Response:
    told = "".join(f"<m:Message>{one}</m:Message>" for one in said)
    return soap(f"<S:Fault><faultcode>S:{code}</faultcode><faultstring>Error</faultstring><detail>"
                f'<m:deliverInvoiceInvoiceFault xmlns:m="{IN[1:-1]}">{told}</m:deliverInvoiceInvoiceFault></detail>'
                "</S:Fault>", 500)


# ── la chiamata ────────────────────────────────────────────────────────────


def test_the_call_is_the_example_of_the_page():
    """La busta di «Authentification», e le «Notes» sulla forma: una riga, nessun'altra intestazione, niente BasicAuth."""
    transport = portal(TAKEN, password=" your_password ")
    rendered, invoice = bill()
    sent = run(transport.transmit(rendered, invoice))
    request, = _seen(transport)
    assert (request.method, str(request.url)) == ("POST", TEST)
    assert request.headers["Content-Type"].startswith("text/xml") and request.headers["SOAPAction"] == '"deliverInvoice"'
    assert "Authorization" not in request.headers and "Transfer-Encoding" not in request.headers
    assert request.content.startswith(b'<?xml version="1.0" encoding="UTF-8"?><env:Envelope ')
    assert b"\n" not in request.content and b"<wsse:Password>your_password</wsse:Password>" in request.content
    header, body = ET.fromstring(request.content)
    assert header.tag == f"{SOAP}Header" and [one.tag for one in header] == [f"{WSSE}Security"]
    token, = header[0]
    assert token.tag == f"{WSSE}UsernameToken" and [(one.tag, one.text, one.attrib) for one in token] == [
        (f"{WSSE}Username", "your_username", {}), (f"{WSSE}Password", "your_password", {})]
    asked, = body
    assert asked.tag == f"{IN}deliverInvoiceInvoiceInput" and [one.tag for one in asked] == [f"{IN}Invoice", f"{IN}Settings"]
    assert asked[0].attrib == {"encoding": "UTF-8"} and base64.b64decode(asked[0].text) == rendered.content
    assert asked[1].attrib == {"test": "false"} and len(asked[1]) == 0
    assert (sent.status, sent.provider_id, sent.transmitted) == ("submitted", "4711", None)
    assert sent.raw["OrderID"] == "Z01:111599" and "per email" in sent.message


def test_where_the_outcome_goes():
    """``DeliverySettingsType``: ``Callback`` viene prima di ``EmailSettings``, e la sua versione è «100»."""
    transport = portal(TAKEN, extra={"callback_url": f"{CALLBACK}?a=1&b=2", "email": "erp@example.org",
                                     "language": "en"}, environment="production")
    sent = run(transport.transmit(*bill()))
    assert str(_seen(transport)[0].url) == LIVE
    settings = _asked(transport)[-1]
    assert settings.attrib == {"test": "false", "language": "en"}
    callback, email = settings
    assert (callback.tag, callback.attrib) == (f"{IN}Callback", {"url": f"{CALLBACK}?a=1&b=2", "version": "100"})
    assert email.tag == f"{IN}EmailSettings" and [(one.tag, one.text) for one in email] == [
        (f"{IN}AlternateResponseEmail", "erp@example.org")]
    assert "extra['callback_url']" in sent.message


@pytest.mark.parametrize("extra", [
    {"callback_url": "https://erp.example.com/erechnung"}, {"callback_url": "https://erp.example.com:443/erechnung"},
    {"callback_url": "http://erp.example.com:8080/erechnung"}, {"callback_url": "https://erp.example.com:44400/"},
    {"callback_url": "https://erp.example.com:port/"}, {"language": "it"}, {"email": "nessuna"}])
def test_an_option_that_would_lose_the_outcome_stops_at_once(extra):
    """Le porte sono quelle della pagina: 8080, 8412, 44300-44399, 58700-58799. Un indirizzo email sbagliato fa
    rifiutare la fattura."""
    with pytest.raises(ProviderConfigError, match=next(iter(extra))):
        portal(extra=extra)


@pytest.mark.parametrize("port", [8080, 8412, 44300, 44399, 58700, 58799])
def test_the_ports_of_the_callback(port):
    assert portal(extra={"callback_url": f"https://erp.example.com:{port}/"})


# ── il file e gli allegati ─────────────────────────────────────────────────


def test_attachments_travel_beside_the_invoice():
    """«Embedded attachments»: quelli dentro la UBL valgono solo da Peppol. Un XML vuole la sua codifica."""
    note = '<?xml version="1.0" encoding="iso-8859-1"?><Stück/>'.encode("latin-1")
    transport = portal(TAKEN)
    run(transport.transmit(*bill(attachments=[
        Attachment("Lieferschein «5» & Co.pdf", PDF, "application/pdf"), Attachment("../notiz.XML", note, "text/xml")])))
    first, second = [one for one in _asked(transport) if one.tag == f"{IN}EmbeddedAttachment"]
    assert first.attrib == {"name": "Lieferschein «5» & Co.pdf"} and base64.b64decode(first.text) == PDF
    assert second.attrib == {"name": "notiz.XML", "encoding": "ISO-8859-1"} and base64.b64decode(second.text) == note
    assert [one.tag for one in _asked(transport)][-1] == f"{IN}Settings"


@pytest.mark.parametrize("attachments, why", [
    ([Attachment("ok.pdf", PDF), Attachment("foto.jpg", b"\xff\xd8", "image/jpeg")], "l'allegato 2"),
    ([Attachment("senza-formato", PDF, "application/pdf")], "l'allegato 1"),
    ([Attachment(f"{n}.pdf", PDF) for n in range(201)], "200 allegati"),
    ([Attachment("grande.pdf", PDF + b"0" * 6_000_000)], "15 MB")])
def test_an_attachment_the_portal_does_not_take(attachments, why):
    """«If an invalid attachment is transmitted so the entire invoice is rejected»: non parte niente."""
    transport = portal()
    with pytest.raises(ValidationError, match=why) as refused:
        run(transport.transmit(*bill(attachments=attachments)))
    assert _seen(transport) == [] and "foto" not in str(refused.value) and "grande" not in str(refused.value)


def test_only_a_ubl_with_its_declaration():
    transport = portal()
    ubl, invoice = bill()
    declared = ubl.content[ubl.content.index(b"?>") + 2:].lstrip()
    for content in (bill("cii")[0].content, declared, b"\xef\xbb\xbf" + ubl.content, b"%PDF-1.7", b""):
        with pytest.raises(ValidationError, match=r"UBL 2\.1"):
            run(transport.transmit(replace(ubl, content=content), invoice))
    assert _seen(transport) == []


def test_what_is_missing_in_the_file_is_said():
    """«Invoice data»: l'ordine, il numero di fornitore, l'email, la data o il periodo della prestazione."""
    rendered, invoice = bill()
    delivered = rendered.content.replace(b"<cac:PaymentMeans>", (
        b"<cac:Delivery><cbc:ActualDeliveryDate>2023-01-01</cbc:ActualDeliveryDate></cac:Delivery>"
        b"<cac:PaymentMeans>"), 1)
    lasting = bill(lines=[LineItem("Abrechnung", 7, 400, 20, "DAY", period_start=date(2023, 1, 1))])
    for file, sale in ((replace(rendered, content=delivered), invoice), lasting):
        assert "mancano" not in run(portal(TAKEN).transmit(file, sale)).message
    assert "mancano dati che e-Rechnung.gv.at vuole: la data o il periodo della prestazione" in (
        run(portal(TAKEN).transmit(rendered, invoice)).message)
    told = run(portal(TAKEN).transmit(*bill(
        references=[], seller=replace(SELLER, tax_code=None, email=None)))).message
    for wanted in ("tipo order", "tax_code del venditore", "l'email del venditore"):
        assert wanted in told


# ── le risposte ────────────────────────────────────────────────────────────


def test_an_error_in_the_answer_is_a_refusal():
    """``DeliveryErrorType``: il codice e il campo possono mancare, e gli errori possono essere più d'uno."""
    transport = portal(output(
        "<ns2:Error><ns2:ErrorDetail><ns2:Field>Invoice</ns2:Field><ns2:Message>Erster Fehler</ns2:Message>"
        "</ns2:ErrorDetail><ns2:ErrorDetail><ns2:ErrorCode>E42</ns2:ErrorCode><ns2:Message>Zweiter</ns2:Message>"
        "</ns2:ErrorDetail></ns2:Error>"), output("<ns2:Error/>"))
    with pytest.raises(DocumentRejected, match=r"Invoice: Erster Fehler; Zweiter \[E42\]") as refused:
        run(transport.transmit(*bill()))
    assert refused.value.code == "E42"
    with pytest.raises(DocumentRejected, match="non dice perché"):
        run(transport.transmit(*bill()))


@pytest.mark.parametrize("answer, kind, why", [
    (httpx.Response(302, headers={"Location": "/"}), CredentialsRejected, "quattro password"),
    (httpx.Response(412), ProviderUnreachable, "non è stata presa"),
    (httpx.Response(503), ProviderUnreachable, "503"),
    (httpx.Response(500, text="<html><body>Error</body></html>"), OutcomeUnknown, "permesso"),
    (_fault("Server", "Interner Fehler", "Bitte warten"), OutcomeUnknown, "Interner Fehler; Bitte warten"),
    (httpx.Response(504), OutcomeUnknown, "504"),
    (httpx.Response(200, text="<html><body>Wartung</body></html>"), OutcomeUnknown, "non è quella del servizio"),
    (output("<ns2:Success><ns2:OrderID>Z01</ns2:OrderID></ns2:Success>"), OutcomeUnknown, "identificativo"),
    (output("<ns2:Success/>"), OutcomeUnknown, "non è quella del servizio")])
def test_the_answers_that_are_not_a_yes(answer, kind, why):
    """«Error messages»: 302 è chi chiama, 412 un errore interno («Please try again»), 500 molte cose."""
    transport = portal(answer)
    with pytest.raises(kind, match=why) as caught:
        run(transport.transmit(*bill()))
    assert caught.value.retryable is (kind is ProviderUnreachable) and len(_seen(transport)) == 1


def test_a_fault_that_blames_the_call_took_nothing():
    with pytest.raises(ProviderError, match="Nachricht ist ungültig") as caught:
        run(portal(_fault("Client", "Nachricht ist ungültig")).transmit(*bill()))
    assert not isinstance(caught.value, OutcomeUnknown | DocumentRejected)


def test_a_lost_answer_is_not_repeated_and_cannot_be_searched():
    transport = portal(lost(), lost(httpx.ConnectError))
    with pytest.raises(OutcomeUnknown) as unknown:
        run(transport.transmit(*bill()))
    found = run(transport.recover(*bill(), raw=unknown.value.raw))
    assert found.result is None and not found.safe_to_resend and "arriva comunque per email" in found.message
    with pytest.raises(ProviderUnreachable):
        run(transport.transmit(*bill()))
    assert len(_seen(transport)) == 2


# ── senza presentare niente ────────────────────────────────────────────────


def test_a_check_presents_nothing():
    """«Test Flag»: solo il controllo tecnico, senza email e senza chiamata di ritorno."""
    transport = portal(TAKEN, output("<ns2:Error/>"), extra={"callback_url": CALLBACK, "email": "erp@example.org"})
    assert run(transport.check_document(bill()[0]))["SupplierInvoiceNumber"] == "ERB_UBL_INVOICE_001"
    settings = _asked(transport)[-1]
    assert settings.attrib == {"test": "true"} and len(settings) == 0
    with pytest.raises(DocumentRejected):
        run(transport.check_document(bill()[0]))


def test_the_access_is_proved_by_an_empty_invoice():
    """Il portale lo giudica solo dopo aver riconosciuto l'utente: un errore sul file vuol dire che è entrato."""
    transport = portal(output("<ns2:Error/>"), httpx.Response(302), lost())
    assert run(transport.check_access()) is True
    asked = _asked(transport)
    assert asked[-1].attrib == {"test": "true"} and len(ET.fromstring(base64.b64decode(asked[0].text))) == 0
    with pytest.raises(CredentialsRejected):
        run(transport.check_access())
    with pytest.raises(ProviderUnreachable):  # nessuna fattura era in viaggio
        run(transport.check_access())


# ── l'esito ────────────────────────────────────────────────────────────────


def callback(inside: str, success: str = "true") -> dict[str, Any]:
    """``deliverInvoiceCallbackInvoiceInput``, come arriva a ``callback_url``."""
    space = "http://erb.eproc.brz.gv.at/ws/invoicedeliverycallback/201305/"
    answer = soap(f'<c:deliverInvoiceCallbackInvoiceInput xmlns:c="{space}" overallsuccess="{success}" version="100">'
                  "<c:DocumentID>4711</c:DocumentID>"
                  "<c:SupplierInvoiceNumber>ERB_UBL_INVOICE_001</c:SupplierInvoiceNumber>"
                  f"{inside}</c:deliverInvoiceCallbackInvoiceInput>")
    return {"body": answer.content, "content_type": "text/xml"}


ACCEPTED = callback(
    "<c:GovernmentDocumentNumber>5105600000</c:GovernmentDocumentNumber><c:InvoiceDate>2023-01-14</c:InvoiceDate>"
    f'<c:PrintableInvoice mimetype="application/pdf" originalsize="{len(PDF)}" hashalgo="SHA-1" hashvalue="ab" '
    f'creation="2023-01-14T09:30:00">{base64.b64encode(PDF).decode()}</c:PrintableInvoice>')
STAMPED = datetime(2023, 1, 14, 9, 30, tzinfo=UTC)


def test_the_invoice_is_accepted():
    transport = portal()
    told = transport.parse_notification(ACCEPTED)
    assert (told.target_state(), told.positive, told.provider_id, told.message, told.at) == (
        InvoiceState.DELIVERED, True, "4711", None, STAMPED)
    assert told.raw["GovernmentDocumentNumber"] == "5105600000" and "PrintableInvoice" not in told.raw
    proof = transport.evidence_in(ACCEPTED)
    assert (proof.kind, proof.content, proof.filename, proof.provider_id, proof.at) == (
        "receipt", PDF, "4711.pdf", "4711", STAMPED)
    assert proof.raw["hashalgo"] == "SHA-1" and proof.environment == "sandbox"


def test_the_invoice_is_refused_after_the_check_of_its_content():
    refused = callback("<c:ErrorDetail><c:Phase>validation</c:Phase><c:Field>Bestellnummer</c:Field>"
                       "<c:Message>Unbekannt</c:Message></c:ErrorDetail>", "0")
    told = portal().parse_notification(refused)
    assert (told.target_state(), told.positive, told.message, told.at) == (
        InvoiceState.REJECTED, False, "Bestellnummer: Unbekannt", None)
    assert told.raw["SupplierInvoiceNumber"] == "ERB_UBL_INVOICE_001" and portal().evidence_in(refused) is None


@pytest.mark.parametrize("payload", [
    {}, {"body": b""}, {"body": b"nessun XML"}, {"body": b"<html><body/></html>"}, {"body": TAKEN.content}])
def test_another_call_is_not_an_outcome(payload):
    assert portal().parse_notification(payload) is None and portal().evidence_in(payload) is None


def test_there_is_nothing_to_ask_afterwards():
    transport = portal()
    told = run(transport.fetch_status("4711"))
    assert told.status == "unknown" and "per email" in told.message and _seen(transport) == []
    assert transport.operations == {"send", "access", "notify"}
    with pytest.raises(NotSupported):
        run(transport.list_received())


# ── la forma della 0.12 ────────────────────────────────────────────────────


def test_the_form_of_0_12():
    """Senza ``environment=`` si va alla prova, e ciò che non va si dice alla prima chiamata."""
    transport = portal(TAKEN, environment=None)
    run(transport.transmit(*bill()))
    assert str(_seen(transport)[0].url) == TEST
    transport = portal(TAKEN, environment=None, sandbox=False)
    run(transport.transmit(*bill()))
    assert str(_seen(transport)[0].url) == LIVE
    built = ErechnungAtTransport(TransportConfig(
        name="erechnung_at", **CREDENTIALS, extra={"callback_url": "https://erp.example.com/"}))
    with pytest.raises(ProviderError, match="callback_url"):
        run(built.transmit(*bill()))
