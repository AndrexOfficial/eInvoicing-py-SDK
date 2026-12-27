"""FACe simulata, con l'adattatore di produzione davanti e i testi del suo manuale («Manual SOAP Retrocompatible
facturasspp», https://administracionelectronica.gob.es/ctt/face/descargas, letto il 2026-12-26)."""
from __future__ import annotations

import base64
from dataclasses import replace
from typing import Any

import pytest
from test_adapter_face import DETAILS, INVOICE, NOON, PLAIN, READY, REGISTERED, TEST, run

from einvoice import get_renderer
from einvoice.errors import CredentialsRejected, DocumentRejected, ProviderError
from einvoice.formats.base import RenderedDocument
from einvoice.mock import MockClock
from einvoice.simulator import simulated_wire
from einvoice.simulator.model import SimRequest, SimResponse
from einvoice.simulator.services._wsse import is_signed
from einvoice.transport import transport_for_provider
from einvoice.transport.adapters._wsse import open_certificate, signed_envelope
from einvoice.xades import sign_facturae
from test_xades import P12, SIGNED

MINE = open_certificate(P12, "pw")


def _simulated(scenario: str = "auto", **options: Any) -> tuple[Any, Any]:
    wire = simulated_wire("face_webservice", scenario=scenario, clock=MockClock(NOON), **options)
    return transport_for_provider("face_webservice", wire=wire), wire


def _refused(transport: Any, rendered: RenderedDocument = READY, invoice: Any = INVOICE) -> tuple[str | None, str]:
    with pytest.raises(DocumentRejected) as refused:
        run(transport.transmit(rendered, invoice))
    return refused.value.code, str(refused.value)


def _asked(operation: str, content: str = "") -> bytes:
    return signed_envelope(f'<web:{operation} xmlns:web="https://webservice.face.gob.es">{content}</web:{operation}>', MINE)


def _handled(wire: Any, body: bytes, operation: str = "consultarFactura", **headers: str) -> SimResponse:
    return wire.provider.handle(SimRequest.build("POST", TEST, {
        "Content-Type": "text/xml", "SOAPAction": f'"https://webservice.face.gob.es#{operation}"', **headers}, body))


def test_the_whole_life_of_an_invoice():
    transport, wire = _simulated("paid")
    sent = run(transport.transmit(PLAIN, INVOICE))
    assert sent.transmitted and sent.raw["factura"] == {
        "numeroRegistro": sent.provider_id, "organoGestor": "L01280796", "unidadTramitadora": "L01280796",
        "oficinaContable": "L01280796", "identificadorEmisor": "B12345674", "numeroFactura": "157",
        "serieFactura": "2026", "fechaRecepcion": "2026-12-26 12:00:00"}  # l'ora di Madrid
    told = run(transport.fetch_status(sent.provider_id))
    assert (told.status, told.sdi_status, told.message) == ("accepted", "2500", "Factura pagada")
    with pytest.raises(ProviderError, match="fue pagada") as late:
        run(transport.request_cancellation(sent.provider_id, "Importe erróneo"))
    assert late.value.code == "306"
    assert run(transport.check_access())
    assert [one.operation for one in wire.log] == ["send", "status", "cancel", "access"]


def test_a_cancellation_waits_for_the_office():
    transport, _ = _simulated("delivered")
    sent = run(transport.transmit(PLAIN, INVOICE))
    assert run(transport.request_cancellation(sent.provider_id, "Importe erróneo")) == (
        "Anulación solicitada correctamente")
    told = run(transport.fetch_status(sent.provider_id))
    assert (told.status, told.message) == (
        "delivered", "La factura se ha registrado en el RCF. Solicitada anulación: Importe erróneo")
    with pytest.raises(ProviderError, match="ya tiene solicitada"):
        run(transport.request_cancellation(sent.provider_id, "Otra vez"))
    with pytest.raises(ProviderError, match="No existe factura"):
        run(transport.fetch_status(REGISTERED))


@pytest.mark.parametrize(("scenario", "code", "status"), [
    ("stuck", "1200", "submitted"), ("accepted", "2400", "accepted"), ("refused", "2600", "rejected"),
    ("rejected", "2600", "rejected"), ("cancelled", "3100", "rejected")])
def test_the_states_of_an_invoice(scenario, code, status):
    transport, _ = _simulated(scenario)
    told = run(transport.fetch_status(run(transport.transmit(PLAIN, INVOICE)).provider_id))
    assert (told.sdi_status, told.status) == (code, status)


def test_the_same_invoice_is_registered_once():
    """Ciò che dice ``recover``: rimandarla fa sapere se la prima era arrivata, e con quale numero."""
    transport, wire = _simulated("timeout_after")
    for _ in range(2):
        with pytest.raises(ProviderError) as lost_or_refused:
            run(transport.transmit(PLAIN, INVOICE))
    told = str(lost_or_refused.value)
    assert lost_or_refused.value.code == "415" and "serie 2026, número 157" in told and wire.documents[0].key in told
    transport, _ = _simulated("rejected")  # una fattura rifiutata si può rifare
    assert run(transport.transmit(PLAIN, INVOICE)).provider_id != run(transport.transmit(PLAIN, INVOICE)).provider_id


def test_what_face_does_not_take():
    transport, wire = _simulated()
    changed = replace(READY, content=SIGNED.replace(b"12.50", b"12.60", 1))
    code, why = _refused(transport, changed)
    assert code == "428" and "La firma de la factura es incorrecta" in why
    other = b'<Pedido><Signature xmlns="http://www.w3.org/2000/09/xmldsig#"/></Pedido>'
    assert _refused(transport, replace(READY, content=other))[0] == "408"
    with pytest.raises(DocumentRejected) as large:
        run(transport.transmit(replace(READY, content=SIGNED + b"\n" * (6 * 1024 * 1024)), INVOICE))
    assert large.value.raw["status_code"] == 413 and wire.documents == []
    with pytest.raises(CredentialsRejected, match="no está dado de alta"):
        run(_simulated("bad_credentials")[0].transmit(READY, INVOICE))


def test_the_policy_of_the_signature(monkeypatch):
    invoice = replace(INVOICE, number="158")
    with monkeypatch.context() as patched:
        patched.setattr("einvoice.xades.FACTURAE_POLICY_ID", "https://example.com/otra-politica.pdf")
        signed = sign_facturae(get_renderer("facturae", details=DETAILS).render(invoice).content, P12, "pw")
    assert _refused(_simulated()[0], replace(READY, content=signed), invoice)[0] == "440"


@pytest.mark.parametrize(("before", "after"), [
    (b"REGAGE25", b"REGAGE26"), (b'wsu:Id="body"', b'wsu:Id="other"'), (b'URI="#certificate"', b'URI="#body"'),
    (b"xmlenc#sha256", b"xmldsig#sha1"), (b"rsa-sha1", b"rsa-sha256"), (b"<ds:SignatureValue>", b"<ds:SignatureValue>AAAA"),
    (b"wsse:Security", b"wsse:Seguridad")])
def test_a_call_changed_on_the_way_is_not_signed(before, after):
    call = _asked("consultarFactura", f"<numeroRegistro>{REGISTERED}</numeroRegistro>")
    assert is_signed(call) and before in call
    assert not is_signed(call.replace(before, after))
    answer = _handled(_simulated()[1], call.replace(before, after))
    assert answer.status == 200 and b"<codigo>100</codigo>" in answer.body and b"xsi:nil" in answer.body


_FILE = f"<factura><factura>{base64.b64encode(SIGNED).decode()}</factura><nombre>f</nombre><mime>%s</mime></factura>"


@pytest.mark.parametrize(("operation", "content", "code"), [
    ("enviarFactura", f"<request><correo></correo>{_FILE % 'application/xml'}<anexos></anexos></request>", 310),
    ("enviarFactura", f"<request><correo>a@b.es</correo>{_FILE % 'application/xml'}</request>", 310),
    ("enviarFactura", f"<request><correo>yo</correo>{_FILE % 'application/xml'}<anexos></anexos></request>", 436),
    ("enviarFactura", f"<request><correo>a@b.es</correo>{_FILE % 'text/xml'}<anexos></anexos></request>", 311),
    ("enviarFactura", "", 310), ("consultarFactura", "", 303), ("anularFactura", "<numeroRegistro>1</numeroRegistro>", 303)])
def test_the_simulator_refuses_in_the_words_of_face(operation, content, code):
    answer = _handled(_simulated()[1], _asked(operation, content), operation)
    assert answer.status == 200 and f"<codigo>{code}</codigo>".encode() in answer.body


@pytest.mark.parametrize(("why", "code"), [("", 302), ("a" * 256, 900)])
def test_a_cancellation_wants_a_reason(why, code):
    transport, wire = _simulated()
    number = run(transport.transmit(PLAIN, INVOICE)).provider_id
    asked = f"<numeroRegistro>{number}</numeroRegistro><motivo>{why}</motivo>"
    answer = _handled(wire, _asked("anularFactura", asked), "anularFactura")
    assert f"<codigo>{code}</codigo>".encode() in answer.body


def test_a_request_that_is_not_of_the_service():
    _, wire = _simulated()
    call = _asked("consultarEstados")
    assert _handled(wire, call, "consultarEstados").status == 200
    assert _handled(wire, call).status == 400  # SOAPAction dice un'altra operazione
    assert _handled(wire, _asked("consultarNIFs"), "consultarNIFs").status == 404
    broken = _handled(wire, b"<html/>", "enviarFactura")
    assert broken.status == 500 and b"faultcode" in broken.body
