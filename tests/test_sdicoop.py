"""SdICoop: the client and the endpoint helpers, against the official WSDL/XSD.

Nothing here reaches SdI — that needs an accredited channel. What can be
proved without it is proved against the Agency's own description of the
services (``tests/schemas/sdicoop``): the messages we write are valid for the
XSD, the ones SdI writes are read, the SOAP actions are the WSDL's, and the
client tells "not sent" apart from "maybe sent".
"""
import asyncio
import base64
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from xml.etree import ElementTree as ET

import httpx
import pytest
from lxml import etree

from einvoice.errors import (
    CredentialsRejected,
    DocumentRejected,
    ProviderConfigError,
    ProviderError,
    ProviderUnreachable,
    ValidationError,
)
from einvoice.formats.base import RenderedDocument
from einvoice.mock.model import Finding
from einvoice.mock.sdi import build_receipt
from einvoice.transport import TransportConfig, get_transport
from einvoice.transport.sdicoop import (
    NS_RICEZIONE,
    NS_SOAP,
    NS_TRASMISSIONE,
    SOAP_ACTIONS,
    SdiCoopFault,
    SdiCoopTransport,
    _resolve_mtom,
    build_soap_request,
    parse_sdicoop_request,
    sdicoop_fault,
    sdicoop_response,
)

SCHEMAS = Path(__file__).parent / "schemas" / "sdicoop"
FILENAME = "IT01234567897_00001.xml"
SDI_ID = "123456789"
XML = b"<?xml version='1.0'?><p:FatturaElettronica xmlns:p='x'/>"


def _schema(name: str) -> etree.XMLSchema:
    return etree.XMLSchema(etree.parse(str(SCHEMAS / name)))


def _payload(body: bytes, content_type: str) -> etree._Element:
    """The element inside soap:Body, MTOM resolved, as lxml sees it."""
    envelope = etree.fromstring(_resolve_mtom(body, content_type))
    return envelope.find(f"{{{NS_SOAP}}}Body")[0]


def _receipt(kind: str, *, flow: str = "pa", **kw) -> bytes:
    return build_receipt(kind, flow=flow, sdi_id=SDI_ID, invoice_filename=FILENAME, content=XML,
                         received_at=datetime(2026, 12, 1, 10, tzinfo=UTC), **kw).content


def _sdi_call(element: str, namespace: str, fields: list[tuple[str, bytes | str]]) -> bytes:
    """A request as SdI would send it to our endpoint (inline base64)."""
    inner = "".join(
        f"<{tag}>{base64.b64encode(value).decode() if isinstance(value, bytes) else value}</{tag}>"
        for tag, value in fields)
    return (f'<soapenv:Envelope xmlns:soapenv="{NS_SOAP}"><soapenv:Body>'
            f'<t:{element} xmlns:t="{namespace}">{inner}</t:{element}>'
            f"</soapenv:Body></soapenv:Envelope>").encode()


# ── the description of the services ─────────────────────────────────────────


def _wsdl_actions(name: str) -> dict[str, str]:
    wsdl = ET.parse(SCHEMAS / name).getroot()
    found = {}
    for op in wsdl.iter("{http://schemas.xmlsoap.org/wsdl/}operation"):
        action = op.find("{http://schemas.xmlsoap.org/wsdl/soap/}operation")
        if action is not None:
            found[op.get("name")] = action.get("soapAction")
    return found


def test_soap_actions_are_the_ones_the_wsdl_declares():
    """A typo in a soapAction is a call SdI routes nowhere; the WSDL decides."""
    assert _wsdl_actions("SdIRiceviFile_v1.0.wsdl")["RiceviFile"] == SOAP_ACTIONS["RiceviFile"]
    assert _wsdl_actions("SdIRiceviNotifica_v1.0.wsdl")["NotificaEsito"] == SOAP_ACTIONS["NotificaEsito"]
    trasm = _wsdl_actions("TrasmissioneFatture_v1.1.wsdl")
    assert trasm["RicevutaConsegna"] == SOAP_ACTIONS["RicevutaConsegna"]
    assert trasm["NotificaScarto"] == SOAP_ACTIONS["NotificaScarto"]
    assert trasm["NotificaEsito"] == SOAP_ACTIONS["NotificaEsitoTrasmissione"]
    assert trasm["NotificaDecorrenzaTermini"] == SOAP_ACTIONS["NotificaDecorrenzaTerminiTrasmissione"]
    assert trasm["AttestazioneTrasmissioneFattura"] == SOAP_ACTIONS["AttestazioneTrasmissioneFattura"]
    ricez = _wsdl_actions("RicezioneFatture_v1.0.wsdl")
    assert ricez["RiceviFatture"] == SOAP_ACTIONS["RiceviFatture"]
    assert ricez["NotificaDecorrenzaTermini"] == SOAP_ACTIONS["NotificaDecorrenzaTerminiRicezione"]


# ── what we send to SdI ─────────────────────────────────────────────────────


def test_the_upload_validates_against_the_official_types():
    body, headers = build_soap_request("RiceviFile", [("NomeFile", FILENAME), ("File", XML)], mtom=False)

    payload = _payload(body, headers["Content-Type"])
    # SdIRiceviFile_v1.0.wsdl imports TrasmissioneTypes_v1.0.xsd.
    _schema("TrasmissioneTypes_v1.0.xsd").assertValid(payload)
    assert headers["SOAPAction"] == f'"{SOAP_ACTIONS["RiceviFile"]}"'


def test_mtom_carries_the_file_as_a_binary_part_and_resolves_to_the_same_message():
    """§3.1.2 prescribes MTOM: the file is a MIME part, the XML points at it."""
    body, headers = build_soap_request("RiceviFile", [("NomeFile", FILENAME), ("File", XML)])

    assert headers["Content-Type"].startswith("multipart/related")
    assert 'type="application/xop+xml"' in headers["Content-Type"]
    assert XML in body and base64.b64encode(XML) not in body
    payload = _payload(body, headers["Content-Type"])
    _schema("TrasmissioneTypes_v1.0.xsd").assertValid(payload)
    assert base64.b64decode(payload.find("File").text) == XML


def test_the_customer_outcome_validates_against_the_reception_types():
    ec = b"<EsitoCommittente/>"
    body, headers = build_soap_request("NotificaEsito", [
        ("IdentificativoSdI", SDI_ID), ("NomeFile", "IT01234567897_00001_EC_001.xml"), ("File", ec)])

    _schema("RicezioneTypes_v1.0.xsd").assertValid(_payload(body, headers["Content-Type"]))


def test_text_is_escaped_inside_the_envelope():
    body, headers = build_soap_request("NotificaEsito", [
        ("IdentificativoSdI", "1</IdentificativoSdI><x>"), ("NomeFile", "a"), ("File", b"x")], mtom=False)

    assert b"<x>" not in body
    assert _payload(body, headers["Content-Type"]).find("IdentificativoSdI").text == "1</IdentificativoSdI><x>"


# ── what SdI calls on our endpoints ─────────────────────────────────────────

_TRASMISSIONE = [
    ("ricevutaConsegna", "RicevutaConsegna", "RC"),
    ("notificaScarto", "NotificaScarto", "NS"),
    ("notificaMancataConsegna", "NotificaMancataConsegna", "MC"),
    ("notificaEsito", "NotificaEsito", "NE"),
    ("notificaDecorrenzaTermini", "NotificaDecorrenzaTermini", "DT"),
    ("attestazioneTrasmissioneFattura", "AttestazioneTrasmissioneFattura", "AT"),
]


@pytest.mark.parametrize(("element", "operation", "kind"), _TRASMISSIONE)
def test_every_receipt_operation_is_read_into_the_receipt_it_carries(element, operation, kind):
    kw = {"findings": [Finding(code="00404", message="Fattura duplicata")]} if kind == "NS" else {}
    body = _sdi_call(element, NS_TRASMISSIONE, [
        ("IdentificativoSdI", SDI_ID), ("NomeFile", f"IT01234567897_00001_{kind}_001.xml"),
        ("File", _receipt(kind, **kw))])
    # The request itself is what TrasmissioneFatture_v1.1.wsdl describes.
    _schema("TrasmissioneTypes_v1.1.xsd").assertValid(_payload(body, "text/xml"))

    message = parse_sdicoop_request(body, "text/xml; charset=utf-8")

    assert (message.service, message.operation) == ("TrasmissioneFatture", operation)
    assert message.receipt is not None and message.receipt.kind == kind
    assert message.sdi_id == SDI_ID
    assert sdicoop_response(message) == (202, {}, b""), "one-way: empty answer"
    if kind == "NS":
        assert message.to_notification().message.startswith("[00404]")


def test_an_mtom_call_is_read_like_an_inline_one():
    receipt = _receipt("RC")
    body, headers = build_soap_request("RiceviFile", [("NomeFile", "x"), ("File", receipt)])
    # Same multipart machinery, SdI's element: swap the payload.
    body = body.replace(b"fileSdIAccoglienza", b"ricevutaConsegna").replace(
        b"<NomeFile>x</NomeFile>",
        f"<IdentificativoSdI>{SDI_ID}</IdentificativoSdI><NomeFile>IT01234567897_00001_RC_001.xml</NomeFile>".encode())

    message = parse_sdicoop_request(body, headers["Content-Type"])

    assert message.receipt.kind == "RC" and message.file == receipt


def test_an_invoice_received_is_opened_and_answered_er01(tmp_path):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.serialization import pkcs12
    from cryptography.x509.oid import NameOID

    from einvoice.signer import sign_cades

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Fornitore")])
    now = datetime.now(UTC)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(7).not_valid_before(now).not_valid_after(now + timedelta(days=365))
            .sign(key, hashes.SHA256()))
    p7m = sign_cades(XML, pkcs12.serialize_key_and_certificates(b"f", key, cert, None,
                                                                 serialization.NoEncryption()))
    metadata = _receipt("MT", flow="b2b")
    body = _sdi_call("fileSdIConMetadati", NS_RICEZIONE, [
        ("IdentificativoSdI", SDI_ID), ("NomeFile", "IT09876543217_0000A.xml.p7m"), ("File", p7m),
        ("NomeFileMetadati", "IT09876543217_0000A_MT_001.xml"), ("Metadati", metadata)])
    _schema("RicezioneTypes_v1.0.xsd").assertValid(_payload(body, "text/xml"))

    message = parse_sdicoop_request(body)
    status, headers, answer = sdicoop_response(message)

    assert message.operation == "RiceviFatture"
    assert message.invoice_xml == XML, "the .p7m envelope is opened"
    assert message.receipt.kind == "MT"
    assert message.to_notification() is None, "an invoice received moves no issued document"
    assert status == 200
    answer_payload = _payload(answer, headers["Content-Type"])
    _schema("RicezioneTypes_v1.0.xsd").assertValid(answer_payload)
    assert answer_payload.find("Esito").text == "ER01"


def test_a_receipt_that_cannot_be_read_is_still_acknowledged():
    """The call is well formed: refusing it makes SdI retry the same file."""
    body = _sdi_call("ricevutaConsegna", NS_TRASMISSIONE, [
        ("IdentificativoSdI", SDI_ID), ("NomeFile", "IT01234567897_00001_RC_001.xml"), ("File", b"not xml")])

    message = parse_sdicoop_request(body)

    assert message.receipt is None and message.problem
    assert sdicoop_response(message)[0] == 202


@pytest.mark.parametrize("body", [
    b"<x/>",
    b'<?xml version="1.0"?><!DOCTYPE e [<!ENTITY a "aaaa">]><e>&a;</e>',
    _sdi_call("qualcosaltro", NS_TRASMISSIONE, [("IdentificativoSdI", SDI_ID)]),
    _sdi_call("ricevutaConsegna", NS_TRASMISSIONE, [("NomeFile", "a"), ("File", b"x")]),
])
def test_anything_else_is_a_fault(body):
    with pytest.raises(SdiCoopFault):
        parse_sdicoop_request(body)
    status, _, fault = sdicoop_fault("no")
    assert status == 500 and b"<soapenv:Fault>" in fault


# ── the client ─────────────────────────────────────────────────────────────


def _transport(handler, **extra) -> SdiCoopTransport:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return get_transport("sdicoop", TransportConfig(
        name="sdicoop", base_url="https://sdi.example/ricevi_file", environment="production",
        extra={"client_cert": "c.pem", "client_key": "k.pem", "http_client": client,
               "notifica_url": "https://sdi.example/ricevi_notifica", **extra}))


class _NoInvoice:
    def validate(self):
        return None


def _rendered(content: bytes = XML, filename: str = FILENAME) -> RenderedDocument:
    return RenderedDocument(standard="fatturapa", content=content, mime="application/xml", filename=filename)


def _answer(fields: str, namespace: str = NS_TRASMISSIONE, element: str = "rispostaSdIRiceviFile") -> httpx.Response:
    return httpx.Response(200, headers={"content-type": "text/xml"}, content=(
        f'<s:Envelope xmlns:s="{NS_SOAP}"><s:Body><t:{element} xmlns:t="{namespace}">{fields}'
        f"</t:{element}></s:Body></s:Envelope>").encode())


def test_transmit_sends_one_mtom_call_and_reads_the_sdi_identifier():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _answer(f"<IdentificativoSdI>{SDI_ID}</IdentificativoSdI>"
                       "<DataOraRicezione>2026-12-08T10:00:00+01:00</DataOraRicezione>")

    result = asyncio.run(_transport(handler).transmit(_rendered(), _NoInvoice()))

    assert result.status == "submitted" and result.sdi_id == SDI_ID
    assert result.provider_id == FILENAME
    request = seen[0]
    assert request.headers["SOAPAction"] == f'"{SOAP_ACTIONS["RiceviFile"]}"'
    payload = _payload(request.content, request.headers["content-type"])
    _schema("TrasmissioneTypes_v1.0.xsd").assertValid(payload)


@pytest.mark.parametrize("code, kind, retryable", [
    ("EI01", DocumentRejected, False), ("EI02", ProviderUnreachable, True),
    ("EI03", CredentialsRejected, False), ("EI04", DocumentRejected, False),
    ("EI99", ProviderError, False)])
def test_an_sdi_refusal_is_raised_with_its_code(code, kind, retryable):
    transport = _transport(lambda r: _answer(
        "<IdentificativoSdI>0</IdentificativoSdI><DataOraRicezione>2026-12-08T10:00:00Z</DataOraRicezione>"
        f"<Errore>{code}</Errore>"))
    with pytest.raises(ProviderError) as caught:
        asyncio.run(transport.transmit(_rendered(), _NoInvoice()))
    error = caught.value
    assert type(error) is kind and error.status == "error"
    assert (error.code, error.retryable, error.raw["retryable"]) == (code, retryable, retryable)
    assert code in str(error) and error.raw["Errore"] == code


def test_a_lost_answer_is_an_unknown_outcome_not_a_failure():
    """The file may be at SdI: 'error' would invite a resend under a new name."""
    def handler(request):
        raise httpx.ReadTimeout("no answer", request=request)

    with pytest.raises(ProviderError) as caught:
        asyncio.run(_transport(handler).transmit(_rendered(), _NoInvoice()))

    assert caught.value.status == "unknown"
    assert "STESSO nome file" in str(caught.value)


def test_a_refused_connection_is_a_plain_error():
    def handler(request):
        raise httpx.ConnectError("refused", request=request)

    with pytest.raises(ProviderError) as caught:
        asyncio.run(_transport(handler).transmit(_rendered(), _NoInvoice()))

    assert caught.value.status == "error"


def test_the_checks_sdi_would_make_happen_before_the_call():
    calls = []
    transport = _transport(lambda r: calls.append(r) or _answer(""))

    with pytest.raises(ValidationError):
        asyncio.run(transport.transmit(_rendered(filename="fattura.xml"), _NoInvoice()))
    with pytest.raises(ValidationError):
        asyncio.run(transport.transmit(_rendered(content=b"x" * 5_000_001), _NoInvoice()))
    assert calls == []


def test_configuration_needs_https_the_certificate_and_an_explicit_endpoint():
    with pytest.raises(ProviderConfigError):
        get_transport("sdicoop", TransportConfig(name="sdicoop", environment="production",
                                                 extra={"client_cert": "c", "client_key": "k"}))
    with pytest.raises(ProviderConfigError):
        get_transport("sdicoop", TransportConfig(name="sdicoop", base_url="http://servizi.fatturapa.it/ricevi_file",
                                                 environment="production",
                                                 extra={"client_cert": "c", "client_key": "k"}))
    with pytest.raises(ProviderConfigError):
        get_transport("sdicoop", TransportConfig(name="sdicoop", base_url="https://x",
                                                 environment="production"))


def test_there_is_no_status_to_poll_and_the_transport_says_so():
    status = asyncio.run(_transport(lambda r: _answer("")).fetch_status(FILENAME))

    assert status.status == "unknown"
    assert "TrasmissioneFatture" in status.message


def test_the_customer_outcome_reads_the_rejection_of_the_outcome():
    se = _receipt("NS")  # any SdI message stands in for the ScartoEsito file
    encoded = base64.b64encode(se).decode()

    def handler(request):
        payload = _payload(request.content, request.headers["content-type"])
        _schema("RicezioneTypes_v1.0.xsd").assertValid(payload)
        return _answer(f"<Esito>ES00</Esito><ScartoEsito><NomeFile>IT01234567897_00001_SE_001.xml</NomeFile>"
                       f"<File>{encoded}</File></ScartoEsito>", NS_RICEZIONE, "rispostaSdINotificaEsito")

    answer = asyncio.run(_transport(handler).send_customer_outcome(SDI_ID, "IT01234567897_00001_EC_001.xml",
                                                                   b"<EsitoCommittente/>"))

    assert answer["esito"] == "ES00" and answer["meaning"] == "notifica non accettata"
    assert answer["scarto"] is not None


def test_a_soap_fault_from_sdi_is_raised_with_its_text():
    fault = sdicoop_fault("utente non abilitato")[2]

    with pytest.raises(ProviderError, match="utente non abilitato"):
        asyncio.run(_transport(lambda r: httpx.Response(500, content=fault,
                                                        headers={"content-type": "text/xml"}))
                    .transmit(_rendered(), _NoInvoice()))


def test_wsdl_addresses_are_reference_not_defaults():
    from einvoice.transport.sdicoop import WSDL_ADDRESSES

    wsdl = (SCHEMAS / "SdIRiceviFile_v1.0.wsdl").read_text()
    assert re.search(r'location="([^"]+)"', wsdl).group(1) == WSDL_ADDRESSES["SdIRiceviFile"]


# ── the preset ─────────────────────────────────────────────────────────────


def test_the_preset_carries_the_certificate_in_extra_and_asks_for_the_endpoint():
    from einvoice.transport import transport_for_provider

    with pytest.raises(ProviderConfigError, match="base_url"):
        transport_for_provider("sdicoop", client_cert="c.pem", client_key="k.pem", environment="production")
    transport = transport_for_provider("sdicoop", client_cert="c.pem", client_key="k.pem",
                                       base_url="https://accordo.example/ricevi_file",
                                       environment="production")
    assert isinstance(transport, SdiCoopTransport)
    assert transport.config.extra["client_cert"] == "c.pem"


def test_the_guide_starts_from_the_accreditation_and_says_the_test_address_is_private():
    from einvoice.onboarding import setup_guide

    guide = setup_guide("sdicoop", "en")
    steps = [s["key"] for s in guide["steps"]]
    assert steps[0] == "step.sdicoop_accreditation"
    assert "step.sandbox_private" in steps
    assert guide["sandbox"]["access"] == "accreditation"
    assert [f["key"] for f in guide["credentials"]] == ["client_cert", "client_key", "base_url"]
    assert all(f["label"] != f["key"] for f in guide["credentials"])
