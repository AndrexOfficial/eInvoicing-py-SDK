"""Ciò che ogni adattatore dice quando qualcosa va storto: chi legge l'errore
deve sapere se un documento è partito, e un esito non deve cancellarne un altro."""
import asyncio
import sys
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from einvoice import DocumentType
from einvoice.errors import (
    CredentialsRejected,
    OutcomeUnknown,
    ProviderError,
    ProviderUnreachable,
    ValidationError,
)
from einvoice.formats.base import RenderedDocument
from einvoice.mock import MockClock
from einvoice.transport import TransportConfig, get_transport
from einvoice.transport._tokens import AccessToken, TokenShelf, forget_tokens
from einvoice.transport.presets.facts import (
    AccessCheck,
    DocumentLookup,
    IdempotencyKey,
    RateLimit,
    SandboxCredential,
    WebhookSignature,
)
from einvoice.transport.verifactu import CertificateRefused, VerifactuFault
from wire_tools import ScriptedWire, ok, sale

sys.path.insert(0, str(Path(__file__).parent / "simulator"))
from sim_tools import START, run, sale_for, send, simulated

READ = {"source": "https://docs.fornitore.example/api", "verified_on": "2026-12-26"}


# ── il file su disco ───────────────────────────────────────────────────────


def _export(folder, document, **extra):
    transport = get_transport("file", TransportConfig(
        name="file", environment="production", extra={"output_dir": str(folder), **extra}))
    return asyncio.run(transport.transmit(*document))


def test_an_invoice_never_replaces_another_with_the_same_file_name(tmp_path):
    first, second = sale("2026/1"), sale("2026/2")
    assert first[0].filename == second[0].filename, "il progressivo predefinito è lo stesso"
    _export(tmp_path, first)
    with pytest.raises(ValidationError, match="progressivo_invio"):
        _export(tmp_path, second)
    written, = tmp_path.iterdir()
    assert written.read_bytes() == first[0].content


def test_exporting_the_same_invoice_again_is_not_a_mistake(tmp_path):
    document = sale()
    assert [_export(tmp_path, document).status for _ in range(2)] == ["exported", "exported"]
    assert len(list(tmp_path.iterdir())) == 1


def test_who_rebuilds_the_folder_says_so_by_name(tmp_path):
    first, second = sale("2026/1"), sale("2026/2")
    _export(tmp_path, first)
    with pytest.raises(ValidationError):
        _export(tmp_path, second, overwrite="yes")
    _export(tmp_path, second, overwrite=True)
    assert next(tmp_path.iterdir()).read_bytes() == second[0].content


def test_a_file_written_halfway_does_not_keep_the_name(tmp_path):
    """Un testo al posto dei byte: la scrittura si ferma dopo l'apertura."""
    document, invoice = sale()
    broken = RenderedDocument(standard="fatturapa", content="<testo/>", mime=document.mime,
                              filename=document.filename)
    with pytest.raises(TypeError):
        _export(tmp_path, (broken, invoice))
    assert list(tmp_path.iterdir()) == []
    assert _export(tmp_path, (document, invoice)).status == "exported"


# ── Peppol e Zucchetti ─────────────────────────────────────────────────────


def _peppol(wire, **extra):
    return get_transport("peppol", TransportConfig(
        name="peppol", api_key="chiave", base_url="https://ap.example", environment="production",
        wire=wire, extra=extra))


def _addressed(changes, **extra):
    document, invoice = sale(renderer="ubl")
    invoice.buyer = replace(invoice.buyer, **changes)
    wire = ScriptedWire(ok({"messageId": "M1"}))
    asyncio.run(_peppol(wire, **extra).transmit(document, invoice))
    return wire.body()["sender"], wire.body()["receiver"]


@pytest.mark.parametrize("buyer, extra, expected", [
    ({}, {}, ("0211:IT01234567897", "0211:IT09876543217")),
    ({"country_code": "DE", "vat_number": "DE136695976"}, {}, ("0211:IT01234567897", "9930:DE136695976")),
    ({"endpoint_id": "04011000-1234512345-06", "endpoint_scheme": "0204"}, {},
     ("0211:IT01234567897", "0204:04011000-1234512345-06")),
    ({"sdi_code": "ABCDEFG"}, {"receiver_scheme": "0205", "sender_id": "0088:123"}, ("0088:123", "0205:ABCDEFG")),
], ids=["italiano", "tedesco", "leitweg", "a-mano"])
def test_a_peppol_message_goes_to_the_participant_of_the_document(buyer, extra, expected):
    assert _addressed(buyer, **extra) == expected


@pytest.mark.parametrize("buyer", [
    {"vat_number": None}, {"endpoint_id": "123", "endpoint_scheme": None}, {"country_code": "US"}])
def test_a_customer_without_a_participant_stops_before_the_network(buyer):
    document, invoice = sale(renderer="ubl")
    invoice.buyer = replace(invoice.buyer, **{"tax_code": "RSSMRA80A01H501U", **buyer})
    wire = ScriptedWire()
    with pytest.raises(ValidationError, match="endpoint_id"):
        asyncio.run(_peppol(wire).transmit(document, invoice))
    assert wire.seen == []


@pytest.mark.parametrize("transport, word", [("peppol", "delivered"), ("zucchetti", "DELIVERED"), ("hub", "RC")])
def test_delivered_is_not_accepted(transport, word):
    """Una PA ha quindici giorni per rifiutare ciò che le è stato consegnato."""
    adapter = get_transport(transport, TransportConfig(
        name=transport, api_key="chiave", base_url="https://api.example", environment="production",
        wire=ScriptedWire(ok({"status": word}))))
    assert asyncio.run(adapter.fetch_status("D1")).status == "delivered"


# ── VERI*FACTU, SdICoop e KSeF ─────────────────────────────────────────────


@pytest.mark.parametrize("code, refused", [(4112, True), (4141, True), (4104, False)])
def test_a_certificate_the_aeat_refuses_is_a_refused_credential(code, refused):
    transport, _wire = simulated("verifactu", f"rejected:{code}")
    with pytest.raises(VerifactuFault) as caught:
        send(transport, "verifactu")
    assert isinstance(caught.value, CredentialsRejected) is refused
    assert isinstance(caught.value, CertificateRefused) is refused
    assert caught.value.code == code


def test_an_unreadable_answer_of_the_aeat_is_an_unknown_outcome():
    transport, wire = simulated("verifactu", "unreadable*1")
    with pytest.raises(OutcomeUnknown) as caught:
        send(transport, "verifactu")
    assert caught.value.raw["retryable"] is True and len(wire.documents) == 1
    assert run(transport.recover(*sale_for("verifactu"))).safe_to_resend
    assert send(transport, "verifactu").status == "accepted", "il doppione è quello di prima"


@pytest.mark.parametrize("scenario, reason, retryable", [
    ("rejected:EI01", "document_rejected", False), ("rejected:EI02", "unreachable", True),
    ("rejected:EI03", "credentials_rejected", False), ("rejected:EI04", "document_rejected", False)])
def test_a_refusal_of_sdicoop_says_which_kind_it_is(scenario, reason, retryable):
    transport, wire = simulated("sdicoop", scenario)
    with pytest.raises(ProviderError) as caught:
        send(transport, "sdicoop")
    error = caught.value
    assert (error.status, error.reason, error.retryable) == ("error", reason, retryable)
    assert error.code == scenario.partition(":")[2] and wire.documents == []


def test_after_the_service_comes_back_the_same_file_goes():
    transport, wire = simulated("sdicoop", ["rejected:EI02", "auto"])
    with pytest.raises(ProviderUnreachable):
        send(transport, "sdicoop")
    assert send(transport, "sdicoop").status == "submitted" and len(wire.documents) == 1


@pytest.mark.parametrize("key, scenario, code", [
    ("aruba", "rejected:0012", "0012"), ("sdi_pec", "bad_credentials", 535),
    ("verifactu", "rejected:4104", 4104), ("sdicoop", "forbidden", "EI03")])
def test_the_code_of_the_provider_is_an_attribute(key, scenario, code):
    transport, _wire = simulated(key, scenario)
    with pytest.raises(ProviderError) as caught:
        send(transport, key)
    assert caught.value.code == code


@pytest.mark.parametrize("scenario", ["timeout_after", "gateway_timeout", "gateway_timeout:500", "unreadable"])
def test_a_file_sdi_may_have_taken_is_an_unknown_outcome(scenario):
    transport, wire = simulated("sdicoop", scenario)
    with pytest.raises(OutcomeUnknown, match="STESSO nome file"):
        send(transport, "sdicoop")
    recovery = run(transport.recover(*sale_for("sdicoop")))
    assert len(wire.documents) == 1 and (recovery.state, recovery.safe_to_resend) == ("unknown", True)


@pytest.mark.parametrize("scenario", ["timeout_after@open", "timeout_after@redeem", "timeout_after@challenge"])
def test_a_session_that_does_not_open_sent_no_invoice(scenario):
    transport, wire = simulated("ksef", scenario)
    with pytest.raises(ProviderUnreachable):
        send(transport, "ksef")
    assert wire.documents == []


def test_a_revoked_renewal_signs_in_again():
    transport, wire = simulated("ksef", "bad_credentials@refresh", clock=MockClock(START.replace(year=2090)))
    result = send(transport, "ksef")
    wire.advance(minutes=16)
    assert run(transport.fetch_status(result.provider_id)).status in ("accepted", "pending")
    assert len(wire.log.of("redeem")) == 2


# ── i token condivisi ──────────────────────────────────────────────────────


def test_a_token_belongs_to_a_wire_and_to_a_credential():
    wire, other_wire = ScriptedWire(), ScriptedWire()
    TokenShelf(wire, "aruba", "utente", "password").token = AccessToken("t1", float("inf"))
    assert TokenShelf(wire, "aruba", "utente", "password").token.value == "t1", "un trasporto nuovo lo trova"
    for shelf in (TokenShelf(other_wire, "aruba", "utente", "password"),
                  TokenShelf(wire, "aruba", "utente", "cambiata"), TokenShelf(wire, "aruba", "utente", "", "password")):
        assert shelf.token is None
    forget_tokens()
    assert TokenShelf(wire, "aruba", "utente", "password").token is None


def test_two_sends_together_sign_in_once():
    signed_in = []

    async def token(shelf):
        async with shelf.lock():
            if shelf.token is None:
                signed_in.append(1)
                await asyncio.sleep(0)
                shelf.token = AccessToken("t", float("inf"))
            return shelf.token.value

    async def together():
        wire = ScriptedWire()
        return await asyncio.gather(*(token(TokenShelf(wire, "u", "p")) for _ in range(5)))

    assert asyncio.run(together()) == ["t"] * 5 and len(signed_in) == 1


# ── i fatti di un preset ───────────────────────────────────────────────────


@pytest.mark.parametrize("fact, fields", [
    (AccessCheck, {"path": "/me", "source": ""}), (AccessCheck, {"path": "/me", "source": "http://docs.example"}),
    (AccessCheck, {"path": "/me", "verified_on": "ieri"}), (AccessCheck, {"path": "me"}),
    (RateLimit, {"requests": 0, "per": "minute"}), (RateLimit, {"requests": 1, "per": "fortnight"}),
    (IdempotencyKey, {}), (IdempotencyKey, {"header": "K", "body_field": "k"}),
    (SandboxCredential, {}), (SandboxCredential, {"prefix": "test_", "parameter": "mode", "value": "test"}),
    (SandboxCredential, {"parameter": "mode"}), (SandboxCredential, {"parameter": "m", "value": "t", "place": "cookie"}),
    (SandboxCredential, {"parameter": "m", "value": True}), (SandboxCredential, {"prefix": "test_", "confirm": True}),
    (SandboxCredential, {"prefix": "test_", "request": "/send"}),
    (SandboxCredential, {"parameter": "m", "value": "t", "request": "send"}),
    (DocumentLookup, {"path": "/d", "match": "n", "by": "importo"}), (DocumentLookup, {"path": "d", "match": "n"}),
    (WebhookSignature, {"header": "S", "algorithm": "md5"}),
    (WebhookSignature, {"header": "S", "algorithm": "hmac-sha256", "encoding": "utf-8"}),
    (WebhookSignature, {"header": "S", "algorithm": "hmac-sha256", "signed_content": "{timestamp}"}),
    (WebhookSignature, {"header": "S", "algorithm": "hmac-sha256", "signed_content": "{timestamp}.{body}"}),
    (WebhookSignature, {"header": "S", "algorithm": "jwt-es256"}),
])
def test_a_fact_without_its_page_or_that_means_nothing_is_not_written(fact, fields):
    with pytest.raises(ValueError):
        fact(**{**READ, **fields})


def test_a_credit_note_keeps_its_own_document_type():
    document, invoice = sale(renderer="ubl", kind=DocumentType.CREDIT_NOTE)
    wire = ScriptedWire(httpx.Response(200, json={"messageId": "M1"}))
    asyncio.run(_peppol(wire).transmit(document, invoice))
    assert wire.body()["documentTypeId"].endswith("CreditNote-2::CreditNote")
