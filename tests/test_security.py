"""Audit di sicurezza dell'08/12/2026: ogni prova qui è un difetto trovato.

Ognuna è stata vista ROSSA reintroducendo il difetto in una copia del
repository, poi verde con la correzione. Il titolo dice cosa non deve più
succedere; il commento, come si sfruttava.
"""
from __future__ import annotations

import asyncio
import base64
import dataclasses
import email.policy
import ssl
import zipfile
from decimal import Decimal
from email.message import EmailMessage
from xml.etree import ElementTree as ET

import httpx
import pytest

from einvoice import build_fattura_xml, parse_invoice, parse_invoices
from einvoice.errors import ProviderConfigError, ProviderError, ValidationError
from einvoice.formats import get_renderer
from einvoice.formats.facturae_read import parse_facturae_xml
from einvoice.formats.ksef_read import parse_ksef_xml, read_ksef_details
from einvoice.mock.rules import read_en16931
from einvoice.mock.sdi import check_sdi_file
from einvoice.models import AllowanceCharge, LineItem
from einvoice.notifications import parse_sdi_receipt
from einvoice.transport import TransportConfig, _http, get_transport
from einvoice.transport.base import FileArchive
from einvoice.transport.fattureincloud import FattureInCloudTransport
from einvoice.transport.file_export import FileExportTransport
from einvoice.transport.pec import PecMailboxRead, PecTransport
from einvoice.transport.sdicoop import SdiCoopFault, parse_sdicoop_request
from einvoice.verifactu.submission import parse_response
from test_fatturapa import _full

FPA = b'xmlns:p="http://ivaservizi.agenziaentrate.gov.it/docs/xsd/fatture/v1.2"'


def _with_entity(xml: bytes, root: bytes, field: bytes, *, size: int = 10) -> bytes:
    """``xml`` with an internal DTD whose entity replaces the text of ``field``."""
    head, _, body = xml.partition(b"?>")
    dtd = b'<!DOCTYPE ' + root + b' [<!ENTITY e "' + b"A" * size + b'">]>'
    start = body.index(b"<" + field + b">") + len(field) + 2
    end = body.index(b"</" + field + b">", start)
    return head + b"?>" + dtd + body[:start] + b"&e;" * 3 + body[end:]


# ── XML ricevuto: niente entità ─────────────────────────────────────────────

# Come si sfruttava: expat ferma il «billion laughs» ma lascia passare
# un'entità interna ripetuta entro il suo fattore 100. Un file di 3 MB con
# un'entità di 3 MB scritta cento volte diventava 330 MB di memoria prima che
# il lettore vedesse la radice: abbastanza per fermare il backend che legge le
# fatture passive, le ricevute di una casella PEC, le chiamate SdICoop.

ENTITY_INVOICE = _with_entity(build_fattura_xml(_full()), b"p:FatturaElettronica", b"Descrizione")


@pytest.mark.parametrize("read", [
    parse_invoice, parse_invoices, parse_sdi_receipt, parse_facturae_xml, parse_ksef_xml,
    read_ksef_details, parse_response,
], ids=lambda f: f.__name__)
def test_a_received_document_that_declares_entities_is_refused(read):
    with pytest.raises(ValidationError, match="entità"):
        read(ENTITY_INVOICE)


def test_the_entity_is_not_expanded_into_the_invoice():
    """Prima la descrizione della riga usciva «AAAAAAAAAA…» dall'entità."""
    with pytest.raises(ValidationError):
        parse_invoice(ENTITY_INVOICE)


def test_the_sdi_simulator_and_the_en16931_reader_refuse_it_too():
    result = check_sdi_file(ENTITY_INVOICE, filename="IT01234567897_00001.xml")
    assert [f.code for f in result.findings] == ["00200"]
    ubl = get_renderer("ubl").render(_full()).content
    assert read_en16931(ubl) is not None
    assert read_en16931(_with_entity(ubl, b"Invoice", b"cbc:Note")) is None


def test_an_external_dtd_is_refused():
    xml = build_fattura_xml(_full()).replace(
        b"?>", b'?><!DOCTYPE p:FatturaElettronica SYSTEM "http://127.0.0.1:9/x.dtd">', 1)
    with pytest.raises(ValidationError, match="DTD esterna"):
        parse_invoice(xml)


def test_a_bare_doctype_is_still_read():
    """Nessun formato lo usa, ma da solo non fa danni: non si rifiuta."""
    xml = build_fattura_xml(_full()).replace(b"?>", b"?><!DOCTYPE p:FatturaElettronica>", 1)
    assert parse_invoice(xml).number == "2026/0042"


def test_sdicoop_refuses_entities_also_when_the_bytes_hide_the_doctype():
    """Il controllo di SdICoop cercava ``<!DOCTYPE`` nei byte: in UTF-16 non
    c'è, e il parser leggeva la DTD lo stesso."""
    envelope = ('<?xml version="1.0" encoding="UTF-16"?><!DOCTYPE s [<!ENTITY e "x">]>'
                '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
                "<s:Body><x>&e;</x></s:Body></s:Envelope>").encode("utf-16")
    with pytest.raises(SdiCoopFault, match="entità"):
        parse_sdicoop_request(envelope)


def test_a_malformed_fa3_is_a_validation_error_not_a_parse_error():
    with pytest.raises(ValidationError):
        parse_ksef_xml(b"<Faktura><rotto")


# ── XAdES: le entità cambiavano i byte firmati ──────────────────────────────


def test_xades_verification_refuses_a_document_with_entities():
    """La trasformazione enveloped rilegge il documento con un parser che
    espande le entità: i byte verificati non erano quelli letti."""
    pytest.importorskip("lxml")
    from einvoice.xades import verify_xades
    from test_xades import SIGNED

    head, _, body = SIGNED.partition(b"?>")
    tampered = head + b'?><!DOCTYPE x [<!ENTITY e "y">]>' + body
    result = verify_xades(tampered)
    assert not result.valid
    assert any("entità" in p for p in result.problems)


# ── segreti ─────────────────────────────────────────────────────────────────


def test_the_repr_of_a_transport_config_carries_no_secret():
    """Il ``repr`` generato dal dataclass stampava API key, password della
    casella PEC e i byte del PKCS#12 in ogni log, eccezione o debugger."""
    config = TransportConfig(
        name="pec", api_key="SEGRETO-API-1234", username="fatture@pec.example",
        password="password-della-pec",
        extra={"p12": b"\x30\x82\x05", "client_key_password": "chiave-privata",
               "sign_credential": "otp-firma", "smtp_host": "smtps.pec.example",
               "p12_path": "/secrets/firma.p12"})
    for shown in (repr(config), str(config), f"{config!r}"):
        for secret in ("SEGRETO-API-1234", "password-della-pec", "chiave-privata", "otp-firma",
                       "\\x30\\x82"):
            assert secret not in shown
        assert "smtps.pec.example" in shown and "/secrets/firma.p12" in shown
        assert "fatture@pec.example" in shown


def test_a_vendor_api_key_header_is_masked_in_errors():
    """Un hub che chiama la chiave ``Ocp-Apim-Subscription-Key`` (o altro nome
    suo) se la vedeva ripetere nel messaggio d'errore, che finisce nei log."""
    def echo(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text=f"chiave {request.headers['Ocp-Apim-Subscription-Key']} sconosciuta")

    async def call():
        async with httpx.AsyncClient(transport=httpx.MockTransport(echo)) as client:
            await _http.request_json("GET", "https://hub.example/x", client=client,
                                     headers={"Ocp-Apim-Subscription-Key": "k-segreta-123"})

    with pytest.raises(ProviderError) as caught:
        asyncio.run(call())
    assert "k-segreta-123" not in str(caught.value)
    assert "k-segreta-123" not in str(caught.value.raw)


def test_the_verifactu_private_key_never_touches_the_disk_in_clear(monkeypatch):
    """``load_cert_chain`` legge solo file: la chiave del certificato del
    contribuente finiva in un PEM in chiaro in /tmp, anche se per un istante."""
    pytest.importorskip("cryptography")
    from einvoice.transport.verifactu import client_ssl_context
    from test_verifactu_transport import _p12

    seen: dict = {}
    original = ssl.SSLContext.load_cert_chain

    def spy(self, certfile, keyfile=None, password=None):
        with open(keyfile, "rb") as fh:
            seen["key"] = fh.read()
        seen["password"] = password
        return original(self, certfile, keyfile, password)

    monkeypatch.setattr(ssl.SSLContext, "load_cert_chain", spy)
    client_ssl_context(p12=_p12(), passphrase="pw")
    assert b"BEGIN ENCRYPTED PRIVATE KEY" in seen["key"]
    assert b"BEGIN PRIVATE KEY" not in seen["key"]
    assert seen["password"] and len(seen["password"]) >= 32


# ── rete ────────────────────────────────────────────────────────────────────


def test_credentials_never_travel_over_plain_http():
    """Un ``base_url`` scritto ``http://`` mandava API key e password in chiaro."""
    hub = get_transport("hub", TransportConfig(name="hub", base_url="http://hub.example/api",
                                               api_key="chiave-api"))
    with pytest.raises(ProviderConfigError, match="https"):
        asyncio.run(hub.fetch_status("1"))
    with pytest.raises(ProviderConfigError):
        asyncio.run(_http.request_json("POST", "http://hub.example/x", data={"password": "pw-segreta"}))


def test_loopback_http_is_allowed_for_local_bridges():
    def ok(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True})

    async def call():
        async with httpx.AsyncClient(transport=httpx.MockTransport(ok)) as client:
            return await _http.request_json("GET", "http://127.0.0.1:8080/x", client=client,
                                            headers={"Authorization": "Bearer abcd"})

    assert asyncio.run(call()) == {"ok": True}


def test_sdicoop_outcome_needs_https_too(tmp_path):
    cert = tmp_path / "c.pem"
    cert.write_text("x")
    transport = get_transport("sdicoop", TransportConfig(
        name="sdicoop", base_url="https://sdi.example/ricevi",
        extra={"client_cert": str(cert), "client_key": str(cert),
               "notifica_url": "http://sdi.example/notifica"}))
    with pytest.raises(ProviderConfigError, match="https"):
        asyncio.run(transport.send_customer_outcome("123", "IT01234567897_00001_EC_001.xml", b"<x/>"))


def test_a_ksef_upload_lost_after_sending_is_unknown_not_an_error():
    """KSeF: un timeout dopo l'invio della fattura diceva «error», cioè
    «ritenta», e un ritentativo è una seconda fattura nella sessione."""
    from test_ksef_schema import invoice
    from test_ksef_transport import FakeKsef, _rendered, _transport

    server = FakeKsef()

    def flaky(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/invoices"):
            raise httpx.ReadTimeout("nessuna risposta", request=request)
        return server(request)

    transport = _transport(server)
    transport.config.extra["http_transport"] = httpx.MockTransport(flaky)
    with pytest.raises(ProviderError) as caught:
        asyncio.run(transport.transmit(_rendered(), invoice()))
    assert caught.value.status == "unknown"
    assert "verificare" in str(caught.value)


# ── PEC: chi scrive nella casella ───────────────────────────────────────────


def _mail(sender: str, attachments: list[tuple[str, bytes]]) -> EmailMessage:
    message = EmailMessage(policy=email.policy.SMTP)
    message["From"] = sender
    message["To"] = "fatture@pec.example"
    message["Subject"] = "Notifica"
    message.set_content("ricevuta")
    for name, data in attachments:
        message.add_attachment(data, maintype="application", subtype="xml", filename=name)
    return message


def test_a_receipt_from_someone_who_is_not_sdi_is_ignored():
    """Chiunque può scrivere a una casella PEC: un allegato chiamato come una
    ricevuta «consegnata» chiudeva una fattura che SdI aveva scartato, una
    fattura finta entrava fra gli acquisti."""
    from test_sdi_pec import FILENAME, _receipt

    rc = _receipt("RC")
    forged = _mail("truffatore@example.com", [(rc.name, rc.content),
                                               ("IT09876543217_0000A.xml", b"<x/>")])
    out = PecMailboxRead()
    PecTransport._collect(forged, 7, out)
    assert out.receipts == [] and out.invoices == []
    assert len(out.problems) == 2 and all("SdI" in p for p in out.problems)
    assert out.receipts_for(FILENAME) == []

    genuine = _mail("sdi07@pec.fatturapa.it", [(rc.name, rc.content)])
    PecTransport._collect(genuine, 8, out)
    assert [r.receipt.kind for r in out.receipts] == ["RC"]


# ── testi che XML non sa portare ────────────────────────────────────────────

# Il «a capo» di Word è U+000B. Incollato in una descrizione, rendeva il file
# UBL o CII illeggibile da qualunque parser: un documento che nessuno riceve.

def _with_controls():
    invoice = _full()
    invoice.lines[0] = dataclasses.replace(invoice.lines[0], description="Onorario\x0bmaggio\x00")
    invoice.buyer = dataclasses.replace(invoice.buyer, name="ACME\x0cSrl")
    return invoice


@pytest.mark.parametrize("standard", ["ubl", "cii"])
def test_control_characters_never_make_a_document_unreadable(standard):
    xml = get_renderer(standard).render(_with_controls()).content
    ET.fromstring(xml)
    reread = parse_invoice(xml)
    assert reread.lines[0].description == "Onorario maggio"
    assert reread.buyer.name == "ACME Srl"


def test_control_characters_in_facturae_and_fa3_too():
    pytest.importorskip("lxml")
    from test_facturae import MATRIX, build_facturae_xml
    from test_ksef_schema import assert_valid, invoice, render

    spanish, details = MATRIX["face"]()
    spanish.lines[0] = dataclasses.replace(spanish.lines[0], description="Menú\x0bdel día\x01")
    ET.fromstring(build_facturae_xml(spanish, details))

    polish = invoice()
    polish.lines[0] = dataclasses.replace(polish.lines[0], description="Obiad\x0bfirmowy\x01")
    assert_valid(render(polish))


# ── scrittura su disco ──────────────────────────────────────────────────────


def test_a_conservation_package_never_contains_a_path(tmp_path):
    """Chi apre il pacchetto lo estrae: una voce «../../x.xml» finiva dove
    dice il suo nome (la «zip slip»), e una chiamata «manifest.json»
    duplicava l'indice."""
    from einvoice.conservation import build_conservation_package

    for name in ("../../evil.xml", "/etc/cron.d/x.xml", "cartella\\x.xml", "manifest.json", ".."):
        with pytest.raises(ValueError):
            build_conservation_package([{"filename": name, "content": b"<x/>"}], tmp_path)
    with pytest.raises(ValueError):
        build_conservation_package([{"filename": "IT01234567897_00001.xml", "content": b"<x/>"}],
                                   tmp_path, package_name="../fuori.zip")
    path = build_conservation_package(
        [{"filename": "IT01234567897_00001.xml", "content": b"<x/>", "invoice_number": "1\x00/2026"}],
        tmp_path)
    with zipfile.ZipFile(path) as zf:
        ET.fromstring(zf.read("pdd_index.xml"))
        assert sorted(zf.namelist()) == ["IT01234567897_00001.xml", "manifest.json", "pdd_index.xml"]


def test_file_transports_write_only_inside_their_folder(tmp_path):
    from einvoice.formats.base import RenderedDocument

    inside = tmp_path / "out"
    rendered = RenderedDocument("fatturapa", b"<x/>", "application/xml", "../fuori.xml")
    export = FileExportTransport(TransportConfig(name="file", extra={"output_dir": str(inside)}))
    with pytest.raises(ValidationError):
        asyncio.run(export.transmit(rendered, _full()))
    with pytest.raises(ValidationError):
        asyncio.run(FileArchive(str(inside)).store(rendered, _full()))
    assert not (tmp_path / "fuori.xml").exists()


# ── soldi verso Fatture in Cloud ────────────────────────────────────────────


def _fic_payload(invoice) -> bytes:
    sent: list[httpx.Request] = []

    def reply(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={"data": {"id": 1}})

    class _Httpx:
        def __getattr__(self, name):
            return getattr(httpx, name)

        def AsyncClient(self, **kw):
            return httpx.AsyncClient(transport=httpx.MockTransport(reply), **kw)

    transport = FattureInCloudTransport(TransportConfig(name="fattureincloud", api_key="k", company_id="7"))
    original = _http._import_httpx
    _http._import_httpx = lambda: _Httpx()
    try:
        asyncio.run(transport.transmit(get_renderer("fatturapa").render(invoice), invoice))
    finally:
        _http._import_httpx = original
    return sent[0].content


def _simple():
    invoice = _full()
    return dataclasses.replace(
        invoice, lines=[LineItem("Consulenza", Decimal("3"), Decimal("1234567890.12345678"), Decimal("22"))],
        allowances_charges=[], withholdings=[], funds=[], stamp_duty=None, rounding=None)


def test_fic_receives_amounts_as_exact_decimals_not_floats():
    """Il payload passava ``float``: 1234567890.12345678 partiva 1234567890.1234567."""
    body = _fic_payload(_simple())
    assert b'"net_price": 1234567890.12345678' in body
    assert b'"qty": 3' in body and b'"value": 22' in body


@pytest.mark.parametrize("change", [
    {"allowances_charges": [AllowanceCharge(Decimal("5"))]},
    {"stamp_duty": Decimal("2.00")},
    {"rounding": Decimal("0.01")},
], ids=["sconto", "bollo", "arrotondamento"])
def test_fic_refuses_what_its_structured_payload_would_drop(change):
    """Sconti, bollo, ritenuta, cassa, arrotondamento sparivano dal payload: FIC
    emetteva una fattura con un altro totale, senza un errore."""
    with pytest.raises(ValidationError, match="fattureincloud_xml"):
        _fic_payload(dataclasses.replace(_simple(), **change))


def test_json_bytes_writes_every_decimal_exactly():
    body = _http.json_bytes({"a": Decimal("0.10"), "b": [Decimal("-0.00"), Decimal("1E+2")], "c": "x"})
    assert body == b'{"a": 0.10, "b": [0.00, 100], "c": "x"}'
    with pytest.raises(ValueError):
        _http.json_bytes({"a": Decimal("NaN")})


def test_the_base64_of_a_received_p7m_never_hides_the_error_type():
    """Fuzzing leggero della busta: solo ValueError, mai IndexError & co."""
    from einvoice.signer import extract_p7m

    seeds = [b"", b"\x30", b"\x30\x80", b"\x30\x84\xff\xff\xff\xff", b"\x30\x03\x06\x01\x00",
             b"\x24\x80\x04\x01a\x00", base64.b64encode(b"\x30\x80\x00\x00"), b"-----BEGIN PKCS7-----\n!!"]
    for blob in seeds:
        with pytest.raises(ValueError):
            extract_p7m(blob)


def test_the_conservation_webhook_sends_its_key_only_over_tls(tmp_path):
    from einvoice.conservation import WebhookConservationProvider, build_conservation_package

    package = build_conservation_package([{"filename": "IT01234567897_00001.xml", "content": b"<x/>"}], tmp_path)
    plain = WebhookConservationProvider("http://archivio.example/upload", headers={"Authorization": "Bearer abcd"})
    with pytest.raises(ProviderConfigError):
        asyncio.run(plain.upload(package))
