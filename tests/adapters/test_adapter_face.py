"""Il servizio web di FACe, contro il suo manuale.

«Manual SOAP Retrocompatible facturasspp» (https://administracionelectronica.gob.es/ctt/resources/Soluciones/334/
Descargas/Manual%20SOAP%20Retrocompatible%20facturasspp.pdf?idIniciativa=334&idElemento=27016), letto il 2026-12-26:
richieste e risposte RPC-Literal dei §5.2.1-5.2.4, firma delle chiamate del §4.2, stati del §5.3, codici del §5.4.
La firma si ricontrolla qui con ``lxml``, che l'adattatore non usa.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, padding
from cryptography.hazmat.primitives.serialization import BestAvailableEncryption, pkcs12
from lxml import etree

from einvoice import get_renderer
from einvoice.errors import (
    CredentialsRejected,
    DocumentRejected,
    OutcomeUnknown,
    ProviderConfigError,
    ProviderError,
    ProviderUnreachable,
    ValidationError,
)
from einvoice.formats.base import RenderedDocument
from einvoice.transport import transport_for_provider
from einvoice.transport.adapters.face import FaceTransport
from einvoice.transport.base import TransportConfig
from einvoice.transport.registry import get_transport
from einvoice.xades import verify_xades
from test_facturae import MATRIX
from test_xades import P12, SIGNED, _signed
from wire_tools import ScriptedWire, lost

TEST, LIVE = "https://se-face-webservice.redsara.es/facturasspp2", "https://webservice.face.gob.es/facturasspp2"
WEB = "{https://webservice.face.gob.es}"
SOAP = "{http://schemas.xmlsoap.org/soap/envelope/}"
DS = "{http://www.w3.org/2000/09/xmldsig#}"
_WSS = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss"
WSSE, WSU = f"{{{_WSS}-wssecurity-secext-1.0.xsd}}", f"{{{_WSS}-wssecurity-utility-1.0.xsd}}"
#: La forma dei numeri di registro negli esempi del Ministero.
REGISTERED = "REGAGE25e00000859271"
NOON = datetime(2026, 12, 26, 11, 0, tzinfo=UTC)
INVOICE, DETAILS = MATRIX["face"]()
PLAIN = get_renderer("facturae", details=DETAILS).render(INVOICE)
READY = replace(PLAIN, content=SIGNED, filename="FC23.xsig")


class _Wire(ScriptedWire):
    """Un filo con l'orologio fermo."""

    @staticmethod
    def now() -> datetime:
        return NOON


def run(work: Any) -> Any:
    return asyncio.run(work)


def _transport(*replies: Any, environment: str | None = "sandbox", password: str | None = "pw", **extra: Any) -> Any:
    return transport_for_provider("face_webservice", wire=_Wire(*replies), environment=environment, password=password,
                                  extra={"p12": P12, **extra})


def _seen(transport: Any) -> list[httpx.Request]:
    return transport._gate.inner.seen


def _soap(inside: str, status: int = 200) -> httpx.Response:
    return httpx.Response(status, headers={"Content-Type": "text/xml; charset=utf-8"}, content=(
        '<?xml version="1.0" encoding="UTF-8"?><SOAP-ENV:Envelope '
        'xmlns:SOAP-ENV="http://schemas.xmlsoap.org/soap/envelope/" xmlns:ns1="https://webservice.face.gob.es">'
        f"<SOAP-ENV:Body>{inside}</SOAP-ENV:Body></SOAP-ENV:Envelope>").encode())


def _answer(operation: str, inside: str, code: str = "0", why: str = "Correcto") -> httpx.Response:
    return _soap(f"<ns1:{operation}Response><return><resultado><codigo>{code}</codigo><descripcion>{why}</descripcion>"
                 f"<codigoSeguimiento/></resultado>{inside}</return></ns1:{operation}Response>")


def _registered(number: str = REGISTERED) -> httpx.Response:
    """§5.2.1.3."""
    return _answer("enviarFactura", (
        f"<factura><numeroRegistro>{number}</numeroRegistro><organoGestor>P00000010</organoGestor>"
        "<unidadTramitadora>P00000010</unidadTramitadora><oficinaContable>P00000010</oficinaContable>"
        "<identificadorEmisor>99999999R</identificadorEmisor><numeroFactura>NUMERO</numeroFactura>"
        "<serieFactura>SERIE</serieFactura><fechaRecepcion>2023-09-17 13:17:48</fechaRecepcion></factura>"))


def _state(code: str = "1200", why: str = "", cancellation: str = "4100", asked: str = "") -> httpx.Response:
    """§5.2.2.3."""
    return _answer("consultarFactura", (
        f"<factura><numeroRegistro>{REGISTERED}</numeroRegistro><tramitacion><codigo>{code}</codigo>"
        "<descripcion>La factura ha sido registrada en el registro electrónico REGAGE</descripcion>"
        f"<motivo>{why}</motivo></tramitacion><anulacion><codigo>{cancellation}</codigo>"
        f"<descripcion>Solicitada anulación</descripcion><motivo>{asked}</motivo></anulacion></factura>"))


def _refusal(operation: str, code: str, why: str) -> httpx.Response:
    return _answer(operation, '<factura xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xsi:nil="true"/>', code,
                   why)


def _fault(who: str, why: str, status: int = 500) -> httpx.Response:
    """SOAP 1.1, §4.4. Il manuale non mostra un esempio."""
    return _soap(f"<SOAP-ENV:Fault><faultcode>SOAP-ENV:{who}</faultcode><faultstring>{why}</faultstring>"
                 "</SOAP-ENV:Fault>", status)


def _canonical(node: Any) -> bytes:
    return etree.tostring(node, method="c14n", exclusive=True, with_comments=False)


def _checked(request: httpx.Request) -> Any:
    """L'operazione chiesta, dopo aver ricontrollato la firma della chiamata."""
    root = etree.fromstring(request.content)
    body, info = root.find(f"{SOAP}Body"), root.find(f".//{DS}SignedInfo")
    token, used = root.find(f".//{WSSE}BinarySecurityToken"), root.find(f".//{DS}KeyInfo//{WSSE}Reference")
    assert info.find(f"{DS}Reference").get("URI") == "#" + body.get(f"{WSU}Id")
    assert used.get("URI") == "#" + token.get(f"{WSU}Id")
    digest = hashlib.sha256(_canonical(body)).digest()
    assert base64.b64decode(info.findtext(f".//{DS}DigestValue")) == digest
    key = x509.load_der_x509_certificate(base64.b64decode(token.text)).public_key()
    key.verify(base64.b64decode(root.findtext(f".//{DS}SignatureValue")), _canonical(info), padding.PKCS1v15(),
               hashes.SHA1())
    operation, = body
    assert request.headers["SOAPAction"] == f'"https://webservice.face.gob.es#{etree.QName(operation).localname}"'
    return operation


def _shape(node: Any) -> Any:
    """I nomi, nell'ordine in cui sono scritti."""
    return (node.tag, [_shape(one) for one in node]) if len(node) else node.tag


# ── l'invio ───────────────────────────────────────────────────────────────


def test_a_signed_invoice_goes_as_the_manual_shows():
    transport = _transport(_registered(), email="correo@correo.com")
    assert type(transport) is FaceTransport
    result = run(transport.transmit(READY, INVOICE))
    request, = _seen(transport)
    assert (request.method, str(request.url)) == ("POST", TEST)
    assert request.headers["Content-Type"] == "text/xml; charset=utf-8"
    assert int(request.headers["Content-Length"]) == len(request.content)  # «el campo Content-Length es obligatorio»
    asked = _checked(request)
    assert _shape(asked) == (f"{WEB}enviarFactura", [("request", [
        "correo", ("factura", ["factura", "nombre", "mime"]), "anexos"])])
    assert [asked.findtext(f"request/{name}") for name in ("correo", "factura/nombre", "factura/mime")] == [
        "correo@correo.com", "FC23.xsig", "application/xml"]
    assert base64.b64decode(asked.findtext("request/factura/factura")) == SIGNED
    assert (result.provider_id, result.status, result.filename) == (REGISTERED, "submitted", "FC23.xsig")
    assert result.raw["factura"]["fechaRecepcion"] == "2023-09-17 13:17:48"
    assert result.transmitted is None  # è partito proprio il file dato


def test_the_call_is_signed_with_the_algorithms_of_the_manual():
    """§4.2: exclusive C14N, RSA con SHA-1, impronta SHA-256, il certificato in un BinarySecurityToken X509v3."""
    transport = _transport(_registered())
    run(transport.transmit(READY, INVOICE))
    root = etree.fromstring(_seen(transport)[0].content)
    named = {etree.QName(node).localname: node.get("Algorithm") for node in root.iter() if node.get("Algorithm")}
    assert named == {
        "CanonicalizationMethod": "http://www.w3.org/2001/10/xml-exc-c14n#",
        "SignatureMethod": "http://www.w3.org/2000/09/xmldsig#rsa-sha1",
        "Transform": "http://www.w3.org/2001/10/xml-exc-c14n#",
        "DigestMethod": "http://www.w3.org/2001/04/xmlenc#sha256"}
    token = root.find(f"{SOAP}Header/{WSSE}Security/{WSSE}BinarySecurityToken")
    assert token.get("ValueType") == f"{_WSS}-x509-token-profile-1.0#X509v3"
    assert token.get("EncodingType") == f"{_WSS}-soap-message-security-1.0#Base64Binary"
    own = pkcs12.load_key_and_certificates(P12, b"pw")[1]
    assert x509.load_der_x509_certificate(base64.b64decode(token.text)) == own


@pytest.mark.parametrize("reason", ["Importe & fecha <erróneos>", "comillas \"dobles\" y 'simples' ]]>", "año\x0b2026 €"])
def test_a_signed_body_is_already_canonical(reason):
    transport = _transport(_answer("anularFactura", "<factura><mensaje>Anulación</mensaje></factura>"))
    run(transport.request_cancellation("REG&<>\r1", reason))
    asked = _checked(_seen(transport)[0])
    assert asked.findtext("numeroRegistro") == "REG&<>\r1"
    assert asked.findtext("motivo") == reason.replace("\x0b", " ")
    content = _seen(transport)[0].content
    assert _canonical(etree.fromstring(content).find(f"{SOAP}Body")) in content


def test_an_unsigned_facturae_is_signed_when_the_caller_says_in_what_role():
    transport = _transport(_registered(), signer_role="tercero")
    result = run(transport.transmit(PLAIN, INVOICE))
    sent = base64.b64decode(_checked(_seen(transport)[0]).findtext("request/factura/factura"))
    signed = verify_xades(sent)
    assert signed.valid and signed.facturae_policy and signed.role == "tercero" and signed.signing_time == NOON
    assert result.transmitted == sent and result.filename.endswith(".xsig")


@pytest.mark.parametrize(("content", "why"), [
    (PLAIN.content, "signer_role"), (b"<Invoice xmlns='urn:oasis:names:specification:ubl:schema:xsd:Invoice-2'/>",
                                     "solo una Facturae"), (b"\x30\x82\x01\x02", "p7m")])
def test_what_is_not_signed_stays_here(content, why):
    transport = _transport()
    with pytest.raises(ValidationError, match=why):
        run(transport.transmit(replace(READY, content=content), INVOICE))
    assert _seen(transport) == []


def test_a_signed_ubl_goes_as_it_is():
    """§5.2.1.1: «el estándar facturae, UBL o CII»."""
    content = (b'<Invoice xmlns="urn:oasis:names:specification:ubl:schema:xsd:Invoice-2">'
               b'<Signature xmlns="http://www.w3.org/2000/09/xmldsig#"/></Invoice>')
    transport = _transport(_registered(), signer_role="emisor")
    run(transport.transmit(RenderedDocument("ubl", content, "application/xml", "f.xml"), INVOICE))
    assert base64.b64decode(_checked(_seen(transport)[0]).findtext("request/factura/factura")) == content


@pytest.mark.parametrize(("own", "asked", "sent"), [
    ("facturas@elsol.example", None, "facturas@elsol.example"), ("facturas@elsol.example", "yo@elsol.es", "yo@elsol.es"),
    (None, None, None), (None, "no es un correo", None)])
def test_the_address_that_hears_about_the_states(own, asked, sent):
    transport = _transport(_registered(), **({"email": asked} if asked else {}))
    invoice = replace(INVOICE, seller=replace(INVOICE.seller, email=own))
    if sent is None:
        with pytest.raises(ValidationError, match="email"):
            run(transport.transmit(READY, invoice))
        assert _seen(transport) == []
    else:
        run(transport.transmit(READY, invoice))
        assert _checked(_seen(transport)[0]).findtext("request/correo") == sent


def test_an_invoice_with_a_mistake_never_leaves():
    transport = _transport()
    with pytest.raises(ValidationError):
        run(transport.transmit(READY, replace(INVOICE, lines=[])))
    assert _seen(transport) == []


# ── le risposte che dicono di no ──────────────────────────────────────────


@pytest.mark.parametrize(("code", "why", "kind"), [
    ("100", "La firma de la petición SOAP no es válida", CredentialsRejected),
    ("200", "Afirma no ha podido obtener información del certificado", CredentialsRejected),
    ("300", "El certificado electrónico no está dado de alta en FACe", CredentialsRejected),
    ("102", "La petición SOAP no está bien construida", ProviderError),
    ("901", "Este método está desactivado", ProviderError),
    ("454", "Imposible validar la firma", ProviderUnreachable),
    ("408", "El formato de la factura es incorrecto", DocumentRejected),
    ("415", "Ya existe una factura con serie 2026, número 157", DocumentRejected),
    ("416", "El número de centros administrativos es incorrecto", DocumentRejected),
    ("428", "La firma de la factura es incorrecta", DocumentRejected),
    ("001", "Ha ocurrido un error", OutcomeUnknown)])
def test_every_refusal_of_an_invoice(code, why, kind):
    """§5.4. Il testo è quello di FACe, col codice accanto."""
    transport = _transport(_refusal("enviarFactura", code, why))
    with pytest.raises(ProviderError) as refused:
        run(transport.transmit(READY, INVOICE))
    assert type(refused.value) is kind and refused.value.code == code
    assert why in str(refused.value) and f"[{code}]" in str(refused.value)
    assert len(_seen(transport)) == 1


@pytest.mark.parametrize("reply", [
    lost(), httpx.Response(200, text="<html>mantenimiento</html>"), httpx.Response(504), _fault("Server", "Error"),
    _fault("Server", "Error", 200), _answer("enviarFactura", "<factura/>"), _refusal("enviarFactura", "001", "Error")])
def test_an_answer_that_does_not_arrive_keeps_the_signed_file(reply):
    """L'originale è quello firmato qui: se FACe l'ha preso non se ne può rifare uno uguale."""
    transport = _transport(reply, signer_role="emisor")
    with pytest.raises(OutcomeUnknown) as unknown:
        run(transport.transmit(PLAIN, INVOICE))
    sent = _checked(_seen(transport)[0]).findtext("request/factura/factura")
    assert unknown.value.raw["transmitted"] == sent
    found = run(transport.recover(PLAIN, INVOICE, raw=unknown.value.raw))
    assert (found.state, found.safe_to_resend, len(_seen(transport))) == ("unknown", False, 1)
    assert "415" in found.message


def test_the_caller_already_has_the_file_it_signed():
    transport = _transport(lost())
    with pytest.raises(OutcomeUnknown) as unknown:
        run(transport.transmit(READY, INVOICE))
    assert "transmitted" not in unknown.value.raw


@pytest.mark.parametrize(("reply", "kind"), [
    (_fault("Client", "Petición no válida"), ProviderError), (_fault("Client.Authentication", "No", 400), ProviderError),
    (httpx.Response(413, text="demasiado grande"), DocumentRejected), (httpx.Response(503), ProviderUnreachable)])
def test_an_invoice_that_was_not_taken(reply, kind):
    transport = _transport(reply)
    with pytest.raises(ProviderError) as refused:
        run(transport.transmit(READY, INVOICE))
    assert type(refused.value) is kind and len(_seen(transport)) == 1


# ── lo stato, l'annullamento, l'accesso ───────────────────────────────────


def test_the_state_of_the_example():
    transport = _transport(_state(cancellation="4200", asked="prueba"))
    told = run(transport.fetch_status(REGISTERED))
    asked = _checked(_seen(transport)[0])
    assert _shape(asked) == (f"{WEB}consultarFactura", ["numeroRegistro"])
    assert asked.findtext("numeroRegistro") == REGISTERED
    assert (told.status, told.sdi_status) == ("submitted", "1200")
    assert told.message == ("La factura ha sido registrada en el registro electrónico REGAGE. "
                            "Solicitada anulación: prueba")


@pytest.mark.parametrize(("code", "status"), [
    ("1200", "submitted"), ("1300", "delivered"), ("2400", "accepted"), ("2500", "accepted"), ("2600", "rejected"),
    ("3100", "rejected"), ("1400", "unknown")])
def test_the_states_of_table_51(code, status):
    transport = _transport(_state(code, why="Sin presupuesto"))
    told = run(transport.fetch_status(REGISTERED))
    assert (told.status, told.sdi_status) == (status, code)
    assert told.message == "La factura ha sido registrada en el registro electrónico REGAGE: Sin presupuesto"


def test_a_state_of_the_caller_is_added_to_ours():
    transport = _transport(_state("1400"), _state("1300"), status_map={"1400": "pending"})
    assert [run(transport.fetch_status(REGISTERED)).status for _ in range(2)] == ["pending", "delivered"]


def test_a_read_is_asked_again_and_a_cancellation_is_not(no_waiting):
    transport = _transport(httpx.Response(503), _refusal("consultarFactura", "454", "Imposible validar"), _state())
    assert run(transport.fetch_status(REGISTERED)).status == "submitted"
    assert no_waiting == [0.5, 1.5]
    transport = _transport(*[httpx.Response(503)] * 3)
    with pytest.raises(ProviderUnreachable):
        run(transport.check_access())
    assert len(_seen(transport)) == 3
    transport = _transport(httpx.Response(503))
    with pytest.raises(ProviderUnreachable):
        run(transport.request_cancellation(REGISTERED, "Importe erróneo"))
    assert len(_seen(transport)) == 1


@pytest.mark.parametrize(("reply", "why"), [
    (_refusal("consultarFactura", "303", "No existe factura con el número de registro especificado"), "303"),
    (_fault("Server", "Error interno"), "Error interno"), (_answer("consultarFactura", "<factura/>"), "stato"),
    (httpx.Response(200, text="<html>"), "non è quella del servizio")])
def test_a_state_nobody_can_read(reply, why):
    with pytest.raises(ProviderError, match=why) as unread:
        run(_transport(reply).fetch_status(REGISTERED))
    assert type(unread.value) is ProviderError


def test_a_cancellation_is_a_request_to_the_office():
    """§5.2.3: decide l'ente, e il motivo arriva a 255 caratteri."""
    transport = _transport(_answer("anularFactura", (
        f"<factura><numeroRegistro>{REGISTERED}</numeroRegistro><mensaje>Anulación solicitada correctamente</mensaje>"
        "</factura>")), _refusal("anularFactura", "305", "La factura fue rechazada, no se permite solicitar anulación"))
    assert run(transport.request_cancellation(REGISTERED, " Importe\nerróneo ")) == "Anulación solicitada correctamente"
    asked = _checked(_seen(transport)[0])
    assert _shape(asked) == (f"{WEB}anularFactura", ["numeroRegistro", "motivo"])
    assert (asked.findtext("numeroRegistro"), asked.findtext("motivo")) == (REGISTERED, "Importe erróneo")
    with pytest.raises(ProviderError, match="fue rechazada") as refused:
        run(transport.request_cancellation(REGISTERED, "Importe erróneo"))
    assert type(refused.value) is ProviderError and refused.value.code == "305"
    for reason in ("", "  ", "a" * 256):
        with pytest.raises(ValueError, match="255"):
            run(transport.request_cancellation(REGISTERED, reason))
    assert len(_seen(transport)) == 2


def test_access_is_tried_with_a_call_that_writes_nothing():
    transport = _transport(_answer("consultarEstados", "<estados><estado><nombre>Registrada</nombre><codigo>1200"
                                                       "</codigo></estado></estados>"),
                           _refusal("consultarEstados", "300", "El certificado no está dado de alta en FACe"))
    assert run(transport.check()).access == "accepted"
    assert _shape(_checked(_seen(transport)[0])) == f"{WEB}consultarEstados"
    assert run(transport.check()).access == "refused"


# ── il certificato e gli ambienti ─────────────────────────────────────────


@pytest.mark.parametrize(("environment", "url"), [("sandbox", TEST), ("production", LIVE)])
def test_every_environment_has_its_address(environment, url):
    transport = _transport(_state(), environment=environment)
    run(transport.fetch_status(REGISTERED))
    assert str(_seen(transport)[0].url) == url


def _elliptic() -> bytes:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "Prueba")])
    certificate = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
                   .serial_number(1).not_valid_before(datetime(2026, 1, 1, tzinfo=UTC))
                   .not_valid_after(datetime(2027, 1, 1, tzinfo=UTC)).sign(key, hashes.SHA256()))
    return pkcs12.serialize_key_and_certificates(b"t", key, certificate, None, BestAvailableEncryption(b"pw"))


@pytest.mark.parametrize(("extra", "password", "why"), [
    ({"p12": None}, "pw", r"extra\['p12'\]"), ({"p12": None, "p12_path": "/secreto/cliente.p12"}, "pw", "No such file"),
    ({}, "otra", "passphrase"), ({"p12": b"x"}, "pw", "PKCS#12"), ({"p12": _elliptic()}, "pw", "RSA"),
    ({"signer_role": "venditore"}, "pw", "emisor")])
def test_a_certificate_that_does_not_serve_is_said_at_once(extra, password, why):
    with pytest.raises(ProviderConfigError, match=why) as refused:
        _transport(environment="production", password=password, **extra)
    assert "secreto" not in str(refused.value) and "otra" not in str(refused.value)


def test_the_archive_can_be_a_file(tmp_path):
    (tmp_path / "integrador.p12").write_bytes(P12)
    transport = _transport(_state(), p12=None, p12_path=tmp_path / "integrador.p12")
    assert run(transport.fetch_status(REGISTERED)).status == "submitted"


def test_the_form_without_an_environment_speaks_at_the_first_call():
    transport = get_transport("hub", TransportConfig(name="face_webservice", password="pw"))
    assert type(transport) is FaceTransport
    for call in (transport.transmit(READY, INVOICE), transport.fetch_status(REGISTERED), transport.check_access()):
        with pytest.raises(ProviderError, match="portale degli integratori"):
            run(call)


def test_two_signatures_of_the_same_invoice_differ():
    """Perciò il file firmato si restituisce: rifarlo non dà gli stessi byte."""
    assert _signed() != SIGNED and verify_xades(_signed()).valid
