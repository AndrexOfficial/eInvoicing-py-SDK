"""e-Rechnung.gv.at simulata, con l'adattatore di produzione davanti e le regole delle sue pagine.

Le pagine sono in ``test_adapter_erechnung_at.py``, lette il 2026-12-26.
"""
from __future__ import annotations

import base64
from typing import Any
from xml.etree import ElementTree as ET

import pytest
from test_adapter_erechnung_at import NOON, PDF, SELLER, TEST, bill, run

from einvoice import Attachment, Party
from einvoice.errors import CredentialsRejected, DocumentRejected, OutcomeUnknown
from einvoice.lifecycle import InvoiceState
from einvoice.mock import MockClock
from einvoice.simulator import simulated_wire
from einvoice.simulator.model import SimRequest, SimResponse
from einvoice.transport import transport_for_provider
from einvoice.transport.adapters._wsse import user_envelope

OUTPUT = ("{http://schemas.xmlsoap.org/soap/envelope/}Body/"
          "{http://erb.eproc.brz.gv.at/ws/invoicedelivery/201306/}deliverInvoiceInvoiceOutput")
FILE = base64.b64encode(bill()[0].content).decode()


def _simulated(scenario: Any = "auto", extra: Any = None, **options: Any) -> tuple[Any, Any]:
    wire = simulated_wire("erechnung_at", scenario=scenario, clock=MockClock(NOON), **options)
    return transport_for_provider("erechnung_at", wire=wire, extra=extra or {}), wire


def _handled(body: bytes, content_type: str = "text/xml", **headers: str) -> SimResponse:
    """Una richiesta scritta a mano, come la manderebbe un altro programma."""
    return _simulated()[1].provider.handle(SimRequest.build("POST", TEST, {"Content-Type": content_type, **headers}, body))


def _written(inside: str, username: str = "user", password: str = "password") -> bytes:
    return user_envelope('<deliverInvoiceInvoiceInput xmlns="http://erb.eproc.brz.gv.at/ws/invoicedelivery/201306/">'
                         f"{inside}</deliverInvoiceInvoiceInput>", username, password)


GOOD = _written(f"<Invoice>{FILE}</Invoice>")


def test_the_whole_life_of_an_invoice():
    transport, wire = _simulated()
    sent = run(transport.transmit(*bill()))
    assert sent.raw == {"DocumentID": sent.provider_id, "SupplierID": "11011011", "SupplierEmail": "test@example.org",
                        "SupplierInvoiceNumber": "ERB_UBL_INVOICE_001", "OrderID": "Z01:111599"}
    hook, = wire.webhooks()
    told = transport.parse_notification(hook.payload)
    assert (told.target_state(), told.provider_id, told.at) == (InvoiceState.DELIVERED, sent.provider_id, NOON)
    assert told.raw["InvoiceDate"] == "2026-12-26" and told.raw["SupplierInvoiceNumber"] == "ERB_UBL_INVOICE_001"
    proof = transport.evidence_in(hook.payload)
    assert proof.content.startswith(b"%PDF") and proof.raw["originalsize"] == str(len(proof.content))
    assert (proof.real, proof.provider_id) == (False, sent.provider_id)
    assert [one.operation for one in wire.log] == ["send"]


@pytest.mark.parametrize("scenario, state, why", [
    ("rejected:E42", InvoiceState.REJECTED, "[E42]"), ("rejected", InvoiceState.REJECTED, ""),
    ("unknown_recipient", InvoiceState.REJECTED, ""), ("not_delivered", InvoiceState.REJECTED, ""),
    ("accepted", InvoiceState.DELIVERED, None), ("refused", InvoiceState.DELIVERED, None), ("stuck", None, None)])
def test_the_portal_tells_one_outcome(scenario, state, why):
    """Che cosa ne fa poi l'ufficio che la riceve, il portale non lo racconta."""
    transport, wire = _simulated(scenario)
    sent = run(transport.transmit(*bill()))
    told = [transport.parse_notification(hook.payload) for hook in wire.webhooks()]
    assert [one.target_state() for one in told] == ([state] if state else [])
    if why is not None:
        assert why in told[0].message and told[0].provider_id == sent.provider_id
    assert len(_repeated(scenario)) == (3 if state else 0)


def _repeated(scenario: str) -> list[Any]:
    transport, wire = _simulated(f"{scenario}+repeated:3")
    run(transport.transmit(*bill()))
    return wire.webhooks()


@pytest.mark.parametrize("changes, why", [
    ({"payments": []}, "BR-CO-25"), ({"attachments": [Attachment("falso.pdf", b"\x89PNG....")]}, "Typ der Beilage"),
    ({"seller": Party(name="Mustermann GmbH", tax_code="11011011", country_code="AT",
                      address=SELLER.address)}, "BR-")])
def test_the_technical_check_refuses_at_once(changes, why):
    """La fattura non è stata presentata: niente chiamata di ritorno."""
    transport, wire = _simulated()
    with pytest.raises(DocumentRejected) as refused:
        run(transport.transmit(*bill(**changes)))
    assert why in str(refused.value) and wire.webhooks() == []


def test_a_check_presents_nothing():
    transport, wire = _simulated()
    assert run(transport.check_access()) and run(transport.check_document(bill()[0]))["OrderID"] == "Z01:111599"
    with pytest.raises(DocumentRejected, match="BR-CO-25"):
        run(transport.check_document(bill(payments=[])[0]))
    assert wire.documents == [] and [one.operation for one in wire.log] == ["access"] * 3
    with pytest.raises(CredentialsRejected, match="USP"):
        run(_simulated("bad_credentials@access")[0].check_access())


def test_a_lost_answer_leaves_the_outcome():
    transport, wire = _simulated("timeout_after")
    with pytest.raises(OutcomeUnknown):
        run(transport.transmit(*bill()))
    hook, = wire.webhooks()
    assert transport.parse_notification(hook.payload).raw["SupplierInvoiceNumber"] == "ERB_UBL_INVOICE_001"


# ── la forma della richiesta ───────────────────────────────────────────────


@pytest.mark.parametrize("body, status", [
    (GOOD, 200), (GOOD.replace(b"UTF-8", b"iso-8859-1", 1), 200), (GOOD.replace(b"?><", b"?>\r\n<", 1), 200),
    (GOOD.replace(b"?><", b"?>\r<", 1), 500), (GOOD.replace(b" xmlns:wsse", b"\n xmlns:wsse", 1), 500),
    (GOOD.partition(b"?>")[2], 500), (GOOD.replace(b"UTF-8", b"utf-16le", 1), 500), (b"<?xml version='1.0'?><a/>", 500),
    (GOOD.replace(b"</env:Header>", b'<To xmlns="http://www.w3.org/2005/08/addressing">x</To></env:Header>'), 500),
    (GOOD.replace(b"</wsse:UsernameToken>", b"<wsse:Nonce>x</wsse:Nonce></wsse:UsernameToken>"), 500),
    (GOOD.replace(b"deliverInvoiceInvoiceInput", b"uploadDocument"), 500),
    (_written("", password=" password "), 302), (_written("", username=""), 302)])
def test_the_notes_on_the_envelope(body, status):
    """«Notes» ed «Error messages»: ritorni a capo, ``Envelope`` su una riga, solo Security/UsernameToken, codifica."""
    assert _handled(body).status == status


def test_the_notes_on_the_http_call():
    assert _handled(GOOD, "application/soap+xml").status == 415
    assert _handled(GOOD, Authorization="Basic dXNlcjpwYXNzd29yZA==").status == 302
    wire = _simulated()[1]
    ending = SimRequest.build("POST", f"{TEST}/", {"Content-Type": "text/xml"}, GOOD)
    assert wire.provider.handle(ending).status == 404 and wire.documents == []


def _attached(attributes: str, content: bytes = PDF) -> str:
    return (f"<Invoice>{FILE}</Invoice><EmbeddedAttachment {attributes}>{base64.b64encode(content).decode()}"
            "</EmbeddedAttachment>")


@pytest.mark.parametrize("inside, field", [
    ("", "Invoice"), ("<Invoice>%%%</Invoice>", "Invoice"), (f'<Invoice encoding="klingon">{FILE}</Invoice>', "Invoice/@encoding"),
    (f"<Invoice>{base64.b64encode(chr(0xFEFF).encode() + bill()[0].content).decode()}</Invoice>", "Invoice"),
    (f"<Invoice>{base64.b64encode(bill('cii')[0].content).decode()}</Invoice>", "Invoice"),
    (_attached('name="a.txt"'), "EmbeddedAttachment"), (_attached('name="b/a.pdf"'), "EmbeddedAttachment"),
    (_attached('name="a.png"'), "EmbeddedAttachment"), (_attached('name="a.xml"', b"<a/>"), "EmbeddedAttachment/@encoding"),
    (f'<Invoice>{FILE}</Invoice><Settings language="it"/>', "Settings/@language"),
    (f"<Invoice>{FILE}</Invoice><Settings><EmailSettings><ResponseEmailCC>io</ResponseEmailCC></EmailSettings></Settings>",
     "EmailSettings/ResponseEmailCC")])
def test_what_the_portal_refuses(inside, field):
    """Il rifiuto arriva con HTTP 200, e dice quale campo."""
    answer = _handled(_written(inside))
    details = ET.fromstring(answer.body).find(OUTPUT)[0]
    assert answer.status == 200 and details.tag.endswith("}Error") and details[0][0].text == field


@pytest.mark.parametrize("settings, calls", [
    ('<Callback url="https://erp.example.com:8412/x" version="100"/>', 1), ("", 0),
    ('<Callback url="https://erp.example.com/x" version="100"/>', 0),
    ('<Callback url="https://erp.example.com:8412/x" version="200"/>', 0)])
def test_without_an_address_the_outcome_is_an_email(settings, calls):
    """Una porta che il portale non chiama vale come nessun indirizzo: scrive un'email."""
    wire = _simulated()[1]
    answer = wire.provider.handle(SimRequest.build("POST", TEST, {"Content-Type": "text/xml"}, _written(
        f"<Invoice>{FILE}</Invoice><Settings>{settings}</Settings>")))
    assert answer.status == 200 and len(wire.documents) == 1 and len(wire.webhooks()) == calls
