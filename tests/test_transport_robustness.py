"""The transports under the conditions that cost money: lost answers, expired
tokens, secrets in error bodies, statuses in the vendor's own words.

Every HTTP exchange goes through ``httpx.MockTransport``: the code under test
is the real request building and the real response reading, only the network
is replaced.
"""
import asyncio
import base64
import datetime as dt
import json
from urllib.parse import parse_qs

import httpx
import pytest

from einvoice.enums import NotificationType
from einvoice.errors import ProviderConfigError, ProviderError
from einvoice.formats.base import RenderedDocument
from einvoice.mock.model import Finding
from einvoice.mock.sdi import build_receipt
from einvoice.signer import extract_p7m, is_p7m, sign_cades, unwrap_signed_file
from einvoice.transport import TransportConfig, _http, get_transport
from einvoice.transport.aruba import ArubaTransport
from einvoice.transport.fattureincloud import FattureInCloudTransport

XML = b"<?xml version='1.0'?><p:FatturaElettronica xmlns:p='x'/>"
FILENAME = "IT01234567897_00001.xml"


class _NoInvoice:
    def validate(self):
        return None

    # FattureInCloudTransport maps the model: give it the little it reads.
    buyer = None


def _rendered(filename=FILENAME, content=XML):
    return RenderedDocument(standard="fatturapa", content=content, mime="application/xml", filename=filename)


@pytest.fixture
def wire(monkeypatch):
    seen: list[httpx.Request] = []
    routes: list = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        reply = routes.pop(0)
        return reply(request) if callable(reply) else reply

    class _Httpx:
        def __getattr__(self, name):
            return getattr(httpx, name)

        def AsyncClient(self, **kw):
            return httpx.AsyncClient(transport=httpx.MockTransport(handler), **kw)

    async def _no_pause(_):
        return None

    monkeypatch.setattr(_http, "_import_httpx", lambda: _Httpx())
    monkeypatch.setattr(_http, "_sleep", _no_pause)
    return seen, routes


def _raise(exc_type):
    def reply(request):
        raise exc_type("boom", request=request)
    return reply


# ── the HTTP rules ──────────────────────────────────────────────────────────


def test_a_read_is_retried_on_a_temporary_answer(wire):
    seen, routes = wire
    routes.extend([httpx.Response(503), _raise(httpx.ReadTimeout), httpx.Response(200, json={"ok": 1})])

    assert asyncio.run(_http.request_json("GET", "https://x/status")) == {"ok": 1}
    assert len(seen) == 3


def test_a_write_is_never_repeated(wire):
    """A POST whose answer is lost may have been taken: repeating it is how one
    invoice becomes two."""
    seen, routes = wire
    routes.extend([httpx.Response(503), httpx.Response(200, json={})])

    with pytest.raises(ProviderError):
        asyncio.run(_http.request_json("POST", "https://x/upload", json={"a": 1}))
    assert len(seen) == 1


def test_a_write_whose_answer_is_lost_has_an_unknown_outcome(wire):
    _, routes = wire
    routes.append(_raise(httpx.ReadTimeout))

    with pytest.raises(ProviderError) as caught:
        asyncio.run(_http.request_json("POST", "https://x/upload", json={}))
    assert caught.value.status == "unknown"


def test_a_write_that_never_connected_is_a_plain_failure(wire):
    _, routes = wire
    routes.append(_raise(httpx.ConnectError))

    with pytest.raises(ProviderError) as caught:
        asyncio.run(_http.request_json("POST", "https://x/upload", json={}))
    assert caught.value.status == "error"


def test_secrets_echoed_by_a_server_do_not_reach_the_error(wire):
    _, routes = wire
    routes.append(lambda r: httpx.Response(400, text=f"bad request for mario: {r.headers['Authorization']} "
                                                     f"password=hunter2-secret"))

    with pytest.raises(ProviderError) as caught:
        asyncio.run(_http.request_json("POST", "https://x/signin",
                                       headers={"Authorization": "Bearer tok-abcdef123"},
                                       data={"username": "mario", "password": "hunter2-secret"}))
    text = str(caught.value) + json.dumps(caught.value.raw)
    assert "tok-abcdef123" not in text and "hunter2-secret" not in text
    assert "mario" in text, "only secrets are masked"


def test_redirects_are_not_followed(wire):
    """A 302 to another host would carry the credentials there."""
    seen, routes = wire
    routes.append(httpx.Response(302, headers={"Location": "https://elsewhere.example/"}))

    asyncio.run(_http.request_json("POST", "https://x/upload", json={}))
    assert len(seen) == 1


# ── Aruba, as its documentation describes it ────────────────────────────────


def _aruba(**extra):
    return ArubaTransport(TransportConfig(name="aruba", username="mario", password="pw-segreta",
                                          sandbox=True, extra=extra))


def _token(value="tok-1", **kw):
    return httpx.Response(200, json={"access_token": value, "token_type": "bearer", "expires_in": 1800,
                                     "refresh_token": "ref-1", **kw})


def test_aruba_signs_in_with_a_form_and_uploads_only_documented_fields(wire):
    seen, routes = wire
    routes.extend([_token(), httpx.Response(200, json={
        "errorCode": "0000", "errorDescription": "Operazione effettuata", "uploadFileName": "IT01_abcde.xml.p7m"})])

    result = asyncio.run(_aruba().transmit(_rendered(), _NoInvoice()))

    signin, upload = seen
    assert str(signin.url) == "https://demoauth.fatturazioneelettronica.aruba.it/auth/signin"
    assert signin.headers["content-type"].startswith("application/x-www-form-urlencoded")
    assert parse_qs(signin.content.decode()) == {
        "grant_type": ["password"], "username": ["mario"], "password": ["pw-segreta"]}
    assert str(upload.url) == "https://demows.fatturazioneelettronica.aruba.it/services/invoice/upload"
    body = json.loads(upload.content)
    assert set(body) == {"dataFile"} and base64.b64decode(body["dataFile"]) == XML
    assert upload.headers["Authorization"] == "Bearer tok-1"
    assert result.provider_id == "IT01_abcde.xml.p7m", "Aruba names the file; that name is the id"


def test_aruba_sends_signed_files_to_upload_signed(wire):
    seen, routes = wire
    routes.extend([_token(), httpx.Response(200, json={"errorCode": "", "uploadFileName": "IT01_x.xml.p7m"})])

    asyncio.run(_aruba().transmit(_rendered(filename="IT01234567897_00001.xml.p7m", content=b"\x30\x80"),
                                  _NoInvoice()))

    assert str(seen[1].url).endswith("/services/invoice/uploadSigned")


def test_aruba_refusal_in_the_body_is_an_error(wire):
    _, routes = wire
    routes.extend([_token(), httpx.Response(200, json={"errorCode": "0094", "errorDescription": "File non valido"})])

    with pytest.raises(ProviderError, match="0094"):
        asyncio.run(_aruba().transmit(_rendered(), _NoInvoice()))


@pytest.mark.parametrize(("word", "status"), [
    ("Presa in carico", "pending"), ("Errore elaborazione", "error"), ("Inviata", "pending"),
    ("Scartata", "rejected"), ("Non consegnata", "not_delivered"), ("Recapito impossibile", "not_delivered"),
    ("Consegnata", "delivered"), ("Accettata", "accepted"), ("Rifiutata", "rejected"),
    ("Decorrenza termini", "accepted"),
])
def test_aruba_statuses_are_read_in_the_words_aruba_uses(wire, word, status):
    seen, routes = wire
    routes.extend([_token(), httpx.Response(200, json={
        "idSdi": "111", "invoices": [{"status": word, "statusDescription": ""}]})])

    result = asyncio.run(_aruba().fetch_status("IT01_abcde.xml.p7m"))

    assert result.status == status
    assert result.sdi_id == "111"
    url = seen[1].url
    assert url.path == "/services/invoice/out/getByFilename"
    assert url.params["filename"] == "IT01_abcde.xml.p7m"


def test_aruba_reuses_the_token_and_renews_it_once_on_401(wire):
    seen, routes = wire
    ok = httpx.Response(200, json={"invoices": [{"status": "Inviata"}]})
    routes.extend([_token("tok-1"), ok, httpx.Response(401, json={"error": "expired"}), _token("tok-2"), ok])
    transport = _aruba()

    asyncio.run(transport.fetch_status("a"))
    asyncio.run(transport.fetch_status("a"))

    paths = [r.url.path for r in seen]
    assert paths == ["/auth/signin", "/services/invoice/out/getByFilename",
                     "/services/invoice/out/getByFilename", "/auth/signin",
                     "/services/invoice/out/getByFilename"]
    assert seen[-1].headers["Authorization"] == "Bearer tok-2"
    assert parse_qs(seen[3].content.decode())["grant_type"] == ["refresh_token"]


def test_aruba_renews_an_expired_token_before_calling(wire, monkeypatch):
    seen, routes = wire
    ok = httpx.Response(200, json={"invoices": [{"status": "Inviata"}]})
    routes.extend([_token("tok-1", expires_in=1800), ok, _token("tok-2"), ok])
    transport = _aruba()
    asyncio.run(transport.fetch_status("a"))
    transport._expires_at = 0          # thirty minutes later

    asyncio.run(transport.fetch_status("a"))

    assert seen[2].url.path == "/auth/signin"
    assert seen[3].headers["Authorization"] == "Bearer tok-2"


def test_aruba_callback_with_the_notification_file_keeps_the_error_codes():
    ns = build_receipt("NS", flow="b2b", sdi_id="123456789", invoice_filename=FILENAME, content=XML,
                       received_at=dt.datetime(2026, 12, 1, tzinfo=dt.UTC),
                       findings=[Finding(code="00404", message="Fattura duplicata")])
    payload = {"username": "mario", "inOut": "OUT", "notifyType": "NS", "sdiIdentification": "123456789",
               "notifyFileName": ns.name, "notifyXmlBase64": base64.b64encode(ns.content).decode()}

    notification = _aruba().parse_notification(payload)

    assert notification.type == NotificationType.REJECTED
    assert notification.message.startswith("[00404]")
    assert "notifyXmlBase64" not in notification.raw["aruba"]


@pytest.mark.parametrize(("payload", "ntype", "positive"), [
    ({"notifyType": "NE_EC02", "sdiIdentification": "1"}, NotificationType.OUTCOME, False),
    ({"notifyType": "AT", "sdiIdentification": "1"}, NotificationType.NOT_DELIVERED, True),
    ({"notifyType": "DT", "sdiIdentification": "1"}, NotificationType.DEADLINE_PASSED, True),
    # The four-letter form read before: RIFI used to be dropped (None).
    ({"tipoNotifica": "RIFI", "identificativoSdi": "1"}, NotificationType.OUTCOME, False),
    ({"invoiceFileName": "x", "status": "Errore Elaborazione", "errorDescription": "FATRSM01"},
     NotificationType.REJECTED, False),
])
def test_aruba_callbacks_are_all_read(payload, ntype, positive):
    notification = _aruba().parse_notification(payload)
    assert notification is not None
    assert (notification.type, notification.positive) == (ntype, positive)


def test_aruba_simulator_only_exists_in_demo(wire):
    seen, routes = wire
    routes.extend([_token(), httpx.Response(201, json={"notificationType": "RC"})])

    asyncio.run(_aruba().simulate_sdi_notification("IT01_x.xml", "rc"))
    assert seen[1].url.path == "/services/sdisimulator/notificationOut"
    assert json.loads(seen[1].content) == {"invoiceFileName": "IT01_x.xml", "notificationType": "RC"}

    live = ArubaTransport(TransportConfig(name="aruba", username="u", password="p", sandbox=False))
    with pytest.raises(ProviderConfigError):
        asyncio.run(live.simulate_sdi_notification("IT01_x.xml", "RC"))


# ── Fatture in Cloud: created is not sent ───────────────────────────────────


def test_fic_reports_a_failed_hand_off_to_sdi_instead_of_success(wire, monkeypatch):
    seen, routes = wire
    routes.extend([httpx.Response(200, json={"data": {"id": 42}}), httpx.Response(500, text="errore SdI")])
    transport = FattureInCloudTransport(TransportConfig(name="fattureincloud", api_key="k", company_id="7"))
    monkeypatch.setattr(transport, "_payload", lambda invoice: {"data": {}})

    result = asyncio.run(transport.transmit(_rendered(), _NoInvoice()))

    assert result.status == "error"
    assert result.provider_id == "42", "the document exists: its id must not be lost"
    assert "send_existing" in result.message and "inviato a SdI" not in result.message
    assert seen[1].url.path == "/c/7/issued_documents/42/e_invoice/send"


# ── the configurable hub ────────────────────────────────────────────────────


def test_a_document_id_cannot_walk_the_status_path(wire):
    seen, routes = wire
    routes.append(httpx.Response(200, json={"status": "sent"}))
    hub = get_transport("hub", TransportConfig(name="hub", base_url="https://hub.example/api", api_key="k"))

    asyncio.run(hub.fetch_status("../admin"))

    assert seen[0].url.raw_path == b"/api/invoices/..%2Fadmin"


# ── .p7m received ───────────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def p12():
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.serialization import pkcs12
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Fornitore")])
    now = dt.datetime.now(dt.UTC)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(1).not_valid_before(now).not_valid_after(now + dt.timedelta(days=1))
            .sign(key, hashes.SHA256()))
    return pkcs12.serialize_key_and_certificates(b"f", key, cert, None, serialization.NoEncryption())


def test_the_xml_comes_out_of_der_base64_and_double_envelopes(p12):
    der = sign_cades(XML, p12)
    assert extract_p7m(der) == XML
    assert extract_p7m(base64.b64encode(der)) == XML
    assert extract_p7m(b"-----BEGIN PKCS7-----\n" + base64.encodebytes(der) + b"-----END PKCS7-----\n") == XML
    assert extract_p7m(sign_cades(der, p12)) == XML, "signed twice: both envelopes opened"
    assert unwrap_signed_file("IT01234567897_00001.xml.p7m", der) == ("IT01234567897_00001.xml", XML)
    assert unwrap_signed_file(FILENAME, XML) == (FILENAME, XML)


def _len(n: int) -> bytes:
    return bytes([n]) if n < 128 else bytes([0x81, n])


def test_ber_with_indefinite_lengths_and_split_content_is_read():
    """What several signing programs write: lengths left open, the content cut
    into pieces. DER-only reading would refuse real invoices."""
    oid_signed = bytes.fromhex("06092a864886f70d010702")
    oid_data = bytes.fromhex("06092a864886f70d010701")
    pieces = b"".join(b"\x04" + _len(len(c)) + c for c in (XML[:20], XML[20:]))
    content = b"\xa0\x80" + b"\x24\x80" + pieces + b"\x00\x00" + b"\x00\x00"
    encap = b"\x30\x80" + oid_data + content + b"\x00\x00"
    signed = b"\x30\x80" + b"\x02\x01\x01" + b"\x31\x00" + encap + b"\x31\x00" + b"\x00\x00"
    envelope = b"\x30\x80" + oid_signed + b"\xa0\x80" + signed + b"\x00\x00" + b"\x00\x00"

    assert extract_p7m(envelope) == XML


@pytest.mark.parametrize("data", [
    b"", b"\x30", b"\x30\x84\xff\xff\xff\xff", b"\x30\x80" * 5000, XML,
    bytes.fromhex("3011") + bytes.fromhex("06092a864886f70d010702") + bytes.fromhex("a0043002020101"),
])
def test_anything_that_is_not_an_envelope_raises_value_error(data):
    with pytest.raises(ValueError):
        extract_p7m(data)
    assert not is_p7m(data)


@pytest.mark.parametrize(("reported", "ntype", "positive", "status"), [
    ("DT", NotificationType.DEADLINE_PASSED, True, "accepted"),
    ("decorrenza termini", NotificationType.DEADLINE_PASSED, True, "accepted"),
    ("EC02", NotificationType.OUTCOME, False, "rejected"),
    ("rifiutata", NotificationType.OUTCOME, False, "rejected"),
    ("NE", NotificationType.OUTCOME, True, "accepted"),
    ("AT", NotificationType.NOT_DELIVERED, True, "not_delivered"),
])
def test_hub_reads_the_outcomes_of_the_pa_flow(reported, ntype, positive, status):
    """A refusal or a deadline read as «unknown» is an invoice nobody follows up."""
    from einvoice.enums import InvoiceState
    from einvoice.lifecycle import Lifecycle

    hub = get_transport("hub", TransportConfig(name="hub", base_url="https://hub.example", api_key="k"))
    notification = hub.parse_notification({"esito": reported, "identificativoSdi": "9"})

    assert (notification.type, notification.positive) == (ntype, positive)
    assert hub._normalize(reported) == status
    lifecycle = Lifecycle(InvoiceState.DELIVERED if ntype != NotificationType.NOT_DELIVERED
                          else InvoiceState.SENT)
    lifecycle.apply(notification)
    assert lifecycle.state == {"accepted": InvoiceState.ACCEPTED, "rejected": InvoiceState.REJECTED,
                               "not_delivered": InvoiceState.NOT_DELIVERED}[status]
