"""L'hub simulato: ogni modo di scrivere un contratto, e chi non lo rispetta."""
from __future__ import annotations

import sys
from contextlib import nullcontext

import pytest
from sim_tools import PROVIDERS, START, run, sale_for, send, shape_of, simulated

from einvoice.errors import (
    CredentialsRejected,
    DocumentRejected,
    OutcomeUnknown,
    ProviderError,
    ProviderUnreachable,
    RateLimited,
    SigningUnavailable,
    WebhookRejected,
)
from einvoice.mock import MockClock
from einvoice.simulator import is_simulated_id, signing, simulated_wire, webhook_public_key
from einvoice.simulator.model import SimRequest
from einvoice.transport import transport_for_provider
from einvoice.transport.presets import PROVIDER_PRESETS
from einvoice.transport.presets.facts import (
    AccessCheck,
    DocumentLookup,
    IdempotencyKey,
    RateLimit,
    WebhookSignature,
)
from einvoice.transport.presets.model import _hub
from einvoice.transport.webhooks import verify_webhook

#: La fonte di un fatto inventato per la prova.
READ = {"source": "https://docs.example/api", "verified_on": "2026-12-26"}
SALE = "invoicetronic"  # una fattura fra privati, in FatturaPA


def _preset(extra=None, **facts):
    with_password = (extra or {}).get("auth_scheme") in ("basic", "oauth2")
    return _hub("prova", "Prova", "IT", base_url="https://api.prova.example/v1", renderer="fatturapa",
                creds=("username", "password") if with_password else ("api_key",), extra=extra, **facts)


@pytest.fixture
def provider(monkeypatch):
    """L'adattatore configurato con ``extra`` davanti a un fornitore che fa quello
    che dice il suo preset; ``really`` è un preset diverso da quello dell'adattatore."""
    def build(extra=None, *, scenario="auto", really=None, given=None, wire=None, facts=None, **options):
        preset = _preset(extra, **(facts or {}))
        monkeypatch.setitem(PROVIDER_PRESETS, "prova", preset)
        wire = wire or simulated_wire(_preset(really) if really is not None else preset,
                                      scenario=scenario, **options)
        return transport_for_provider("prova", wire=wire, **(given or {})), wire
    return build


def _calls(wire):
    return [e.operation for e in wire.log]


# ── ogni modo di scrivere un contratto ─────────────────────────────────────

OAUTH = {"auth_scheme": "oauth2", "token_path": "/oauth/token"}
CONTRACTS = {
    "senza niente": {},
    "campi annidati": {
        "content_field": "document.content", "filename_field": "document.name", "id_field": "result.guid",
        "status_field": "result.state", "extra_fields": {"document": {"type": "{document_type}"}, "ok": True}},
    "modulo": {
        "body_format": "multipart", "content_field": "file",
        "extra_fields": {"mode": "test", "about": {"kind": "{document_type}", "company": "{company_id}"},
                         "flag": True, "n": 3}},
    "risposta in XML": {
        "answer_format": "xml", "id_field": "index", "status_field": "stare", "body_format": "xml",
        "content_type": "text/plain", "error_field": "Errors.errorMessage",
        "upload_path": "/upload?standard=UBL&cif={company_id}", "status_path": "/state?index={id}",
        "status_map": {"ok": "delivered", "nok": "rejected", "in corso": "pending"}},
    "identificativo nell'intestazione": {
        "id_header": "Location", "body_format": "xml", "upload_path": "/{company_id}/invoices",
        "status_path": "/{company_id}/invoices/{id}/status"},
    "storia degli stati": {"status_latest_by": "date", "status_field": "status.code", "id_field": "invoiceId"},
    "stato della prima voce": {"status_field": "items.0.status", "message_field": "items.0.notes"},
    "identificativo e stato nello stesso campo": {
        "id_field": "Data", "status_field": "Data.State", "message_field": "Data.Errors"},
    "storia dentro un campo": {
        "status_latest_by": "date", "status_field": "status.code", "status_items": "history.items"},
    "credenziali nelle intestazioni": {
        "auth_scheme": "basic", "app_key": "k9",
        "headers": {"X-App": "{app_key}", "Party": "{company_id}", "Account": "{basic}", "Accept": "a/b"}},
    "chiave in un'intestazione": {"auth_scheme": "apikey", "auth_header": "X-Key"},
    "Authorization scritta dal preset": {"headers": {"Authorization": "Token token={api_key}"}},
    "documento come testo": {"content_field": "XML", "content_encoding": "text", "filename_field": ""},
    "notifica in una forma sua": {
        "notification_status_field": "event.data.state", "notification_id_field": "event.data.invoice",
        "notification_match": {"event.code": "invoice.state"}},
    "accesso OAuth": {**OAUTH, "token_fields": {"scope": "send"}},
    "accesso OAuth nell'intestazione": {**OAUTH, "token_auth": "basic"},
    "accesso suo": {
        **OAUTH, "token_auth": "fields", "token_format": "json", "token_field": "Data.token",
        "token_fields": {"Username": "{username}", "Password": "{password}"},
        "upload_path": "/{document_type}/send", "document_types": {"invoice": "INV", "credit_note": "CN"}},
}


@pytest.mark.parametrize("extra", CONTRACTS.values(), ids=CONTRACTS)
def test_every_way_of_writing_a_contract_is_understood(provider, extra):
    transport, wire = provider(extra, given={"company_id": "42 bis"})
    result = send(transport, SALE)
    document, = wire.documents
    status = run(transport.fetch_status(result.provider_id))
    assert (result.status, status.status) == ("submitted", "delivered")
    assert is_simulated_id(result.provider_id) and result.provider_id == document.key
    assert status.sdi_id == document.network_id
    notification = transport.parse_notification(wire.webhooks()[0].payload)
    assert notification.type.value == "delivered" and notification.sdi_id == document.network_id
    assert notification.provider_id == result.provider_id, "la notifica dice di quale fattura parla"
    assert document.content == sale_for(SALE)[0].content, "il file arriva intero"


#: (ciò che dice il preset, ciò che vuole il fornitore, cosa risponde).
BROKEN = [
    ({}, {"headers": {"X-App": "k9"}}, "X-App"),
    ({"headers": {"X-App": "k8"}}, {"headers": {"X-App": "k9"}}, "X-App"),
    ({}, {"extra_fields": {"document": {"type": "invoice"}}}, "document.type"),
    ({"extra_fields": {"ok": "true"}}, {"extra_fields": {"ok": True}}, "«ok»"),
    ({}, {"content_field": "file"}, "«file»"),
    ({}, {"body_format": "xml"}, "Content-Type: application/xml"),
    ({"body_format": "xml"}, {"body_format": "xml", "content_type": "text/plain"}, "text/plain"),
    ({"body_format": "xml"}, {}, "application/json"),
    ({"upload_path": "/{document_type}/new"},
     {"upload_path": "/{document_type}/new", "document_types": {"invoice": "INV"}}, "«invoice» sconosciuto"),
    ({"body_format": "multipart"}, {"body_format": "multipart", "extra_fields": {"n": 3}}, "«n»"),
    ({"error_field": "Errors"}, {"error_field": "Errors", "content_field": "file"}, "«file»"),
    ({"extra_fields": {"who": {"id": "42"}}}, {"extra_fields": {"who": {"id": "x{company_id}"}}}, "«who.id»"),
    ({"content_encoding": "text"}, {}, "«content» non c'è"),
    ({"content_field": "XML"}, {"content_field": "XML", "content_encoding": "text"}, "«XML» non c'è"),
]


@pytest.mark.parametrize(("adapter", "really", "said"), BROKEN, ids=[b[2] for b in BROKEN])
def test_a_request_that_breaks_the_contract_is_refused_and_says_why(provider, adapter, really, said):
    """Un preset sbagliato si vede qui: il simulatore non è più indulgente del vero."""
    transport, wire = provider(adapter, really=really)
    with pytest.raises(DocumentRejected, match=said):
        send(transport, SALE)
    assert wire.documents == []


def test_a_nested_field_of_a_form_is_a_part_in_json(provider):
    """RFC 7578 §4.4: senza il suo tipo, un oggetto in un modulo è solo del testo."""
    _transport, wire = provider({"body_format": "multipart", "extra_fields": {"about": {"kind": "a"}}})
    for kind, status in (("application/json", 201), ("text/plain", 400)):
        body = "".join(f"--x\r\nContent-Disposition: form-data; {name}\r\nContent-Type: {mime}\r\n\r\n{text}\r\n"
                       for name, mime, text in (('name="about"', kind, '{"kind": "a"}'),
                                                ('name="file"; filename="a.xml"', "application/xml", "<a/>")))
        assert wire.provider.handle(SimRequest.build(
            "POST", "/v1/invoices", {"Authorization": "Bearer x", "Content-Type": "multipart/form-data; boundary=x"},
            f"{body}--x--\r\n".encode())).status == status


def test_a_field_of_errors_is_written_only_when_there_is_one(provider):
    extra = {"status_field": "invoice.state", "message_field": "invoice.errors.text"}
    for scenario, said in (("delivered", None), ("rejected:00404", "00404")):
        transport, wire = provider(extra, scenario=scenario)
        message = run(transport.fetch_status(send(transport, SALE).provider_id)).message
        assert (message is None) if said is None else said in message
        assert ("errors" in wire.webhooks()[-1].payload["invoice"]) is (said is not None)


@pytest.mark.parametrize("key", [
    key for key in PROVIDERS if shape_of(key) == "hub" and PROVIDER_PRESETS[key].extra.get("status_map")])
def test_a_provider_says_only_the_words_it_declares(key):
    """Una parola che il fornitore non usa proverebbe una strada che in produzione non c'è."""
    words = PROVIDER_PRESETS[key].extra["status_map"]
    for outcome in ("delivered", "not_delivered", "rejected"):
        transport, _wire = simulated(key, outcome)
        status = run(transport.fetch_status(send(transport, key).provider_id))
        assert status.sdi_status in words or (status.sdi_status, status.status) == (None, "unknown"), outcome


def test_a_notification_has_the_words_of_the_events(provider):
    """Maventa: lo stato è «DELIVERED», la notifica «DOCUMENTS.INVOICE.DELIVERED». Di un passo
    che non ha un evento non avvisa."""
    states = {"PENDING": "pending", "DELIVERED": "delivered", "FAILED": "not_delivered"}
    failed, delivered = {"DOC.FAILED": "not_delivered"}, {"DOC.DELIVERED": "delivered"}
    for scenario, words, status, events in (
            ("delivered", {**failed, **delivered}, "DELIVERED", ["DOC.DELIVERED"]),
            ("rejected", {**failed, **delivered}, "FAILED", ["DOC.FAILED"]),
            ("delivered", failed, "DELIVERED", [])):
        transport, wire = provider({"status_map": {**states, **words}, "notification_status_field": "event"},
                                   scenario=scenario)
        result = send(transport, SALE)
        assert run(transport.fetch_status(result.provider_id)).sdi_status == status
        assert [hook.payload["event"] for hook in wire.webhooks()] == events


def test_the_reason_in_a_notification_is_where_the_preset_says(provider):
    """Di solito non è il campo della lettura dello stato: B2Brouter ha ``data.reasons.text``."""
    extra = {"message_field": "text", "notification_status_field": "data.state",
             "notification_message_field": "data.reasons.text"}
    for scenario, said in (("delivered", None), ("rejected:00404", "00404")):
        transport, wire = provider(extra, scenario=scenario)
        send(transport, SALE)
        payload = wire.webhooks()[-1].payload
        message = transport.parse_notification(payload).message
        assert (message is None) if said is None else said in message
        assert "text" not in payload["data"] and ("reasons" in payload["data"]) is (said is not None)


@pytest.mark.parametrize(("key", "scenario", "said"), [
    ("prova", "rejected:00404", "00404"), ("prova", "not_delivered", None),
    ("billit", "rejected", "ha rifiutato"), ("billit", "unknown_recipient", "non è registrato"),
    ("billit", "not_delivered", "recapito è fallito"), ("billit", "refused", None)])
def test_who_tells_the_outcome_in_the_answer_refuses_there(provider, key, scenario, said):
    """Billit non ha uno stato da rileggere e non avvisa: «If not compliant, then an error will be
    returned and the document will not be sent». Su SdI una mancata consegna è una fattura emessa."""
    sale = SALE if key == "prova" else key
    transport, wire = provider(scenario=scenario, facts={
        "notifications": "answer", "supports": ("send",)}) if key == "prova" else simulated(key, scenario)
    if said is None:
        assert send(transport, sale).status == "submitted"
    else:
        with pytest.raises(DocumentRejected, match=said) as caught:
            send(transport, sale)
        assert not isinstance(caught.value, OutcomeUnknown)
    assert len(wire.documents) == 1 and wire.webhooks() == []


def test_the_same_refused_document_is_refused_again():
    """La chiave di idempotenza ridà la prima risposta, che era un no."""
    transport, wire = simulated("billit", ["rejected", "auto"])
    for _time in range(2):
        with pytest.raises(DocumentRejected, match="ha rifiutato"):
            send(transport, "billit")
    assert len(wire.documents) == 1
    assert send(transport, "billit", number="108/A").status == "submitted"


def test_an_address_the_provider_does_not_have_is_a_404(provider):
    transport, wire = provider({"upload_path": "/invoice"}, really={})
    with pytest.raises(ProviderError, match="Indirizzo sconosciuto"):
        send(transport, SALE)
    assert _calls(wire) == ["unknown"]


# ── le credenziali ─────────────────────────────────────────────────────────


@pytest.mark.parametrize(("extra", "right", "wrong"), [
    ({}, {"api_key": "giusta"}, {"api_key": "sbagliata"}),
    ({}, {"username": "u", "password": "p"}, {"username": "u", "password": "x"}),
    ({}, {"username": "u", "password": "p"}, {"api_key": "giusta"}),
    ({}, {"api_key": "giusta"}, {"username": "u", "password": "p"}),
    ({"auth_scheme": "apikey"}, {"api_key": "giusta"}, {"api_key": "sbagliata"}),
    ({"headers": {"Authorization": "Token {api_key}"}}, {"api_key": "giusta"}, {"api_key": "sbagliata"}),
    ({"auth_scheme": "basic"}, {"username": "u", "password": "p"}, {"username": "u", "password": "x"}),
    (OAUTH, {"username": "u", "password": "p"}, {"username": "u", "password": "x"}),
    ({**OAUTH, "token_auth": "basic"}, {"username": "u", "password": "p"}, {"username": "x", "password": "p"}),
])
def test_declared_credentials_are_the_only_good_ones(provider, extra, right, wrong):
    transport, wire = provider(extra, credentials=right, given=right)
    assert send(transport, SALE).status == "submitted"
    transport, wire = provider(extra, credentials=right, given=wrong)
    with pytest.raises(CredentialsRejected):
        send(transport, SALE)
    assert wire.documents == []


def test_a_lone_key_is_the_user_of_basic(provider):
    """Chi ha solo una chiave la manda come nome utente, con la password vuota."""
    for sent, error in (("sola", None), ("altra", CredentialsRejected)):
        transport, wire = provider({"auth_scheme": "basic"}, credentials={"api_key": "sola"},
                                   given={"api_key": sent})
        with pytest.raises(error) if error else nullcontext():
            send(transport, SALE)
        assert len(wire.documents) == (error is None)


def test_who_already_has_a_token_does_not_sign_in(provider):
    transport, wire = provider(OAUTH, credentials={"api_key": "gia-avuto"}, given={"api_key": "gia-avuto"})
    assert send(transport, SALE).status == "submitted" and _calls(wire) == ["send"]


@pytest.mark.parametrize(("scenario", "outcome", "calls"), [
    ("auto", "submitted", ["auth", "send"]),
    ("expired_token", "submitted", ["auth", "send", "refresh", "send"]),
    ("expired_token+bad_credentials@refresh", CredentialsRejected, ["auth", "send", "refresh"]),
    ("bad_credentials@auth", CredentialsRejected, ["auth"]),
    ("forbidden@auth", CredentialsRejected, ["auth"]),
    ("rate_limited:7@auth", RateLimited, ["auth"]),
    # L'accesso perso non è un documento perso: niente è partito.
    ("server_error@auth", ProviderUnreachable, ["auth"]),
    ("timeout_after@auth", ProviderUnreachable, ["auth"]),
    ("unreadable@auth", ProviderError, ["auth"]),
])
def test_signing_in_can_go_wrong_too(provider, scenario, outcome, calls):
    transport, wire = provider(OAUTH, scenario=scenario)
    if outcome == "submitted":
        assert send(transport, SALE).status == outcome and len(wire.documents) == 1
    else:
        with pytest.raises(outcome) as caught:
            send(transport, SALE)
        assert not isinstance(caught.value, OutcomeUnknown) and wire.documents == []
    assert _calls(wire) == calls


# ── lo stesso documento due volte ──────────────────────────────────────────


@pytest.mark.parametrize(("where", "extra"), [
    ({"header": "Idempotency-Key"}, {}), ({"body_field": "request.key"}, {}),
    (None, {"upload_path": "/dispatcher?documentId={idempotency_key}"}),
], ids=["nell'intestazione", "nel corpo", "nell'indirizzo"])
def test_an_idempotency_key_gives_back_the_first_document(provider, where, extra):
    facts = {"idempotency": IdempotencyKey(**where, **READ)} if where else {}
    transport, wire = provider(extra, facts=facts)
    first, second = send(transport, SALE), send(transport, SALE)
    assert first.provider_id == second.provider_id and len(wire.documents) == 1
    other = send(transport, SALE, number="108/A")
    assert other.provider_id != first.provider_id and len(wire.documents) == 2


def test_a_key_already_used_can_be_refused_instead(provider):
    """C'è chi alla seconda volta risponde 422 (Storecove): il primo documento c'è, e resta uno."""
    facts = {"idempotency": IdempotencyKey(body_field="guid", repeated="refused", **READ)}
    transport, wire = provider(facts=facts)
    send(transport, SALE)
    with pytest.raises(DocumentRejected, match=r"422.*già stata usata"):
        send(transport, SALE)
    assert len(wire.documents) == 1


def test_without_a_key_the_second_copy_is_discarded_by_sdi(provider):
    """Un hub senza idempotenza la passa due volte: è SdI a scartarla."""
    transport, wire = provider()
    first, second = send(transport, SALE), send(transport, SALE)
    assert [d.rejected for d in wire.documents] == [False, True]
    assert wire.documents[1].submission.blocking[0].code == "00002", "nome del file già usato"
    assert first.provider_id != second.provider_id


@pytest.mark.parametrize("rule", [
    DocumentLookup(path="/sent?name={filename}", match="file.name", by="filename", items="results", **READ),
    DocumentLookup(path="/{company_id}/sent?n={number}", match="nr", by="number", date_field="made.on", **READ),
], ids=["per nome del file", "per numero e data"])
def test_after_a_lost_answer_the_document_is_found(provider, rule):
    transport, wire = provider(scenario="timeout_after", facts={"document_lookup": rule},
                               given={"company_id": "42"})
    with pytest.raises(OutcomeUnknown) as caught:
        send(transport, SALE)
    found = run(transport.recover(*sale_for(SALE), raw=caught.value.raw))
    assert found.state == "received" and found.result.provider_id == wire.documents[0].key
    absent = run(transport.recover(*sale_for(SALE, number="999/A")))
    assert absent.state == "not_received" and absent.safe_to_resend


def test_the_access_can_be_tried_without_sending(provider):
    check = AccessCheck(path="/user/companies", **READ)
    transport, wire = provider(facts={"access_check": check}, credentials={"username": "u", "password": "p"},
                               extra={"auth_scheme": "basic"}, given={"username": "u", "password": "p"})
    assert run(transport.check()).access == "accepted" and _calls(wire) == ["access"] and wire.documents == []


# ── i limiti di frequenza che il fornitore scrive ──────────────────────────


def test_the_limits_of_the_preset_can_be_applied(provider):
    limits = (RateLimit(requests=2, every=1, per="minute", scope="per azienda, solo invii", **READ),
              RateLimit(requests=5, every=1, per="hour", scope="per azienda", **READ),
              RateLimit(requests=1, every=1, per="day", scope="solo esportazioni", **READ))
    transport, wire = provider(facts={"rate_limits": limits}, provider_limits=True, clock=MockClock(START))
    for number in ("1", "2"):
        send(transport, SALE, number=number)
    with pytest.raises(RateLimited) as caught:
        send(transport, SALE, number="3")
    assert caught.value.retry_after == 60, "due invii al minuto"
    wire.advance(seconds=61)
    result = send(transport, SALE, number="3")
    run(transport.fetch_status(result.provider_id))
    run(transport.fetch_status(result.provider_id))
    with pytest.raises(RateLimited) as caught:
        run(transport.fetch_status(result.provider_id))
    assert 3500 < caught.value.retry_after <= 3600, "cinque chiamate all'ora, qualunque siano"


def test_without_asking_for_them_no_limit_applies(provider):
    limits = (RateLimit(requests=1, every=1, per="day", scope="", **READ),)
    transport, wire = provider(facts={"rate_limits": limits}, clock=MockClock(START))
    for number in "123":
        send(transport, SALE, number=number)
    assert len(wire.documents) == 3


# ── le notifiche ───────────────────────────────────────────────────────────

SIGNATURES = {
    "orario e firma nella stessa intestazione": WebhookSignature(
        header="X-Signature", algorithm="hmac-sha256", encoding="hex", signature_field="s",
        timestamp_field="t", signed_content="{timestamp}.{body}", **READ),
    "orario a parte": WebhookSignature(
        header="X-Signature", algorithm="hmac-sha512", encoding="base64", timestamp_header="X-Timestamp",
        signed_content="{timestamp}{body}", **READ),
    "prefisso": WebhookSignature(header="X-Hub-Signature", algorithm="hmac-sha1", prefix="sha1=", **READ),
    "segreto fisso": WebhookSignature(header="Authorization", algorithm="shared-secret", prefix="Bearer ", **READ),
}


@pytest.mark.parametrize("rule", SIGNATURES.values(), ids=SIGNATURES)
def test_a_notification_is_signed_as_the_provider_signs(provider, rule):
    transport, wire = provider(facts={"webhook_signature": rule}, clock=MockClock(START),
                               credentials={"webhook_secret": "concordato", "api_key": "simulator"})
    result = send(transport, SALE)
    hook, = wire.webhooks()
    verified = verify_webhook("prova", body=hook.body, headers=hook.headers, secret="concordato", now=START)
    assert transport.parse_notification(verified.json()).sdi_id == wire.documents[0].network_id
    assert hook.provider_id == result.provider_id
    with pytest.raises(WebhookRejected):
        verify_webhook("prova", body=hook.body, headers=hook.headers, secret="un altro", now=START)
    if rule.algorithm != "shared-secret":
        with pytest.raises(WebhookRejected):
            verify_webhook("prova", body=hook.body + b" ", headers=hook.headers, secret="concordato", now=START)


def test_a_signed_token_is_checked_with_the_key_of_the_simulator(provider):
    pytest.importorskip("cryptography")
    rule = WebhookSignature(header="Authorization", algorithm="jwt-es256", prefix="Bearer ",
                            issuer="https://prova.example", public_key=webhook_public_key(), **READ)
    address = "https://gestionale.example/notifiche"
    transport, wire = provider(facts={"webhook_signature": rule}, clock=MockClock(START),
                               credentials={"webhook_url": address})
    send(transport, SALE)
    hook, = wire.webhooks()
    verified = verify_webhook(rule, body=hook.body, headers=hook.headers, audience=address, now=START)
    assert verified.claims["jti"] == f"{hook.provider_id}:{hook.kind}"
    with pytest.raises(WebhookRejected):
        verify_webhook(rule, body=hook.body, headers=hook.headers, audience="https://altro.example", now=START)


def test_a_signed_token_without_cryptography_says_what_to_install(provider, monkeypatch):
    pytest.importorskip("cryptography")
    rule = WebhookSignature(header="Authorization", algorithm="jwt-es256", prefix="Bearer ",
                            issuer="https://prova.example", public_key=webhook_public_key(), **READ)
    transport, wire = provider(facts={"webhook_signature": rule})
    send(transport, SALE)
    signing._key.cache_clear()
    monkeypatch.setitem(sys.modules, "cryptography.hazmat.primitives.asymmetric", None)
    for ask in (wire.webhooks, webhook_public_key):
        with pytest.raises(SigningUnavailable, match=r"einvoice\[signing\]"):
            ask()


def test_the_real_key_of_a_provider_never_accepts_a_simulated_notification(provider):
    ec = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.ec")
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    real = ec.generate_private_key(ec.SECP256R1()).public_key().public_bytes(
        Encoding.PEM, PublicFormat.SubjectPublicKeyInfo).decode()
    rule = WebhookSignature(header="Authorization", algorithm="jwt-es256", prefix="Bearer ",
                            issuer="https://prova.example", public_key=real, **READ)
    transport, wire = provider(facts={"webhook_signature": rule}, clock=MockClock(START))
    send(transport, SALE)
    hook, = wire.webhooks()
    with pytest.raises(WebhookRejected):
        verify_webhook(rule, body=hook.body, headers=hook.headers, now=START,
                       audience="https://webhook.simulator.invalid/")


@pytest.mark.parametrize(("scenario", "public", "kinds", "state"), [
    ("auto", False, ["RC"], "delivered"), ("rejected:00404", False, ["NS"], "rejected"),
    ("not_delivered", False, ["MC"], "not_delivered"), ("accepted", True, ["RC", "NE+"], "accepted"),
    ("refused", True, ["RC", "NE-"], "rejected"), ("deadline_passed", True, ["RC", "DT"], "accepted")])
def test_openapi_notifies_in_the_form_it_documents(scenario, public, kinds, state):
    """L'unico hub di cui la notifica è pubblicata: ``customer-notification``."""
    wire = simulated_wire("openapi_it", scenario=scenario)
    transport = transport_for_provider("openapi_it", wire=wire)
    result = send(transport, "openapi_it", public=public)
    hooks = wire.webhooks()
    assert [hook.kind for hook in hooks] == kinds
    told = hooks[-1].payload["data"]["notification"]
    assert hooks[-1].payload["event"] == "customer-notification"
    assert (told["invoice_uuid"], told["type"]) == (result.provider_id, kinds[-1].rstrip("+-"))
    notification = transport.parse_notification(hooks[-1].payload)
    assert notification.target_state().value == state
    assert notification.sdi_id == wire.documents[0].network_id
    if scenario.startswith("rejected"):
        assert "00404" in notification.message


def test_a_wrong_name_in_the_preset_is_seen_here_and_not_in_production(provider):
    """Il fornitore chiama ``x.y`` ciò che il preset cerca in ``a.b``."""
    transport, wire = provider({"id_field": "a.b"}, really={"id_field": "x.y"})
    result = send(transport, SALE)
    assert result.provider_id is None and "id_field" in result.message and len(wire.documents) == 1
