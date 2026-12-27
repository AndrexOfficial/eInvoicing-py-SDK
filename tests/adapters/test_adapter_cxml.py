"""SAP Business Network e Coupa: la busta cXML, l'invio e la risposta. Il documento sta in
``test_adapter_cxml_document.py``, ciò che viene dopo in ``test_adapter_cxml_after.py``.

Gli esempi, letti il 2026-12-26, vengono da
https://help.sap.com/doc/225179e7ec894118bc1d97cc28b66d15/2608/en-US/cxmlSolutions.pdf (pagine 69-71) e da
https://docs.coupa.com/en/supplier-documentation/coupa-for-suppliers/supplier-integration-resources/cxml-examples/invoice-cxml-transmission-error-codes.
"""
from __future__ import annotations

import asyncio
import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from email import message_from_bytes
from typing import Any
from xml.etree import ElementTree as ET

import httpx
import pytest
from test_adapter_cxml_document import BUYER, bill, written

from einvoice import Attachment, __version__, get_renderer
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
from einvoice.transport import transport_for_provider
from einvoice.transport.adapters._cxml_networks import CoupaWriter, SapWriter
from einvoice.transport.adapters.cxml import CoupaTransport, SapBusinessNetworkTransport
from einvoice.transport.base import TransportConfig
from einvoice.transport.registry import get_transport
from wire_tools import ScriptedWire, lost

SUPPLIER, CUSTOMER, SECRET = "AN0100000123", "AN01000000456", "abra&cadabra"
#: L'indirizzo configurato, e quello che la risposta di SAP dà per le fatture.
SERVICE = "https://service-2.ariba.com/service/transaction/cxml.asp"
ORDERS = "https://svcorms.ariba.com/service/transaction/cxml.asp"
INSTANCE = "https://cliente.coupahost.com"
LANG = "{http://www.w3.org/XML/1998/namespace}lang"


def run(work: Any) -> Any:
    return asyncio.run(work)


def cxml(inner: str, status: int = 200, *, version: str = "1.2.014", after: str = "") -> httpx.Response:
    """Una risposta come quelle degli esempi."""
    body = (f'<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE cXML SYSTEM '
            f'"http://xml.cXML.org/schemas/cXML/{version}/cXML.dtd">{after}\n'
            f'<cXML payloadID="9949494-189@ariba.com" xml:lang="en-US" timestamp="2001-03-12T18:39:10-08:00">'
            f"<Response>{inner}</Response></cXML>")
    return httpx.Response(status, content=body.encode(), headers={"Content-Type": "text/xml; charset=UTF-8"})


def told(code: int, text: str = "", said: str = "", status: int = 200) -> httpx.Response:
    return cxml(f'<Status code="{code}" text="{text}">{said}</Status>', status)


#: L'esempio di SAP, coi tre indirizzi che mostra.
PROFILE = cxml("""<Status code="200" text="OK"/>
 <ProfileResponse effectiveDate="2001-03-12T18:39:10-08:00">
  <Transaction requestName="ConfirmationRequest">
   <URL>https://service.ariba.com/service/transaction/cxml.asp</URL></Transaction>
  <Transaction requestName="PunchOutSetupRequest">
   <URL>https://service.ariba.com/service/transaction/cxml.asp</URL></Transaction>
  <Transaction requestName="InvoiceDetailRequest">
   <URL>https://svcorms.ariba.com/service/transaction/cxml.asp</URL></Transaction></ProfileResponse>""")
ACCEPTED = told(201, "Accepted", "Acknowledged")
#: L'esempio di Coupa, col punto e virgola che segue la dichiarazione.
DONE = cxml('<Status text="OK" code="200">Successful - invoice id: 9532</Status>', version="1.2.020", after=";")


def sap(wire: Any, **config: Any) -> SapBusinessNetworkTransport:
    extra = {"customer_id": CUSTOMER, **config.pop("extra", {})}
    return transport_for_provider("sap_business_network", wire=wire, extra=extra, **{
        "environment": "production", "api_key": SECRET, "company_id": SUPPLIER, **config})


def coupa(wire: Any, **config: Any) -> CoupaTransport:
    extra = {"customer_id": "123456789", **config.pop("extra", {})}
    return transport_for_provider("coupa", wire=wire, extra=extra, **{
        "environment": "production", "api_key": SECRET, "company_id": "987654321", "base_url": INSTANCE, **config})


MAKERS = {"sap": sap, "coupa": coupa}


def _file(**changed: Any) -> tuple[Any, Any]:
    invoice = bill(**changed)
    return get_renderer("ubl").render(invoice), invoice


def _root(request: httpx.Request) -> ET.Element:
    """Il messaggio di una richiesta, senza la dichiarazione della DTD."""
    return ET.fromstring(re.sub(rb"<!DOCTYPE[^>]*>", b"", request.content))


def _flat(element: ET.Element) -> list[tuple[str, dict[str, str], str]]:
    return [(one.tag, dict(one.attrib), (one.text or "").strip()) for one in element.iter()]


def _header(domain: str, supplier: str, *customer: tuple[str, str]) -> list[tuple[str, dict[str, str], str]]:
    """L'intestazione degli esempi: ``From``, ``To`` e ``Sender`` col segreto."""
    ours = [("Credential", {"domain": domain}, ""), ("Identity", {}, supplier)]
    theirs = [entry for kind, value in customer
              for entry in (("Credential", {"domain": kind}, ""), ("Identity", {}, value))]
    return [("Header", {}, ""), ("From", {}, ""), *ours, ("To", {}, ""), *theirs, ("Sender", {}, ""), *ours,
            ("SharedSecret", {}, SECRET), ("UserAgent", {}, f"einvoice/{__version__}")]


# ── le richieste, per intero ───────────────────────────────────────────────


def test_sap_says_where_the_invoice_goes_and_takes_it():
    wire = ScriptedWire(PROFILE, ACCEPTED)
    file, invoice = _file()
    result = run(sap(wire).transmit(file, invoice))

    assert [(request.method, str(request.url)) for request in wire.seen] == [("POST", SERVICE), ("POST", ORDERS)]
    for request, dtd in zip(wire.seen, ("cXML", "InvoiceDetail"), strict=True):
        assert request.headers["content-type"] == "text/xml; charset=UTF-8"
        assert request.headers["accept"] == "text/xml" and "authorization" not in request.headers
        assert request.content.startswith(
            b'<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE cXML SYSTEM '
            b'"http://xml.cXML.org/schemas/cXML/1.2.046/' + dtd.encode() + b'.dtd">\n<cXML ')
    asked, sent = map(_root, wire.seen)
    assert _flat(asked[0]) == _header("NetworkID", SUPPLIER, ("NetworkID", CUSTOMER)) == _flat(sent[0])
    assert _flat(asked[1]) == [("Request", {"deploymentMode": "production"}, ""), ("ProfileRequest", {}, "")]
    assert sent[1].attrib == {"deploymentMode": "production"} and [part.tag for part in sent] == ["Header", "Request"]
    assert _flat(sent[1][0]) == _flat(written(SapWriter, invoice))
    assert sent.attrib == {"version": "1.2.046", LANG: "en-US", "payloadID": sent.get("payloadID"),
                           "timestamp": sent.get("timestamp")}
    assert re.fullmatch(r"[0-9a-f]{32}@einvoice", str(sent.get("payloadID")))
    assert abs(datetime.now(UTC) - datetime.fromisoformat(str(sent.get("timestamp")))) < timedelta(minutes=5)
    assert asked.get("payloadID") != sent.get("payloadID")

    assert (result.status, result.provider_id) == ("submitted", sent.get("payloadID"))
    assert result.message == "Fattura presa in carico da sap_business_network: Accepted: Acknowledged"
    assert result.raw == {"code": "201", "text": "Accepted", "said": "Acknowledged",
                          "payload_id": sent.get("payloadID"), "timestamp": sent.get("timestamp")}


def test_coupa_takes_the_invoice_at_the_address_of_the_customer():
    wire = ScriptedWire(DONE)
    file, invoice = _file()
    result = run(coupa(wire).transmit(file, invoice))
    request, = wire.seen
    assert (request.method, str(request.url)) == ("POST", f"{INSTANCE}/cxml/invoices")
    assert request.headers["content-type"] == "text/xml; charset=UTF-8"
    assert request.headers["accept"] == "application/xml" and "authorization" not in request.headers
    assert b'"http://xml.cXML.org/schemas/cXML/1.2.020/InvoiceDetail.dtd">' in request.content[:200]
    sent = _root(request)
    assert sent.get("version") == "1.2.020"
    assert _flat(sent[0]) == _header("DUNS", "987654321", ("DUNS", "123456789"))
    assert _flat(sent[1][0]) == _flat(written(CoupaWriter, invoice))
    assert (result.status, result.provider_id) == ("submitted", "9532")
    assert result.message == "Fattura presa in carico da coupa: OK: Successful - invoice id: 9532"


def test_the_address_of_coupa_can_be_the_whole_one():
    """«Ask your customer for the invoice posting URL»."""
    wire = ScriptedWire(DONE)
    run(coupa(wire, base_url=f"{INSTANCE}/cxml/invoices").transmit(*_file()))
    assert [str(request.url) for request in wire.seen] == [f"{INSTANCE}/cxml/invoices"]


def test_the_identities_are_said_with_their_domain():
    wire = ScriptedWire(DONE, PROFILE, ACCEPTED)
    run(coupa(wire, extra={"supplier_domain": "NetworkID", "customer_domain": "Coupa"}).transmit(*_file()))
    run(sap(wire, extra={"customer_domain": "DUNS", "customer_system": "ERP01"}).transmit(*_file()))
    header = [entry for entry in _flat(_root(wire.seen[0])[0]) if entry[0] == "Credential"]
    assert [found[1]["domain"] for found in header] == ["NetworkID", "Coupa", "NetworkID"]
    # Il sistema del cliente vale per la domanda e per la fattura: gli indirizzi sono i suoi.
    for request in wire.seen[1:]:
        assert _flat(_root(request)[0]) == _header("NetworkID", SUPPLIER, ("DUNS", CUSTOMER), ("SystemID", "ERP01"))


def test_every_customer_has_an_identity():
    customers = {"IT 09876543217": "AN01000000999", "de136695976": CUSTOMER}
    wire = ScriptedWire(PROFILE, ACCEPTED)
    run(sap(wire, extra={"customer_id": customers}).transmit(*_file()))
    assert _flat(_root(wire.seen[1])[0]) == _header("NetworkID", SUPPLIER, ("NetworkID", CUSTOMER))
    stranger = replace(BUYER, vat_number="DE129273398")
    for given in (customers, {"customer_id": ""}, None):
        with pytest.raises(ValidationError, match=r"extra\['customer_id'\]") as error:
            run(sap(wire, extra={"customer_id": given}).transmit(*_file(buyer=stranger)))
        assert "129273398" not in str(error.value)
    assert len(wire.seen) == 2, "senza identità non parte niente"


@pytest.mark.parametrize("network, disposition", [("sap", "attachment"), ("coupa", "inline")])
def test_the_files_travel_beside_the_message(network, disposition):
    """https://docs.coupa.com/…/work-with-compliant-invoicing/add-an-encoded-attachment-to-a-cxml-invoice"""
    file = Attachment("foglio ore.pdf", b"%PDF-1.7 " + bytes(range(256)), "application/pdf", "Ore")
    wire = ScriptedWire(routes={"POST /cxml.asp": lambda request: PROFILE if b"ProfileRequest" in request.content
                                else ACCEPTED, "POST /invoices": DONE})
    result = run(MAKERS[network](wire).transmit(*_file(attachments=[file])))
    request, kind = wire.seen[-1], wire.seen[-1].headers["content-type"]
    boundary = re.fullmatch(r'multipart/related; boundary="([\w-]+)"; type="text/xml"; start="<payload.xml>"', kind)
    assert boundary is not None and request.content.startswith(f"--{boundary[1]}\r\n".encode())
    assert request.content.endswith(f"\r\n--{boundary[1]}--\r\n".encode())
    first, second = message_from_bytes(b"Content-Type: " + kind.encode() + b"\r\n\r\n" + request.content).get_payload()
    assert (first.get_content_type(), first["Content-ID"]) == ("text/xml", "<payload.xml>")
    assert (second.get_content_type(), second.get_content_disposition()) == ("application/pdf", disposition)
    assert re.fullmatch(r"[A-Za-z0-9._-]{1,70}", second.get_filename()) and second.get_payload(decode=True) == file.content
    message = ET.fromstring(re.sub(rb"<!DOCTYPE[^>]*>", b"", first.get_payload(decode=True)))
    assert [f"<{(url.text or '').removeprefix('cid:')}>" for url in message.iter("URL")] == [second["Content-ID"]]
    assert result.transmitted.startswith(b"<?xml") and b"%PDF" not in result.transmitted


def test_the_preview_opens_no_connection_and_has_no_secret():
    wire = ScriptedWire()
    for make in MAKERS.values():
        shown = make(wire).preview(*_file())
        assert b"<InvoiceDetailRequest>" in shown and b"SharedSecret" not in shown and b"cadabra" not in shown
    assert wire.seen == []


# ── gli indirizzi di SAP ───────────────────────────────────────────────────


def test_the_addresses_last_a_day(monkeypatch):
    """«Cache these URLs for up to 24 hours», per ogni destinatario."""
    clock = [datetime(2026, 12, 26, 9, 0, tzinfo=UTC)]
    monkeypatch.setattr(SapBusinessNetworkTransport, "_now", lambda _self: clock[0])
    wire = ScriptedWire(PROFILE, ACCEPTED, ACCEPTED, PROFILE, ACCEPTED)
    transport = sap(wire)
    for number, hours in (("FT-1", 0), ("FT-2", 23), ("FT-3", 1)):
        clock[0] += timedelta(hours=hours)
        run(transport.transmit(*_file(number=number)))
    assert [_root(request)[1][0].tag == "ProfileRequest" for request in wire.seen] == [True, False, False, True, False]


@pytest.mark.parametrize("url", [
    "https://ariba.com.example/cxml.asp", "https://falsoariba.com/cxml.asp", "http://service.ariba.com/cxml.asp"])
def test_the_secret_does_not_leave_the_network(url):
    """L'indirizzo arriva da una risposta: deve essere della rete configurata, e cifrato."""
    wire = ScriptedWire(cxml('<Status code="200" text="OK"/><ProfileResponse><Transaction '
                             f'requestName="InvoiceDetailRequest"><URL>{url}</URL></Transaction></ProfileResponse>'))
    with pytest.raises(ProviderError, match="Nessun documento è partito") as error:
        run(sap(wire).transmit(*_file()))
    assert len(wire.seen) == 1 and not isinstance(error.value, OutcomeUnknown)


def test_a_customer_who_takes_no_invoices_is_said():
    wire = ScriptedWire(told(200, "OK"))
    with pytest.raises(ProviderError, match="relazione"):
        run(sap(wire).transmit(*_file()))
    assert len(wire.seen) == 1


def test_the_access_is_checked_with_the_network_itself():
    """«The NetworkID AN01000000001 always represents SAP Business Network»."""
    wire = ScriptedWire(PROFILE, told(401, "Unauthorized", "Bad SharedSecret"))
    transport = sap(wire, extra={"customer_id": ""})
    assert run(transport.check()).access == "accepted"
    header, request = _root(wire.seen[0])
    assert _flat(header) == _header("NetworkID", SUPPLIER, ("NetworkID", "AN01000000001"))
    assert _flat(request) == [("Request", {"deploymentMode": "production"}, ""), ("ProfileRequest", {}, "")]
    assert run(transport.check()).access == "refused"


# ── i conti di prova ───────────────────────────────────────────────────────


def test_a_test_account_of_sap_is_known_by_its_name():
    """«-T» in fondo all'ANID: l'indirizzo è quello della produzione."""
    test = {"environment": "sandbox", "confirm_test_credentials": True, "company_id": f"{SUPPLIER}-T"}
    wire = ScriptedWire(PROFILE, ACCEPTED)
    assert run(sap(wire, **test, extra={"customer_id": f"{CUSTOMER}-T"}).transmit(*_file())).environment == "sandbox"
    assert {_root(request)[1].get("deploymentMode") for request in wire.seen} == {"test"}
    for config in ({**test, "company_id": SUPPLIER}, test, {"company_id": f"{SUPPLIER}-t"},
                   {"extra": {"customer_id": {"DE136695976": f"{CUSTOMER}-T"}}}):
        with pytest.raises(ProviderConfigError, match="ANID"):
            sap(wire, **config)


def test_the_test_instance_of_coupa_is_declared():
    wire = ScriptedWire(DONE)
    run(coupa(wire, environment="sandbox", base_url=None,
              sandbox_base_url="https://cliente-test.coupahost.com").transmit(*_file()))
    assert str(wire.seen[0].url) == "https://cliente-test.coupahost.com/cxml/invoices"


# ── i rifiuti ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize("code, error", [
    (400, DocumentRejected), (406, DocumentRejected), (409, DocumentRejected), (450, DocumentRejected),
    (475, DocumentRejected), (401, CredentialsRejected), (403, CredentialsRejected), (402, ProviderError),
    (500, OutcomeUnknown), (550, ProviderUnreachable), (551, ProviderUnreachable), (560, ProviderUnreachable)])
def test_the_code_inside_the_answer_decides(code, error):
    """SAP risponde con un 200 anche quando rifiuta: l'esito è in ``Status``."""
    wire = ScriptedWire(PROFILE, told(code, "No", "Il motivo"))
    with pytest.raises(error, match=rf"No: Il motivo \(Status {code}\)") as caught:
        run(sap(wire).transmit(*_file()))
    assert type(caught.value) is error and caught.value.code == str(code)
    assert ("payload_id" in caught.value.raw) is (error is OutcomeUnknown)


@pytest.mark.parametrize("code, error", [(401, CredentialsRejected), (450, ProviderError), (500, ProviderError)])
def test_a_refusal_before_the_invoice_leaves_no_doubt(code, error):
    wire = ScriptedWire(told(code, "No"))
    with pytest.raises(error) as caught:
        run(sap(wire).transmit(*_file()))
    assert type(caught.value) is error and len(wire.seen) == 1


@pytest.mark.parametrize("status, said, error", [
    (401, "Invalid credentials", CredentialsRejected),
    (403, "cXML invoicing not allowed for supplier", CredentialsRejected),
    (406, "Could not parse cXML document", DocumentRejected),
    (406, "Request did not validate successfully with DTD", DocumentRejected),
    (417, "Invalid order/document reference", DocumentRejected),
    (417, "Invalid attributes in document", DocumentRejected),
    (450, "cXML Version of document is not supported", DocumentRejected),
    (500, "Server could not build invoice", OutcomeUnknown)])
@pytest.mark.parametrize("inside", [True, False])
def test_the_errors_coupa_publishes(status, said, error, inside):
    """Il codice è nello stato HTTP; il cXML della risposta può mancare."""
    wire = ScriptedWire(told(status, said, status=status) if inside else httpx.Response(status, text=f"<p>{said}</p>"))
    with pytest.raises(error, match=said) as caught:
        run(coupa(wire).transmit(*_file()))
    assert type(caught.value) is error and len(wire.seen) == 1


def test_a_crowded_network_says_how_long_to_wait():
    wire = ScriptedWire(httpx.Response(429, headers={"Retry-After": "7"}))
    with pytest.raises(RateLimited) as error:
        run(coupa(wire).transmit(*_file()))
    assert error.value.retry_after == 7


# ── la risposta che non arriva ─────────────────────────────────────────────


def test_an_answer_lost_before_the_invoice_leaves_no_doubt():
    wire = ScriptedWire(lost())
    with pytest.raises(ProviderError) as error:
        run(sap(wire).transmit(*_file()))
    assert not isinstance(error.value, OutcomeUnknown) and len(wire.seen) == 1


@pytest.mark.parametrize("reply", [lost(), httpx.Response(502), httpx.Response(200, text="<html>Benvenuti</html>")])
@pytest.mark.parametrize("network", ["sap", "coupa"])
def test_an_answer_lost_after_the_invoice_is_a_doubt(network, reply):
    wire = ScriptedWire(*([PROFILE] if network == "sap" else []), reply)
    with pytest.raises(OutcomeUnknown) as error:
        run(MAKERS[network](wire).transmit(*_file()))
    sent = _root(wire.seen[-1])
    assert (error.value.raw["payload_id"], error.value.raw["timestamp"]) == (sent.get("payloadID"),
                                                                             sent.get("timestamp"))


def test_the_second_attempt_is_the_same_message(monkeypatch):
    """``payloadID`` e ``timestamp`` non cambiano: SAP non genera una seconda fattura. Anche da un processo nuovo."""
    clock = [datetime(2026, 12, 26, 9, 0, tzinfo=UTC)]
    monkeypatch.setattr(SapBusinessNetworkTransport, "_now", lambda _self: clock[0])
    wire = ScriptedWire(PROFILE, lost(), ACCEPTED, PROFILE, ACCEPTED, PROFILE, ACCEPTED)
    transport = sap(wire)
    with pytest.raises(OutcomeUnknown) as error:
        run(transport.transmit(*_file()))
    clock[0] += timedelta(hours=2)
    found = run(transport.recover(*_file()))
    assert (found.state, found.safe_to_resend) == ("unknown", True) and len(wire.seen) == 2
    again = run(transport.resend(*_file()))
    other = sap(wire)
    run(other.resend(*_file(), raw=error.value.raw))
    assert wire.seen[1].content == wire.seen[2].content == wire.seen[4].content
    assert again.provider_id == error.value.raw["payload_id"]
    # Una fattura corretta è un altro messaggio.
    run(sap(wire).transmit(*_file(causale="Corretta")))
    assert _root(wire.seen[-1]).get("payloadID") != again.provider_id


def test_coupa_does_not_promise_a_second_attempt():
    """Che cosa fa Coupa di un ``payloadID`` ripetuto non è pubblicato."""
    wire = ScriptedWire(lost())
    transport = coupa(wire)
    with pytest.raises(OutcomeUnknown):
        run(transport.transmit(*_file()))
    found = run(transport.recover(*_file()))
    assert (found.state, found.safe_to_resend, len(wire.seen)) == ("unknown", False, 1)


# ── il segreto ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("network", ["sap", "coupa"])
def test_the_secret_stays_in_the_message(network):
    """Una risposta può ripetere la richiesta: né l'errore né il risultato la mostrano."""
    def echo(status: int, code: int) -> Any:
        return lambda request: told(code, "No", request.content.decode().partition("?>")[2].replace(
            "<", "&lt;"), status)
    for reply in (echo(200, 400), echo(500, 500), echo(406, 406), lambda request: httpx.Response(
            200, content=request.content), lambda request: httpx.Response(400, content=request.content)):
        wire = ScriptedWire(*([PROFILE] if network == "sap" else []), reply)
        with pytest.raises(ProviderError) as error:
            run(MAKERS[network](wire).transmit(*_file()))
        shown = f"{error.value} {error.value.args} {error.value.raw}"
        assert "cadabra" not in shown and str(error.value)
    wire = ScriptedWire(*([PROFILE] if network == "sap" else []), told(200, "OK", "invoice id: 1"))
    transport = MAKERS[network](wire)
    result = run(transport.transmit(*_file()))
    assert b"SharedSecret" not in result.transmitted and b"cadabra" not in result.transmitted
    assert "cadabra" not in f"{result} {transport.config}"
    shown = ET.fromstring(re.sub(rb"<!DOCTYPE[^>]*>", b"", result.transmitted))
    assert shown.findtext("Header/Sender/Credential/Identity") == str(transport.config.company_id)


# ── la forma della 0.12 ────────────────────────────────────────────────────


def _former(name: str, wire: ScriptedWire, **config: Any) -> Any:
    return get_transport("hub", TransportConfig(name=name, sandbox=False, wire=wire, api_key=SECRET, **config))


def test_the_form_of_0_12_uses_the_same_adapter():
    wire = ScriptedWire(PROFILE, ACCEPTED)
    transport = _former("sap_business_network", wire, company_id=SUPPLIER, extra={"customer_id": CUSTOMER})
    assert isinstance(transport, SapBusinessNetworkTransport)
    assert run(transport.transmit(*_file())).status == "submitted"
    assert [str(request.url) for request in wire.seen] == [SERVICE, ORDERS]


def test_what_is_missing_is_said_at_the_first_call():
    wire = ScriptedWire()
    transport = _former("sap_business_network", wire)
    for call in (transport.transmit(*_file()), transport.check_access(), transport.pending_updates()):
        with pytest.raises(ProviderError, match="company_id"):
            run(call)
    assert wire.seen == []


@pytest.mark.parametrize("name", ["sap_business_network", "coupa"])
def test_an_address_of_the_caller_is_still_a_gateway(name):
    """Nella 0.12 riceveva la fattura com'è, con la chiave nell'intestazione."""
    wire = ScriptedWire(httpx.Response(200, json={"id": "77"}))
    file, invoice = _file()
    assert run(_former(name, wire, base_url="https://gateway.example").transmit(file, invoice)).provider_id == "77"
    request, = wire.seen
    assert str(request.url) == "https://gateway.example/invoices"
    assert request.headers["authorization"] == f"Bearer {SECRET}" and b"cXML" not in request.content
