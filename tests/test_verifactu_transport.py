"""The VERI*FACTU transport, without the network: what it sends, where, and
how it reads what comes back. The HTTP layer is ``httpx.MockTransport``; the
TLS context is built for real from a generated PKCS#12, because «the
certificate opens and OpenSSL accepts it» is the part that fails in
production."""
from __future__ import annotations

import asyncio
import datetime as dt
import ssl

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import pkcs12
from cryptography.x509.oid import NameOID
from lxml import etree

from einvoice.errors import ProviderConfigError, ProviderError, ProviderUnreachable
from einvoice.transport import TransportConfig, get_transport, transport_for_provider
from einvoice.transport.base import STATUS_ACCEPTED, STATUS_REJECTED, STATUS_UNKNOWN
from einvoice.transport.providers import preset_for
from einvoice.transport.verifactu import VerifactuTransport, client_ssl_context
from einvoice.verifactu import ENDPOINTS, VerifactuFault, VerifactuRenderer, build_submission
from test_verifactu import AT, SOFTWARE, _answer, _invoice, _line, _record, assert_valid

SOAP = "{http://schemas.xmlsoap.org/soap/envelope/}"


def _p12(passphrase: bytes = b"pw") -> bytes:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "89890001K Prueba")])
    now = dt.datetime.now(dt.UTC)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(days=1)).not_valid_after(now + dt.timedelta(days=30))
            .sign(key, hashes.SHA256()))
    return pkcs12.serialize_key_and_certificates(
        b"t", key, cert, None, serialization.BestAvailableEncryption(passphrase))


class _Recorder:
    def __init__(self, reply: bytes, status: int = 200):
        self.reply, self.status, self.requests = reply, status, []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(self.status, content=self.reply,
                              headers={"Content-Type": "text/xml; charset=utf-8"})

    def factory(self):
        return lambda: httpx.AsyncClient(transport=httpx.MockTransport(self))


def _transport(recorder: _Recorder, **config) -> VerifactuTransport:
    return VerifactuTransport(TransportConfig(name="verifactu", **config),
                              client_factory=recorder.factory())


SUBMISSION = build_submission([_record()], taxpayer_name="Restaurante El Sol SL",
                              taxpayer_nif="89890001K")


def test_it_posts_a_soap_envelope_to_the_test_endpoint():
    recorder = _Recorder(_answer("Correcto", _line("A-2026/157", "Correcto")))
    answer = asyncio.run(_transport(recorder, sandbox=True).send(SUBMISSION))
    request = recorder.requests[0]
    assert str(request.url) == ENDPOINTS["test"]
    assert request.headers["content-type"] == "text/xml; charset=utf-8"
    assert request.headers["soapaction"] == '""'
    envelope = etree.fromstring(request.content)
    body = envelope.find(f"{SOAP}Body")[0]
    assert_valid(etree.tostring(body))
    assert answer.status == "Correcto" and answer.records[0].accepted


@pytest.mark.parametrize("config,endpoint", [
    ({"sandbox": False}, ENDPOINTS["production"]),
    ({"sandbox": False, "extra": {"seal": True}}, ENDPOINTS["production_seal"]),
    ({"sandbox": True, "extra": {"seal": True}}, ENDPOINTS["test_seal"]),
    ({"sandbox": False, "base_url": "https://proxy.example/verifactu"}, "https://proxy.example/verifactu"),
])
def test_the_endpoint_follows_environment_and_certificate(config, endpoint):
    recorder = _Recorder(_answer("Correcto", _line("A-2026/157", "Correcto")))
    asyncio.run(_transport(recorder, **config).send(SUBMISSION))
    assert str(recorder.requests[0].url) == endpoint


def test_the_wsdl_endpoints_are_the_published_ones():
    """SistemaFacturacion.wsdl (tikeV1.0), ports SistemaVerifactu*."""
    assert ENDPOINTS == {
        "production": "https://www1.agenciatributaria.gob.es/wlpl/TIKE-CONT/ws/SistemaFacturacion/VerifactuSOAP",
        "production_seal": "https://www10.agenciatributaria.gob.es/wlpl/TIKE-CONT/ws/SistemaFacturacion/VerifactuSOAP",
        "test": "https://prewww1.aeat.es/wlpl/TIKE-CONT/ws/SistemaFacturacion/VerifactuSOAP",
        "test_seal": "https://prewww10.aeat.es/wlpl/TIKE-CONT/ws/SistemaFacturacion/VerifactuSOAP",
    }


def test_a_fault_comes_back_as_a_fault_even_with_http_500():
    fault = (b'<env:Envelope xmlns:env="http://schemas.xmlsoap.org/soap/envelope/"><env:Body>'
             b"<env:Fault><faultcode>env:Server</faultcode><faultstring>Codigo[4108].Error "
             b"t\xc3\xa9cnico al obtener el certificado.</faultstring></env:Fault></env:Body></env:Envelope>")
    with pytest.raises(VerifactuFault) as info:
        asyncio.run(_transport(_Recorder(fault, status=500), sandbox=True).send(SUBMISSION))
    assert info.value.code == 4108 and info.value.retryable


def test_an_http_error_without_soap_is_a_retryable_provider_error():
    with pytest.raises(ProviderError) as info:
        asyncio.run(_transport(_Recorder(b"<html>busy</html>", status=503), sandbox=True).send(SUBMISSION))
    assert info.value.raw["retryable"] is True


def test_a_network_failure_is_a_provider_error():
    def boom(request):
        raise httpx.ConnectError("no route")
    transport = VerifactuTransport(
        TransportConfig(name="verifactu"),
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(boom)))
    with pytest.raises(ProviderUnreachable, match="Errore di rete"):
        asyncio.run(transport.send(SUBMISSION))


def test_transmit_reports_the_record_outcome():
    renderer = VerifactuRenderer(software=SOFTWARE, previous=None, generated_at=AT)
    rendered = renderer.render(_invoice())
    accepted = _Recorder(_answer("ParcialmenteCorrecto",
                                 _line("A-2026/157", "AceptadoConErrores", "2005")))
    result = asyncio.run(_transport(accepted, sandbox=True).transmit(rendered, _invoice()))
    assert result.status == STATUS_ACCEPTED and result.provider_id == "A-YDSW8NLFLANWPM"
    assert "2005" in (result.message or "") and result.raw["wait_seconds"] == 60
    rejected = _Recorder(_answer("Incorrecto", _line("A-2026/157", "Incorrecto", "1100")))
    result = asyncio.run(_transport(rejected, sandbox=True).transmit(rendered, _invoice()))
    assert result.status == STATUS_REJECTED


def test_transmit_refuses_a_document_that_is_not_a_registration():
    from einvoice.formats.base import RenderedDocument

    with pytest.raises(ProviderConfigError, match="VerifactuRenderer"):
        asyncio.run(_transport(_Recorder(b"")).transmit(
            RenderedDocument("facturae", b"<x/>", "application/xml", "f.xml"), _invoice()))


def test_status_is_in_the_answer_not_in_a_poll():
    status = asyncio.run(_transport(_Recorder(b"")).fetch_status("CSV"))
    assert status.status == STATUS_UNKNOWN


def test_the_client_certificate_opens_into_a_tls_context():
    ctx = client_ssl_context(p12=_p12(), passphrase="pw")
    assert isinstance(ctx, ssl.SSLContext)
    assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname


def test_a_wrong_passphrase_or_no_certificate_is_a_configuration_error():
    with pytest.raises(ProviderConfigError, match="passphrase"):
        client_ssl_context(p12=_p12(), passphrase="sbagliata")
    with pytest.raises(ProviderConfigError, match="certificato"):
        client_ssl_context()


def test_the_registry_and_the_preset_build_the_transport():
    assert isinstance(get_transport("verifactu"), VerifactuTransport)
    t = transport_for_provider("verifactu", password="pw", extra={"p12_path": "/x.p12"})
    assert isinstance(t, VerifactuTransport)
    assert t.endpoint == ENDPOINTS["test"]                      # sandbox by default
    assert transport_for_provider("verifactu", sandbox=False, password="pw").endpoint == \
        ENDPOINTS["production"]
    assert preset_for("verifactu").sandbox_url == ENDPOINTS["test"]
