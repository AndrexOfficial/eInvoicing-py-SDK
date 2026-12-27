"""Una notifica si legge solo se l'ha mandata il fornitore."""
from __future__ import annotations

import base64
import dataclasses
import hashlib
import hmac
import json
from datetime import UTC, datetime, timedelta

import pytest

from einvoice.errors import EInvoiceError, ProviderConfigError
from einvoice.transport.presets import PROVIDER_PRESETS
from einvoice.transport.presets.facts import WebhookSignature
from einvoice.transport.webhooks import WebhookRejected, verify_webhook

READ = {"source": "https://fornitore.example/docs", "verified_on": "2026-12-26"}
NOW = datetime(2026, 12, 26, 10, 0, tzinfo=UTC)
STAMP = str(int(NOW.timestamp()))
BODY = '{"OrderID": 12345, "nome": "Caffè {timestamp}"}'.encode()

#: L'esempio della pagina di Basware, con segreto, corpo e firma attesa
#: (https://developer.basware.com, «Validating notification signature», letta il 2026-12-26).
BASWARE = WebhookSignature(header="x-bwapi-signature-256", algorithm="hmac-sha256", signature_field="v1",
                           timestamp_field="t", signed_content="{timestamp}.{body}", **READ)
BASWARE_BODY = (b'[{"taskId": "1a2ee1c0-d0ab-486d-8da6-95a8d4ac37ce", "taskStatus": "New", "taskType": '
                b'"AccountingDocuments", "taskSubType": "WaitingForTransfer", "documentId": '
                b'"3661018bdfe24eeea2ec271a45eca5b4", "expirationTime": null}]')
BASWARE_SECRET = "ad65rujltr9093ijhdkutiyua09döijhsa76d8799w8pqugdfafjdhfkjhadls"
BASWARE_HEADER = "t=1629118316,v1=55258f455c0c0427527679626967148475a12d68b19248b69a903a9970b35a02"

PAIRS = WebhookSignature(header="X-Sig", algorithm="hmac-sha256", signature_field="s", timestamp_field="t",
                         signed_content="{timestamp}.{body}", **READ)
PLAIN = WebhookSignature(header="X-Hub-Signature", algorithm="hmac-sha512", encoding="base64", prefix="sha512=",
                         **READ)
SHARED = WebhookSignature(header="Authorization", algorithm="shared-secret", prefix="Bearer ", **READ)


def _pairs_header(secret: str = "segreto", stamp: str = STAMP, body: bytes = BODY) -> str:
    digest = hmac.new(secret.encode(), stamp.encode() + b"." + body, hashlib.sha256).hexdigest()
    return f"t={stamp},s={digest}"


def _check(rule=PAIRS, *, body=BODY, headers=None, secret="segreto", now=NOW, **kw):
    return verify_webhook(rule, body=body, headers=headers if headers is not None else {"X-Sig": _pairs_header()},
                          secret=secret, now=now, **kw)


def test_the_official_example_of_a_provider_verifies():
    found = verify_webhook(BASWARE, body=BASWARE_BODY, headers={"X-BWAPI-Signature-256": BASWARE_HEADER},
                           secret=BASWARE_SECRET, now=datetime.fromtimestamp(1629118316, UTC))
    assert found.signed_at == datetime(2021, 8, 16, 12, 51, 56, tzinfo=UTC)


def test_a_good_notification_is_readable():
    found = _check()
    assert found.json()["OrderID"] == 12345 and found.signed_at == NOW
    assert "12345" not in repr(found), "il contenuto non finisce nei log"


@pytest.mark.parametrize("change", [
    {"body": BODY.replace(b"12345", b"12346")},
    {"body": BODY + b" "},
    {"secret": "altro"},
    {"headers": {"X-Sig": _pairs_header("altro")}},
    {"headers": {"X-Sig": f"t={int(STAMP) + 1},s={_pairs_header().split('s=')[1]}"}},
    {"headers": {"X-Sig": f"t={STAMP},s="}},
    {"headers": {"X-Sig": f"t={STAMP}"}},
    {"headers": {"X-Sig": _pairs_header().split(",")[1]}},
    {"headers": {"X-Sig": "t=1,t=2,s=3"}},
    {"headers": {"X-Sig": ""}},
    {"headers": {}},
    {"headers": [("X-Sig", _pairs_header()), ("x-sig", "t=1,s=2")]},
], ids=["corpo", "spazio", "segreto", "firma", "orario", "firma vuota", "senza firma", "senza orario",
        "due orari", "vuota", "assente", "doppia"])
def test_anything_else_is_refused(change):
    with pytest.raises(WebhookRejected):
        _check(**change)


@pytest.mark.parametrize("age, good", [(0, True), (299, True), (301, False), (-299, True), (-301, False),
                                       (86400, False)])
def test_an_old_notification_is_refused_even_if_well_signed(age, good):
    """Chi ne ha copiata una vera la può rimandare quando vuole."""
    later = NOW + timedelta(seconds=age)
    if good:
        assert _check(now=later).signed_at == NOW
    else:
        with pytest.raises(WebhookRejected, match="300 secondi"):
            _check(now=later)


@pytest.mark.parametrize("stamp", ["adesso", "-1", "1e9", "99999999999999"])
def test_a_signed_nonsense_time_is_refused(stamp):
    with pytest.raises(WebhookRejected, match="orario"):
        _check(headers={"X-Sig": _pairs_header(stamp=stamp)})


def test_both_secrets_work_while_changing_them():
    assert _check(secret=["nuovo", "segreto"]).signed_at == NOW
    both = f"{_pairs_header('nuovo')},s={_pairs_header().split('s=')[1]}"
    assert _check(headers={"X-Sig": both}).signed_at == NOW


@pytest.mark.parametrize("secret", [None, "", [], ["segreto", ""], b""])
def test_an_empty_secret_never_verifies(secret):
    """Una variabile d'ambiente non impostata farebbe accettare la chiave vuota."""
    empty = _pairs_header("")
    with pytest.raises(ProviderConfigError, match="segreto"):
        _check(secret=secret, headers={"X-Sig": empty})


def test_a_parsed_body_is_a_programming_error():
    for body in (json.loads(BODY), BODY.decode()):
        with pytest.raises(TypeError, match="corpo grezzo"):
            _check(body=body)


def test_a_plain_header_in_base64_with_a_prefix():
    digest = base64.b64encode(hmac.new(b"segreto", BODY, hashlib.sha512).digest()).decode()
    assert _check(PLAIN, headers={"x-hub-signature": f"sha512={digest}"}).signed_at is None
    for wrong in (digest, f"sha512={digest.lower()}", "sha512="):
        with pytest.raises(WebhookRejected):
            _check(PLAIN, headers={"X-Hub-Signature": wrong})


def test_a_separate_header_for_the_time():
    rule = dataclasses.replace(PAIRS, signature_field="", timestamp_field="", timestamp_header="X-Time")
    header = _pairs_header().split("s=")[1]
    assert _check(rule, headers={"X-Sig": header, "X-Time": STAMP}).signed_at == NOW
    with pytest.raises(WebhookRejected):
        _check(rule, headers={"X-Sig": header})


def test_a_shared_secret_is_compared_exactly():
    assert _check(SHARED, headers={"Authorization": "bearer abcdef"}, secret="abcdef").body == BODY
    for wrong in ("Bearer ABCDEF", "Bearer abcde", "abcdef", "Bearer "):
        with pytest.raises(WebhookRejected):
            _check(SHARED, headers={"Authorization": wrong}, secret="abcdef")


# ── i gettoni firmati ───────────────────────────────────────────────────────

pytest.importorskip("cryptography")
ENDPOINT = "https://app.example/notifiche"


def _segment(content: bytes) -> str:
    return base64.urlsafe_b64encode(content).rstrip(b"=").decode()


@pytest.fixture(scope="module")
def keys():
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    pair = [ec.generate_private_key(ec.SECP256R1()) for _ in range(2)]
    pem = pair[0].public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo).decode()
    return pair[0], pair[1], WebhookSignature(header="Authorization", algorithm="jwt-es256", prefix="Bearer ",
                                              public_key=pem, issuer="https://fornitore.example", **READ)


def _token(key, *, header=None, **claims) -> str:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

    said = {"iss": "https://fornitore.example", "aud": [ENDPOINT], "jti": "m1", "iat": int(STAMP),
            "exp": int(STAMP) + 10800, **claims}
    signed = ".".join(_segment(json.dumps(p).encode()) for p in (header or {"alg": "ES256", "typ": "JWT"}, said))
    r, s = decode_dss_signature(key.sign(signed.encode(), ec.ECDSA(hashes.SHA256())))
    return f"Bearer {signed}.{_segment(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))}"


def test_a_token_signed_by_the_provider_verifies(keys):
    key, _, rule = keys
    found = _check(rule, headers={"Authorization": _token(key)}, secret=None, audience=ENDPOINT)
    assert found.claims["jti"] == "m1"


@pytest.mark.parametrize("claims, why", [
    ({"iss": "https://altri.example"}, "emesso"),
    ({"aud": ["https://un-altro-iscritto.example/hook"]}, "altro endpoint"),
    ({"aud": None}, "altro endpoint"),
    ({"exp": int(STAMP) - 61}, "scaduto"),
    ({"exp": None}, "scaduto"),
    ({"iat": int(STAMP) + 61}, "futuro"),
])
def test_a_token_for_someone_else_or_expired_is_refused(keys, claims, why):
    """Il gettone non copre il corpo: uno valido, mandato a un altro iscritto,
    aprirebbe la porta a un contenuto qualunque."""
    key, _, rule = keys
    with pytest.raises(WebhookRejected, match=why):
        _check(rule, headers={"Authorization": _token(key, **claims)}, secret=None, audience=ENDPOINT)


def test_a_token_needs_the_right_key_and_algorithm(keys):
    key, stranger, rule = keys
    unsigned = ".".join([*_token(key, header={"alg": "none"}).split(".")[:2], ""])
    broken = _token(key)[:-4] + "AAAA"
    for token in (_token(stranger), unsigned, _token(key, header={"alg": "HS256"}), broken, "Bearer x", "Bearer a.b.c",
                  _token(key).removeprefix("Bearer ")):
        with pytest.raises(WebhookRejected):
            _check(rule, headers={"Authorization": token}, secret=None, audience=ENDPOINT)


def test_a_token_asks_which_endpoint_it_is_for(keys):
    key, _, rule = keys
    with pytest.raises(ProviderConfigError, match="audience"):
        _check(rule, headers={"Authorization": _token(key)}, secret=None)


# ── i preset ────────────────────────────────────────────────────────────────


def test_a_provider_without_a_documented_signature_says_so():
    without = next(p for p in PROVIDER_PRESETS.values() if p.webhook_signature is None)
    with pytest.raises(ProviderConfigError, match="non documenta una firma"):
        verify_webhook(without.key, body=b"{}", headers={}, secret="x")
    with pytest.raises(ProviderConfigError, match="sconosciuto"):
        verify_webhook("non-esiste", body=b"{}", headers={}, secret="x")


def test_a_preset_rule_is_used_by_key(monkeypatch):
    preset = dataclasses.replace(PROVIDER_PRESETS["billit"], webhook_signature=PAIRS)
    monkeypatch.setitem(PROVIDER_PRESETS, "billit", preset)
    assert _check("billit").signed_at == NOW and _check(preset).signed_at == NOW


@pytest.mark.parametrize("key", sorted(k for k, p in PROVIDER_PRESETS.items() if p.webhook_signature))
def test_every_declared_signature_refuses_a_forged_notification(key):
    rule = PROVIDER_PRESETS[key].webhook_signature
    with pytest.raises((WebhookRejected, EInvoiceError)):
        verify_webhook(key, body=b'{"status": "delivered"}', headers={rule.header: rule.prefix + "x"},
                       secret="segreto", audience=ENDPOINT)


def test_an_unreadable_body_is_refused():
    body = b"[1, 2]"
    found = _check(body=body, headers={"X-Sig": _pairs_header(body=body)})
    with pytest.raises(WebhookRejected):
        found.json()
