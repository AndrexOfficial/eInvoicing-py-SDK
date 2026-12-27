"""Il trasporto KSeF 2.0 contro un KSeF finto che fa i conti veri.

Nessuna rete: ``httpx.MockTransport`` risponde come l'API del Ministero
(OpenAPI 2.10.1), con un certificato di prova di cui il test tiene la chiave
privata. Così il server finto **decifra** ciò che riceve: il token
``token|timestampMs`` (RSA-OAEP SHA-256), la chiave di sessione, e la fattura
(AES-256-CBC) — e controlla hash e dimensioni come fa quello vero. Una
cifratura sbagliata qui non passa: il file decifrato dev'essere la fattura.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from cryptography.x509.oid import NameOID
from lxml import etree

from einvoice import ksef_number_is_valid, ksef_verification_url, preset_for
from einvoice.errors import ProviderConfigError, ProviderError
from einvoice.formats.ksef import FA3_FORM_CODE, KsefDetails, KsefRenderer, ksef_invoice_hash
from einvoice.i18n import LOCALES
from einvoice.onboarding import setup_guide
from einvoice.transport import TransportConfig, get_transport, transport_for_provider
from einvoice.transport.ksef import (
    KSEF_API_URLS,
    KsefTransport,
    aes_decrypt,
    aes_encrypt,
    encrypt_ksef_token,
    ksef_certificate_verification_url,
    ksef_invoice_status,
    new_session_key,
)
from test_ksef_schema import CREATED, UPO, invoice

SAMPLES = Path(__file__).parent / "schemas" / "ksef" / "przyklady"
TOKEN = "20251201-EC-0123456789-ABCDEF0123-45|nip-5260001246|0123456789abcdef"
KSEF_NUMBER = "5265877635-20250826-0100001AF629-AF"


def _certificate(key: rsa.RSAPrivateKey) -> bytes:
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Ministerstwo Finansów (test)")])
    now = datetime.now(UTC)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=30))
            .sign(key, hashes.SHA256()))
    return cert.public_bytes(serialization.Encoding.DER)


def _oaep_decrypt(key: rsa.RSAPrivateKey, data: bytes) -> bytes:
    return key.decrypt(data, padding.OAEP(mgf=padding.MGF1(hashes.SHA256()),
                                          algorithm=hashes.SHA256(), label=None))


class FakeKsef:
    """Abbastanza KSeF da far passare un invio, e da accorgersi se è sbagliato."""

    def __init__(self):
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.cert = _certificate(self.key)
        self.calls: list[tuple[str, str]] = []
        self.received: dict = {}
        self.auth_polls = 1          # quante volte rispondere «in corso» prima di 200
        self.auth_code = 200
        self.invoice_code = 200

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/v2")
        self.calls.append((request.method, path))
        bearer = request.headers.get("Authorization", "")
        body = json.loads(request.content) if request.content else None
        now = datetime.now(UTC)
        later = (now + timedelta(minutes=15)).isoformat()

        if path == "/auth/challenge":
            self.received["timestamp_ms"] = 1752236636015
            return httpx.Response(200, json={"challenge": "20250514-CR-226FB7B000-3ACF9BE4C0-10",
                                             "timestamp": "2025-07-11T12:23:56.0154302+00:00",
                                             "timestampMs": 1752236636015, "clientIp": "127.0.0.1"})
        if path == "/security/public-key-certificates":
            entry = {"certificate": base64.b64encode(self.cert).decode(),
                     "certificateId": "x", "publicKeyId": "k" * 44,
                     "validFrom": (now - timedelta(days=1)).isoformat(),
                     "validTo": (now + timedelta(days=30)).isoformat()}
            return httpx.Response(200, json=[{**entry, "usage": ["KsefTokenEncryption"]},
                                             {**entry, "usage": ["SymmetricKeyEncryption"]}])
        if path == "/auth/ksef-token":
            plain = _oaep_decrypt(self.key, base64.b64decode(body["encryptedToken"])).decode()
            self.received["token_plain"] = plain
            self.received["context"] = body["contextIdentifier"]
            return httpx.Response(202, json={"referenceNumber": "20250514-AU-2DFC46C000-3AC6D5877F-D4",
                                             "authenticationToken": {"token": "op-token",
                                                                     "validUntil": later}})
        if path.startswith("/auth/rev2/"):
            assert bearer == "Bearer op-token"
            if self.auth_polls:
                self.auth_polls -= 1
                return httpx.Response(200, json={"status": {"code": 100, "description": "Uwierzytelnianie w toku"}})
            return httpx.Response(200, json={"status": {"code": self.auth_code,
                                                        "description": "Uwierzytelnianie",
                                                        "details": ["Nieprawidłowy token"]}})
        if path == "/auth/token/redeem":
            assert bearer == "Bearer op-token"
            return httpx.Response(200, json={"accessToken": {"token": "access", "validUntil": later},
                                             "refreshToken": {"token": "refresh", "validUntil": later}})
        assert bearer == "Bearer access", (path, bearer)
        if path == "/sessions/online":
            self.received["form_code"] = body["formCode"]
            self.received["aes_key"] = _oaep_decrypt(
                self.key, base64.b64decode(body["encryption"]["encryptedSymmetricKey"]))
            self.received["iv"] = base64.b64decode(body["encryption"]["initializationVector"])
            return httpx.Response(201, json={"referenceNumber": "20250625-SO-2C3E6C8000-B675CF5D68-07",
                                             "validUntil": later})
        if path.endswith("/invoices") and path.startswith("/sessions/online/"):
            encrypted = base64.b64decode(body["encryptedInvoiceContent"])
            plain = aes_decrypt(encrypted, self.received["aes_key"], self.received["iv"])
            sha = lambda b: base64.b64encode(hashlib.sha256(b).digest()).decode()
            if (sha(plain), len(plain)) != (body["invoiceHash"], body["invoiceSize"]) or \
                    (sha(encrypted), len(encrypted)) != (body["encryptedInvoiceHash"],
                                                         body["encryptedInvoiceSize"]):
                return httpx.Response(400, json={"exception": {"exceptionDetailList": [
                    {"exceptionCode": 21403, "exceptionDescription": "Nieprawidłowy skrót pliku."}]}})
            self.received["invoice"] = plain
            self.received["offline"] = body["offlineMode"]
            return httpx.Response(202, json={"referenceNumber": "20250625-EE-319D7EE000-B67F415CDC-2C"})
        if path.endswith("/close"):
            return httpx.Response(204)
        if path.endswith("/upo"):
            return httpx.Response(200, content=(SAMPLES / "upo-faktura-kontekst-id-nip.xml").read_bytes(),
                                  headers={"Content-Type": "application/xml"})
        if path.startswith("/sessions/"):
            status = {200: {"code": 200, "description": "Sukces"},
                      440: {"code": 440, "description": "Duplikat faktury",
                            "details": ["Duplikat faktury."]},
                      150: {"code": 150, "description": "Trwa przetwarzanie"}}[self.invoice_code]
            return httpx.Response(200, json={"ordinalNumber": 1, "referenceNumber": "x" * 36,
                                             "invoiceHash": "h" * 44, "invoicingDate": now.isoformat(),
                                             "status": status,
                                             **({"ksefNumber": KSEF_NUMBER}
                                                if self.invoice_code == 200 else {})})
        return httpx.Response(404, json={"detail": f"unexpected {path}"})


def _transport(server: FakeKsef, **extra) -> KsefTransport:
    return get_transport("ksef", TransportConfig(
        name="ksef", api_key=TOKEN, company_id="526-000-12-46",
        extra={"http_transport": httpx.MockTransport(server), "poll_interval": 0, **extra}))


def _rendered():
    return KsefRenderer(details=KsefDetails(created_at=CREATED)).render(invoice())


def test_the_whole_flow_sends_what_was_rendered_and_reads_back_the_ksef_number():
    server = FakeKsef()
    transport = _transport(server)
    rendered = _rendered()

    result = asyncio.run(transport.transmit(rendered, invoice()))

    # Il server ha decifrato token, chiave e fattura: è la fattura renderizzata.
    assert server.received["token_plain"] == f"{TOKEN}|1752236636015"
    assert server.received["context"] == {"type": "Nip", "value": "5260001246"}
    assert server.received["form_code"] == FA3_FORM_CODE == {
        "systemCode": "FA (3)", "schemaVersion": "1-0E", "value": "FA"}
    assert server.received["invoice"] == rendered.content
    assert server.received["offline"] is False
    assert len(server.received["aes_key"]) == 32 and len(server.received["iv"]) == 16
    assert result.status == "submitted"
    assert result.provider_id == ("20250625-SO-2C3E6C8000-B675CF5D68-07/"
                                  "20250625-EE-319D7EE000-B67F415CDC-2C")
    assert [c for c in server.calls if c[1].startswith("/auth")] == [
        ("POST", "/auth/challenge"), ("POST", "/auth/ksef-token"),
        ("GET", "/auth/rev2/20250514-AU-2DFC46C000-3AC6D5877F-D4"),
        ("GET", "/auth/rev2/20250514-AU-2DFC46C000-3AC6D5877F-D4"),
        ("POST", "/auth/token/redeem")]
    assert ("POST", "/sessions/online/20250625-SO-2C3E6C8000-B675CF5D68-07/close") in server.calls

    status = asyncio.run(transport.fetch_status(result.provider_id))
    assert (status.status, status.sdi_id, status.sdi_status) == ("accepted", KSEF_NUMBER, "200")
    # Il token d'accesso si riusa: una sola autenticazione per il trasporto.
    assert sum(1 for c in server.calls if c[1] == "/auth/challenge") == 1

    upo = asyncio.run(transport.fetch_upo(result.provider_id))
    assert upo == (SAMPLES / "upo-faktura-kontekst-id-nip.xml").read_bytes()


def test_the_upo_example_of_the_test_environment_breaks_its_own_schema():
    """Fatto da sapere prima di validare un UPO: quello dell'ambiente TE dice
    «Ministerstwo Finansów - środowisko testowe (TE)» dove lo schema v4-3 fissa
    «Ministerstwo Finansów». Chi valida gli UPO in prova con lo schema li
    rifiuta tutti; per questo il pacchetto restituisce i byte e non li giudica."""
    upo = etree.fromstring((SAMPLES / "upo-faktura-kontekst-id-nip.xml").read_bytes())
    assert not UPO.validate(upo)
    assert "NazwaPodmiotuPrzyjmujacego" in str(UPO.error_log)
    fixed = upo.find("{http://upo.schematy.mf.gov.pl/KSeF/v4-3}NazwaPodmiotuPrzyjmujacego")
    fixed.text = "Ministerstwo Finansów"
    assert UPO.validate(upo), UPO.error_log


def test_a_duplicate_is_a_rejection_with_the_reason_and_processing_is_pending():
    server = FakeKsef()
    transport = _transport(server)
    server.invoice_code = 440
    status = asyncio.run(transport.fetch_status("s" * 36 + "/" + "i" * 36))
    assert status.status == "rejected" and status.sdi_id is None
    assert "Duplikat" in status.message
    server.invoice_code = 150
    assert asyncio.run(transport.fetch_status("s/i")).status == "pending"


def test_a_refused_authentication_stops_with_the_ministrys_words():
    server = FakeKsef()
    server.auth_code = 450
    with pytest.raises(ProviderError) as exc:
        asyncio.run(_transport(server).transmit(_rendered(), invoice()))
    assert "Nieprawidłowy token" in str(exc.value)
    assert not any(c[1].startswith("/sessions") for c in server.calls)


def test_an_api_error_carries_the_exception_code():
    server = FakeKsef()
    original = server.__call__

    def broken(request):
        if request.url.path.endswith("/invoices"):
            return httpx.Response(400, json={"exception": {"exceptionDetailList": [
                {"exceptionCode": 21155, "exceptionDescription": "Przekroczono dozwoloną liczbę faktur w sesji.",
                 "details": ["limit 10000"]}]}})
        return original(request)

    transport = get_transport("ksef", TransportConfig(
        name="ksef", api_key=TOKEN, company_id="5260001246",
        extra={"http_transport": httpx.MockTransport(broken), "poll_interval": 0}))
    with pytest.raises(ProviderError) as exc:
        asyncio.run(transport.transmit(_rendered(), invoice()))
    assert "21155" in str(exc.value) and "limit 10000" in str(exc.value)


def test_offline_mode_is_declared_when_asked():
    server = FakeKsef()
    asyncio.run(_transport(server, offline_mode=True).transmit(_rendered(), invoice()))
    assert server.received["offline"] is True


def test_only_fa3_goes_to_ksef():
    from einvoice import get_renderer

    with pytest.raises(ProviderConfigError):
        asyncio.run(_transport(FakeKsef()).transmit(get_renderer("ubl").render(invoice()), invoice()))


def test_environments_and_credentials():
    def base(**kw):
        config = {"name": "ksef", "api_key": TOKEN, "company_id": "5260001246", **kw}
        return KsefTransport(TransportConfig(**config))

    assert KSEF_API_URLS == {"test": "https://api-test.ksef.mf.gov.pl/v2",
                             "demo": "https://api-demo.ksef.mf.gov.pl/v2",
                             "prod": "https://api.ksef.mf.gov.pl/v2"}
    assert base().base == KSEF_API_URLS["test"]                    # sandbox per difetto
    assert base(sandbox=False).base == KSEF_API_URLS["prod"]
    assert base(extra={"environment": "demo"}).base == KSEF_API_URLS["demo"]
    assert base(base_url=KSEF_API_URLS["test"], extra={"environment": "demo"}).base == \
        KSEF_API_URLS["demo"]
    assert base(base_url="https://proxy.example/v2", sandbox=False).base == "https://proxy.example/v2"
    with pytest.raises(ProviderConfigError):
        KsefTransport(TransportConfig(name="ksef", company_id="5260001246"))
    with pytest.raises(ProviderConfigError):
        KsefTransport(TransportConfig(name="ksef", api_key=TOKEN, company_id="123"))
    with pytest.raises(ProviderConfigError):
        base(extra={"environment": "staging"})


def test_the_preset_builds_the_real_transport():
    preset = preset_for("ksef")
    assert (preset.transport, preset.renderer, preset.endpoints_verified) == ("ksef", "ksef", True)
    assert preset.incompatible_national_format is None
    sandbox = transport_for_provider("ksef", api_key=TOKEN, company_id="5260001246")
    live = transport_for_provider("ksef", sandbox=False, api_key=TOKEN, company_id="5260001246")
    assert isinstance(sandbox, KsefTransport) and sandbox.base == KSEF_API_URLS["test"]
    assert live.base == KSEF_API_URLS["prod"]


@pytest.mark.parametrize("locale", LOCALES)
def test_the_setup_guide_explains_the_token_and_the_test_environment(locale):
    guide = setup_guide("ksef", locale)
    keys = [s["key"] for s in guide["steps"]]
    assert keys[:3] == ["step.ksef_token", "step.copy_company_id", "step.ksef_test_environment"]
    assert "step.create_account" not in keys and "step.copy_api_key" not in keys
    assert any(s["key"] == "step.sandbox_url" and "api-test.ksef.mf.gov.pl" in s["text"]
               for s in guide["steps"])
    token = next(s["text"] for s in guide["steps"] if s["key"] == "step.ksef_token")
    assert "Tokeny / Generuj token" in token and "—" not in token
    assert guide["caveats"] == []


# ── la crittografia, da sola ──────────────────────────────────────────────


def test_aes_round_trip_and_padding():
    key, iv = new_session_key()
    for size in (0, 1, 15, 16, 17, 6480):
        data = bytes(range(256)) * (size // 256) + bytes(range(size % 256))
        encrypted = aes_encrypt(data, key, iv)
        assert len(encrypted) % 16 == 0 and len(encrypted) > len(data)
        assert aes_decrypt(encrypted, key, iv) == data


def test_the_token_is_encrypted_with_oaep_sha256():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    encrypted = encrypt_ksef_token("abc", 1752236636015, _certificate(key))
    assert _oaep_decrypt(key, base64.b64decode(encrypted)) == b"abc|1752236636015"


def test_status_codes_map_onto_the_package_vocabulary():
    assert [ksef_invoice_status(c) for c in (100, 150, 200, 440, 450, 550, 999)] == [
        "pending", "pending", "accepted", "rejected", "rejected", "error", "unknown"]


# ── numero KSeF e codici QR ───────────────────────────────────────────────


def test_ksef_number_checksum_is_crc8_as_the_ministry_documents():
    assert ksef_number_is_valid(KSEF_NUMBER)                       # l'esempio del Ministero
    assert ksef_number_is_valid("5265877635-20250626-010080DD2B5E-26")  # quello dell'OpenAPI
    assert not ksef_number_is_valid("5265877635-20250826-0100001AF629-AE")
    assert not ksef_number_is_valid("9999999999-20230908-8BEF280C8D35-4D")  # i file d'esempio
    assert not ksef_number_is_valid("5265877635-20250826-0100001AF629")
    assert not ksef_number_is_valid(None)


def test_kod_i_is_built_from_the_file_itself():
    xml = _rendered().content
    url = ksef_verification_url(xml, environment="test")
    digest = base64.urlsafe_b64encode(hashlib.sha256(xml).digest()).decode().rstrip("=")
    assert url == f"https://qr-test.ksef.mf.gov.pl/invoice/5260001246/08-12-2026/{digest}"
    assert len(ksef_invoice_hash(xml)) == 43
    assert ksef_verification_url(xml).startswith("https://qr.ksef.mf.gov.pl/invoice/")


def test_kod_ii_signs_the_documented_path_with_pss_or_p1363():
    xml = _rendered().content
    expected_path = (f"qr-test.ksef.mf.gov.pl/certificate/Nip/5260001246/5260001246/"
                     f"01F20A5D352AE590/{ksef_invoice_hash(xml)}")

    rsa_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    url = ksef_certificate_verification_url(
        xml, private_key=rsa_key, certificate_serial="01F20A5D352AE590",
        seller_nip="5260001246", context_value="5260001246", environment="test")
    path, _, signature = url.removeprefix("https://").rpartition("/")
    assert path == expected_path
    raw = base64.urlsafe_b64decode(signature + "=" * (-len(signature) % 4))
    assert len(signature) == 342                       # 256 byte, Base64URL senza riempimento
    rsa_key.public_key().verify(raw, path.encode(), padding.PSS(
        mgf=padding.MGF1(hashes.SHA256()), salt_length=32), hashes.SHA256())

    ec_key = ec.generate_private_key(ec.SECP256R1())
    url = ksef_certificate_verification_url(
        xml, private_key=ec_key, certificate_serial="01F20A5D352AE590",
        seller_nip="5260001246", context_value="5260001246", environment="test")
    path, _, signature = url.removeprefix("https://").rpartition("/")
    raw = base64.urlsafe_b64decode(signature + "=" * (-len(signature) % 4))
    assert len(raw) == 64                              # IEEE P1363: r || s
    der = encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))
    ec_key.public_key().verify(der, path.encode(), ec.ECDSA(hashes.SHA256()))
