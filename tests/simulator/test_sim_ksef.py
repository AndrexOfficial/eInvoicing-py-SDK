"""KSeF simulato: il Ministero decifra davvero, e applica le sue regole."""
from __future__ import annotations

import base64
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

pytest.importorskip("cryptography")

from sim_tools import START, adapter, run, sale_for, send, simulated

from einvoice import get_renderer
from einvoice.errors import CredentialsRejected, OutcomeUnknown, ProviderConfigError, ProviderError, RateLimited
from einvoice.formats.ksef import ksef_number_is_valid
from einvoice.mock import MockClock
from einvoice.simulator import is_simulated_id, simulated_wire
from einvoice.simulator.services.ksef_files import UPO_ISSUER
from einvoice.simulator.services.ksef_keys import ministry_keys
from einvoice.transport import ksef as adapter_module
from einvoice.transport._tokens import forget_tokens
from test_ksef_schema import UPO, assert_valid
from test_ksef_schema import invoice as polish_invoice

KSEF = "ksef"
NIP = "5260001246"
#: L'adattatore guarda la scadenza dei token con l'orologio vero: un orologio di
#: prova che va avanti da qui non gliene fa sembrare nessuno già scaduto.
LATER = datetime(2090, 1, 1, tzinfo=UTC)


def _calls(wire):
    return [e.operation for e in wire.log]


def _status(transport, result):
    return run(transport.fetch_status(result.provider_id))


def _send(transport, invoice, content=None):
    rendered = get_renderer("ksef").render(invoice)
    if content is not None:
        rendered = replace(rendered, content=content(rendered.content))
    return run(transport.transmit(rendered, invoice))


# ── la strada intera ───────────────────────────────────────────────────────


def test_the_invoice_travels_encrypted_and_is_opened_with_the_key_of_the_ministry():
    transport, wire = simulated(KSEF)
    result = send(transport, KSEF)
    rendered, _invoice = sale_for(KSEF)
    assert _calls(wire) == ["certificates", "challenge", "token", "auth", "redeem", "open", "send", "close"]
    assert wire.documents[0].content == rendered.content, "decifrata, byte per byte"
    sent = wire.log.of("send")[0]
    assert b"Faktura" not in sent.request_body
    assert b"<Faktura" not in base64.b64decode(sent.request_json()["encryptedInvoiceContent"])
    status = _status(transport, result)
    assert status.status == "accepted" and ksef_number_is_valid(status.sdi_id)
    assert is_simulated_id(status.sdi_id) and is_simulated_id(result.provider_id)


def test_the_receipt_follows_the_official_schema_and_says_it_is_not_one():
    transport, _wire = simulated(KSEF)
    result = send(transport, KSEF)
    upo = run(transport.fetch_upo(result.provider_id))
    assert UPO_ISSUER.encode() in upo and b"symulator" in upo
    # Lo schema fissa il nome del Ministero: è il solo punto che si scosta.
    assert_valid(upo.replace(UPO_ISSUER.encode(), "Ministerstwo Finansów".encode()), UPO)
    assert _status(transport, result).sdi_id.encode() in upo


def test_there_is_no_receipt_for_a_refused_invoice():
    transport, _wire = simulated(KSEF, "rejected:430")
    result = send(transport, KSEF)
    assert "430" in str(_status(transport, result).sdi_status)
    with pytest.raises(ProviderError, match="UPO nie jest dostępne"):
        run(transport.fetch_upo(result.provider_id))


def test_another_process_knows_the_status_and_not_the_file():
    transport, _wire = simulated(KSEF)
    result = send(transport, KSEF)
    elsewhere = adapter(KSEF, environment="simulator")
    assert _status(elsewhere, result).status == "accepted"
    with pytest.raises(ProviderError, match="UPO"):
        run(elsewhere.fetch_upo(result.provider_id))
    session, _, invoice = result.provider_id.partition("/")
    altered = invoice[:-2] + ("00" if invoice[-2:] != "00" else "01")
    with pytest.raises(ProviderError):
        run(elsewhere.fetch_status(f"{session}/{altered}"))


# ── le regole della verifica ───────────────────────────────────────────────


def test_the_same_number_twice_names_the_first():
    transport, wire = simulated(KSEF)
    first = send(transport, KSEF)
    again = _status(transport, send(transport, KSEF))
    assert again.status == "rejected" and "440" in str(again.sdi_status)
    assert _status(transport, first).sdi_id in again.message
    assert [document.rejected for document in wire.documents] == [False, True]


def test_the_seller_is_the_one_who_signed_in():
    transport, _wire = simulated(KSEF)
    other = adapter(KSEF, wire=simulated(KSEF)[1], company_id="1111111111", api_key="x")
    assert "410" in str(_status(other, send(other, KSEF)).sdi_status)
    own = adapter(KSEF, wire=_wire, company_id=NIP, api_key="x")
    assert _status(own, send(own, KSEF)).status == "accepted"
    assert _status(transport, send(transport, KSEF, number="108/A")).status == "accepted", "NIP mai dato"


@pytest.mark.parametrize(("change", "code"), [
    (lambda xml: b"\xef\xbb\xbf" + xml, 430), (lambda xml: xml[:-20], 430), (lambda xml: b"ciao", 430)])
def test_a_file_that_is_not_an_fa_is_refused_later(change, code):
    """KSeF risponde «presa in carico» e lo dice nello stato."""
    transport, _wire = simulated(KSEF)
    result = _send(transport, sale_for(KSEF)[1], change)
    assert result.status == "submitted" and str(code) in str(_status(transport, result).sdi_status)


def test_an_invoice_dated_tomorrow_is_refused():
    clock = MockClock(START)
    transport, _wire = simulated(KSEF, clock=clock)
    for days, status in ((0, "accepted"), (1, "rejected")):
        day = START.date() + timedelta(days=days)
        invoice = polish_invoice(number=f"{days}/A", date=day)
        assert _status(transport, _send(transport, invoice)).status == status


def test_the_day_is_the_one_in_poland():
    """Alle 23:30 UTC in Polonia è già domani."""
    transport, _wire = simulated(KSEF, clock=MockClock(START.replace(hour=23, minute=30)))
    for days, status in ((1, "accepted"), (2, "rejected")):
        invoice = polish_invoice(number=f"{days}/A", date=START.date() + timedelta(days=days))
        assert _status(transport, _send(transport, invoice)).status == status


@pytest.mark.parametrize("name", ["invoiceHash", "invoiceSize"])
def test_the_declared_hash_and_size_are_those_of_the_file(name):
    transport, wire = simulated(KSEF)
    handle = wire.provider.handle

    def altered(request):
        fields = request.json_object()
        if name in fields:
            wrong = {**fields, name: "A" * 43 + "=" if name == "invoiceHash" else 1}
            request = replace(request, body=json.dumps(wrong).encode())
        return handle(request)

    wire.provider.handle = altered
    assert "430" in str(_status(transport, send(transport, KSEF)).sdi_status)


def test_a_wrong_encryption_is_seen(monkeypatch):
    """L'adattatore cifra, il simulatore decifra con codice suo: un errore non si annulla."""
    transport, _wire = simulated(KSEF)
    monkeypatch.setattr(adapter_module, "encrypt_session_key", lambda key, certificate: "AAAA")
    assert "405" in str(_status(transport, send(transport, KSEF)).sdi_status), "chiave non decifrabile"
    monkeypatch.undo()
    monkeypatch.setattr(adapter_module, "aes_encrypt", lambda content, key, iv: content[:len(content) // 16 * 16 - 1])
    assert "435" in str(_status(transport, send(transport, KSEF)).sdi_status), "fattura non decifrabile"


# ── l'accesso ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize(("given", "said"), [
    ({"api_key": "sbagliato", "company_id": NIP}, "450"), ({"api_key": "buono", "company_id": "1111111111"}, "415")])
def test_the_token_and_the_company_are_checked(given, said):
    _transport, wire = simulated(KSEF, credentials={"api_key": "buono", "company_id": NIP})
    with pytest.raises(CredentialsRejected, match=said):
        send(adapter(KSEF, wire=wire, **given), KSEF)
    assert send(adapter(KSEF, wire=wire, api_key="buono", company_id=NIP), KSEF).status == "submitted"


def test_a_token_encrypted_with_another_time_is_refused(monkeypatch):
    transport, _wire = simulated(KSEF)
    original = adapter_module.encrypt_ksef_token
    monkeypatch.setattr(adapter_module, "encrypt_ksef_token",
                        lambda token, stamp, certificate: original(token, stamp + 1, certificate))
    with pytest.raises(CredentialsRejected, match="czas"):
        send(transport, KSEF)


def test_the_access_token_lasts_a_quarter_of_an_hour_and_is_renewed():
    transport, wire = simulated(KSEF, clock=MockClock(LATER))
    result = send(transport, KSEF)
    wire.advance(minutes=16)
    _status(transport, result)
    assert _calls(wire)[8:] == ["status", "refresh", "status"]
    wire.advance(days=8)
    _status(transport, result)
    assert _calls(wire)[11:] == ["status", "refresh", "challenge", "token", "auth", "redeem", "status"], \
        "anche il rinnovo scade"


# ── quando qualcosa va storto ──────────────────────────────────────────────


def test_a_failed_closing_does_not_lose_the_invoice():
    transport, wire = simulated(KSEF, "server_error@close")
    result = send(transport, KSEF)
    assert result.provider_id == wire.documents[0].key
    assert _status(transport, result).status == "accepted"


def test_a_lost_answer_is_found_in_its_session():
    transport, wire = simulated(KSEF, "timeout_after")
    with pytest.raises(OutcomeUnknown) as caught:
        send(transport, KSEF)
    found = run(transport.recover(*sale_for(KSEF), raw=caught.value.raw))
    assert found.state == "received" and found.result.provider_id == wire.documents[0].key
    assert _calls(wire)[-1] == "lookup"


def test_the_documented_limits_can_be_applied():
    transport, wire = simulated(KSEF, provider_limits=True, clock=MockClock(LATER))
    for number in range(10):
        send(transport, KSEF, number=str(number + 1))
    with pytest.raises(RateLimited) as caught:
        send(transport, KSEF, number="11")
    assert caught.value.retry_after == 1 and len(wire.documents) == 10, "dieci sessioni al secondo"
    wire.advance(seconds=1)
    assert send(transport, KSEF, number="11").status == "submitted"


def test_the_keys_live_as_long_as_the_process():
    assert ministry_keys() is ministry_keys()
    assert "not the Ministry" in _subject(ministry_keys().certificate)


def _subject(certificate):
    from cryptography import x509
    return x509.load_der_x509_certificate(base64.b64decode(certificate)).subject.rfc4514_string()


def test_every_login_can_be_forgotten():
    """Due prove non si passano l'accesso: il filo è un altro, il token anche."""
    first, second = simulated(KSEF)[1], simulated(KSEF)[1]
    for wire in (first, second):
        send(adapter(KSEF, wire=wire), KSEF)
        assert _calls(wire).count("redeem") == 1
    forget_tokens()
    send(adapter(KSEF, wire=second), KSEF, number="108/A")
    assert _calls(second).count("redeem") == 2


# ── ciò che arriva ─────────────────────────────────────────────────────────

#: Un lunedì a mezzogiorno: è arrivata anche la fattura di oggi.
MONDAY = datetime(2090, 1, 9, 12, 0, tzinfo=UTC)


async def _all(documents):
    return [document async for document in documents]


def _buyer(at=MONDAY, **options):
    wire = simulated_wire(KSEF, clock=MockClock(at), company_id=NIP, **options)
    return adapter(KSEF, wire=wire, company_id=NIP), wire


def test_the_sample_purchases_arrive_with_a_number_and_a_file():
    transport, wire = _buyer()
    found = run(_all(transport.received()))
    assert len(found) == 6, "sette giorni fa era lunedì, il sabato e la domenica non arriva niente"
    assert [document.provider_id for document in found] == [arrival.key for arrival in wire.arrivals]
    for document in found:
        assert ksef_number_is_valid(document.provider_id) and is_simulated_id(document.provider_id)
        invoice, = document.invoices()
        assert invoice.buyer.vat_number == NIP and invoice.seller.vat_number == document.sender
        assert (invoice.number, invoice.date) == (document.number, document.issued_on)
        assert document.environment == "simulator" and document.received_at.date() == document.issued_on
    assert found == sorted(found, key=lambda document: document.received_at)
    assert _calls(wire)[-7:] == ["inbox", *["file"] * 6]


def test_another_process_gives_the_same_numbers_and_the_same_files():
    first, second = (run(_all(_buyer()[0].received())) for _ in range(2))
    assert [(d.provider_id, d.content) for d in first] == [(d.provider_id, d.content) for d in second]


def test_the_next_reading_starts_where_the_list_was_complete():
    clock = MockClock(MONDAY)
    wire = simulated_wire(KSEF, clock=clock, company_id=NIP, samples=False)
    transport = adapter(KSEF, wire=wire, company_id=NIP)
    content = sale_for(KSEF)[0].content
    wire.arrive(content)
    first = run(transport.list_received())
    assert len(first) == 1 and first.complete_until == MONDAY - timedelta(minutes=1)
    clock.advance(minutes=30)
    wire.arrive(content)
    second = run(transport.list_received(since=first.complete_until))
    assert [d.provider_id for d in second][:1] == [d.provider_id for d in first], "un minuto si rilegge"
    assert len(second) == 2


def test_only_the_polish_format_arrives():
    _transport, wire = _buyer()
    with pytest.raises(ProviderConfigError, match=r"FA\(3\)"):
        wire.arrive(sale_for("storecove")[0].content)


def test_an_invoice_is_downloaded_by_its_number():
    transport, wire = simulated(KSEF)
    number = _status(transport, send(transport, KSEF)).sdi_id
    assert run(transport.fetch_received(number)).content == wire.documents[0].content, "anche una inviata"
    with pytest.raises(ProviderError, match="21164"):
        run(transport.fetch_received(KSEF_LIKE))


#: Un numero di forma giusta che qui non esiste.
KSEF_LIKE = "5265877635-20250826-0100001AF629-AF"


def test_the_receipt_is_among_the_proofs_to_keep():
    transport, _wire = simulated(KSEF)
    result = send(transport, KSEF)
    proof, = run(transport.fetch_evidence(result.provider_id))
    assert proof.content == run(transport.fetch_upo(result.provider_id)) and proof.kind == "receipt"
    refused, _wire = simulated(KSEF, "rejected:430")
    assert run(refused.fetch_evidence(send(refused, KSEF).provider_id)) == []


@pytest.mark.parametrize(("query", "body", "code"), [
    ("pageSize=5", {}, 21405), ("pageSize=300", {}, 21405), ("pageOffset=-1", {}, 21405),
    ("", {"subjectType": "Buyer"}, 21405),
    ("", {"dateRange": {"dateType": "PermanentStorage"}}, 21405),
    ("", {"dateRange": {"dateType": "PermanentStorage", "from": "2090-01-01T00:00:00"}}, 21405),
    ("", {"dateRange": {"dateType": "PermanentStorage", "from": "2089-09-01T00:00:00Z"}}, 21405),
    ("", {"dateRange": {"dateType": "PermanentStorage", "from": "2090-01-09T11:59:30Z",
                        "restrictToPermanentStorageHwmDate": True}}, 21183),
])
def test_a_search_outside_the_documented_limits_is_refused(query, body, code):
    transport, _wire = _buyer()

    async def ask():
        async with transport._client() as client:
            return await transport._call(client, "POST", f"/invoices/query/metadata?{query}", json={
                "subjectType": "Subject2",
                "dateRange": {"dateType": "PermanentStorage", "from": "2090-01-05T00:00:00Z"}, **body})

    with pytest.raises(ProviderError, match=str(code)):
        run(ask())


def test_twenty_lists_an_hour():
    clock = MockClock(MONDAY)
    transport = adapter(KSEF, wire=simulated_wire(KSEF, clock=clock, provider_limits=True), company_id=NIP)
    for _ in range(20):
        run(transport.list_received())
        clock.advance(seconds=30)
    with pytest.raises(RateLimited):
        run(transport.list_received())
