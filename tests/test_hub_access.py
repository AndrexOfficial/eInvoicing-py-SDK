"""L'accesso a un hub: chiavi, intestazioni proprie e token OAuth 2.0."""
import asyncio
import base64
from urllib.parse import parse_qs

import pytest

from einvoice.errors import (
    CredentialsRejected,
    OutcomeUnknown,
    ProviderConfigError,
    ProviderError,
    ProviderUnreachable,
    SandboxUnavailable,
)
from einvoice.transport import PROVIDER_PRESETS, TransportConfig
from einvoice.transport._tokens import forget_tokens
from einvoice.transport.generic_hub import GenericHubTransport
from einvoice.transport.presets.model import _hub, _sandbox
from wire_tools import ScriptedWire, lost, ok, sale

LIVE, TEST = "https://api.fornitore.example", "https://prova.fornitore.example"
LIVE_LOGIN, TEST_LOGIN = "https://accesso.fornitore.example", "https://accesso-prova.fornitore.example"
SOURCE = "https://docs.fornitore.example/ambienti"
OAUTH = {"auth_scheme": "oauth2", "token_path": "/oauth/token"}


@pytest.fixture(autouse=True)
def _no_tokens_from_other_tests():
    forget_tokens()


def _send(hub):
    return asyncio.run(hub.transmit(*sale()))


def _transport(wire, *, extra, environment="production", **fields):
    return GenericHubTransport(TransportConfig(**{
        "name": "prova", "base_url": LIVE, "username": "app-1", "password": "s3greto-app",
        "environment": environment, "extra": extra, "wire": wire, **fields}))


@pytest.fixture
def preset(monkeypatch):
    """Un fornitore con l'accesso su un host suo, vero e di prova."""
    def declare(**fields):
        made = _hub("prova", "Fornitore di prova", "IT", base_url=LIVE, **{
                        "creds": ("client_id", "client_secret"), "extra": OAUTH, "auth_url": LIVE_LOGIN,
                        "sandbox": _sandbox("public", source=SOURCE, url=TEST, auth_url=TEST_LOGIN),
                        **fields})
        monkeypatch.setitem(PROVIDER_PRESETS, "prova", made)
        return made
    return declare


def _token(value="tok-1", **more):
    return ok({"access_token": value, "token_type": "Bearer", "expires_in": 3600, **more})


# ── il token ───────────────────────────────────────────────────────────────


def test_the_application_signs_in_with_a_form_and_sends_with_the_token():
    wire = ScriptedWire(_token(), ok({"id": "D1"}))
    result = _send(_transport(wire, extra={**OAUTH, "token_fields": {"scope": "send", "audience": "api"}}))

    assert result.provider_id == "D1"
    assert wire.calls == ["POST /oauth/token", "POST /invoices"]
    signin, upload = wire.seen
    assert signin.headers["content-type"] == "application/x-www-form-urlencoded"
    assert parse_qs(signin.content.decode()) == {
        "grant_type": ["client_credentials"], "client_id": ["app-1"], "client_secret": ["s3greto-app"],
        "scope": ["send"], "audience": ["api"]}
    assert upload.headers["authorization"] == "Bearer tok-1"


def test_the_credentials_can_travel_in_the_header_and_have_their_own_names():
    wire = ScriptedWire(_token(), ok({"id": "D1"}))
    _send(_transport(wire, username=None, password=None, extra={
        **OAUTH, "token_auth": "basic", "client_id": "chiave", "client_secret": "segreto-lungo"}))
    signin = wire.seen[0]
    assert signin.headers["authorization"] == "Basic " + base64.b64encode(b"chiave:segreto-lungo").decode()
    assert parse_qs(signin.content.decode()) == {"grant_type": ["client_credentials"]}


def test_the_token_is_shared_and_asked_again_only_when_it_ends(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr("time.monotonic", lambda: now[0])
    wire = ScriptedWire(_token("primo", expires_in=300), ok({"id": "1"}), ok({"id": "2"}),
                        _token("secondo", expires_in=300), ok({"id": "3"}))
    _send(_transport(wire, extra=OAUTH))
    now[0] += 260  # dura cinque minuti: ne restano ancora
    _send(_transport(wire, extra=OAUTH))
    now[0] += 20   # mancano venti secondi: non basterebbero a finire un invio
    _send(_transport(wire, extra=OAUTH))
    assert [r.headers.get("authorization") for r in wire.seen] == [
        None, "Bearer primo", "Bearer primo", None, "Bearer secondo"]


def test_another_application_does_not_use_the_same_token():
    wire = ScriptedWire(_token("uno"), ok({"id": "1"}), _token("due"), ok({"id": "2"}))
    _send(_transport(wire, extra=OAUTH))
    _send(_transport(wire, extra=OAUTH, password="un-altro-segreto"))
    assert wire.calls.count("POST /oauth/token") == 2


def test_a_refused_token_is_renewed_once_and_the_call_repeated():
    wire = ScriptedWire(_token("vecchio"), ok(status=401), _token("nuovo"), ok({"id": "D1"}))
    assert _send(_transport(wire, extra=OAUTH)).provider_id == "D1"
    assert wire.seen[-1].headers["authorization"] == "Bearer nuovo"

    forget_tokens()
    wire = ScriptedWire(_token("vecchio"), ok(status=401), _token("nuovo"), ok(status=401))
    with pytest.raises(CredentialsRejected):
        _send(_transport(wire, extra=OAUTH))
    assert len(wire.seen) == 4, "un solo rinnovo"


def test_only_a_401_repeats_the_call():
    """Un 403 è una risposta: il documento non si manda due volte per provarci."""
    wire = ScriptedWire(_token(), ok(status=403))
    with pytest.raises(CredentialsRejected):
        _send(_transport(wire, extra=OAUTH))
    assert wire.calls == ["POST /oauth/token", "POST /invoices"]


def test_a_fixed_key_refused_is_not_repeated():
    wire = ScriptedWire(ok(status=401))
    with pytest.raises(CredentialsRejected):
        _send(_transport(wire, extra={}, api_key="chiave-fissa"))
    assert len(wire.seen) == 1


def test_a_lost_sign_in_is_never_an_unknown_outcome():
    with pytest.raises(ProviderUnreachable) as caught:
        _send(_transport(ScriptedWire(lost()), extra=OAUTH))
    assert not isinstance(caught.value, OutcomeUnknown)
    assert "nessun documento è partito" in str(caught.value)


def test_a_refused_application_says_so_without_the_secret():
    wire = ScriptedWire(ok({"error": "invalid_client", "error_description": "s3greto-app non valido"}, 400))
    with pytest.raises(CredentialsRejected) as caught:
        _send(_transport(wire, extra=OAUTH))
    assert "invalid_client" in str(caught.value)
    assert "s3greto-app" not in str(caught.value) + repr(caught.value.raw)


def test_an_answer_without_a_token_is_an_error():
    with pytest.raises(ProviderError, match="non porta un token"):
        _send(_transport(ScriptedWire(ok({"expires_in": 3600})), extra=OAUTH))


@pytest.mark.parametrize("lifetime", [None, "", "presto"])
def test_a_token_without_a_readable_lifetime_lasts_a_few_minutes(lifetime, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr("time.monotonic", lambda: now[0])
    wire = ScriptedWire(_token("a", expires_in=lifetime), ok({"id": "1"}), _token("b"), ok({"id": "2"}))
    _send(_transport(wire, extra=OAUTH))
    now[0] += 299
    _send(_transport(wire, extra=OAUTH))
    assert wire.calls.count("POST /oauth/token") == 2


def test_a_sign_in_that_is_not_oauth_is_described_by_its_fields():
    """Saphety: utente e password in JSON, il token in ``Data``."""
    wire = ScriptedWire(ok({"IsValid": True, "Data": "tok-9"}), ok({"id": "D1"}))
    _send(_transport(wire, extra={
        "auth_scheme": "oauth2", "token_path": "/api/Account/getToken", "token_auth": "fields",
        "token_format": "json", "token_field": "Data",
        "token_fields": {"Username": "{username}", "Password": "{password}"}}))
    assert wire.body(0) == {"Username": "app-1", "Password": "s3greto-app"}
    assert wire.seen[1].headers["authorization"] == "Bearer tok-9"


def test_who_already_has_a_token_passes_it_as_the_api_key():
    wire = ScriptedWire(ok({"id": "D1"}))
    _send(_transport(wire, username=None, password=None, api_key="tok-mio", extra=OAUTH))
    assert wire.calls == ["POST /invoices"]
    assert wire.seen[0].headers["authorization"] == "Bearer tok-mio"


@pytest.mark.parametrize("extra, fields, said", [
    ({"auth_scheme": "oauth2"}, {}, "token_path"),
    ({**OAUTH, "token_path": "https://altrove.example/token"}, {}, "token_path"),
    (OAUTH, {"username": None}, "client_id"),
    ({"auth_scheme": "token"}, {}, "auth_scheme"),
    ({**OAUTH, "token_auth": "query"}, {}, "token_auth"),
    ({**OAUTH, "token_format": "xml"}, {}, "token_format"),
    ({**OAUTH, "token_fields": {"vendor_api_key": "{vendor_api_key}"}}, {}, "vendor_api_key"),
])
def test_what_is_missing_is_named_before_any_call(extra, fields, said):
    with pytest.raises(ProviderConfigError, match=said):
        _transport(ScriptedWire(), extra=extra, **fields)


# ── dove si fa l'accesso ───────────────────────────────────────────────────


@pytest.mark.parametrize("environment, login, api", [
    ("production", LIVE_LOGIN, LIVE), ("sandbox", TEST_LOGIN, TEST),
])
def test_the_sign_in_follows_the_environment(preset, environment, login, api):
    preset()
    wire = ScriptedWire(_token(), ok({"id": "D1"}))
    _send(_transport(wire, base_url=None, extra={}, environment=environment))
    assert [str(r.url) for r in wire.seen] == [f"{login}/oauth/token", f"{api}/invoices"]


def test_without_a_host_of_its_own_the_sign_in_is_on_the_api(preset):
    preset(auth_url=None, sandbox=_sandbox("public", source=SOURCE, url=TEST))
    wire = ScriptedWire(_token(), ok({"id": "D1"}))
    _send(_transport(wire, base_url=None, extra={}, environment="sandbox"))
    assert wire.seen[0].url.host == "prova.fornitore.example"


def test_an_unpublished_production_sign_in_is_asked_for(preset):
    """L'accesso di prova ha un host suo e quello vero non è pubblicato: le
    credenziali non vanno sull'host dell'API sperando che sia quello."""
    preset(auth_url=None)
    with pytest.raises(ProviderConfigError, match="auth_url"):
        _transport(ScriptedWire(), base_url=None, extra={})
    wire = ScriptedWire(_token(), ok({"id": "D1"}))
    _send(_transport(wire, base_url=None, extra={"auth_url": LIVE_LOGIN}))
    assert wire.seen[0].url.host == "accesso.fornitore.example"


def test_a_test_cannot_sign_in_in_production(preset):
    preset()
    for extra in ({"auth_url": LIVE_LOGIN}, {"sandbox_auth_url": LIVE_LOGIN}, {"auth_url": LIVE}):
        with pytest.raises(SandboxUnavailable):
            _transport(ScriptedWire(), base_url=None, environment="sandbox", extra=extra)


def test_a_private_test_environment_declares_its_sign_in_by_name(preset):
    preset(sandbox=_sandbox("private", source=SOURCE))
    wire = ScriptedWire(_token(), ok({"id": "D1"}))
    _send(_transport(wire, base_url=None, environment="sandbox", sandbox_base_url=TEST,
                     extra={"sandbox_auth_url": TEST_LOGIN}))
    assert [r.url.host for r in wire.seen] == ["accesso-prova.fornitore.example", "prova.fornitore.example"]


def test_the_test_sign_in_stays_out_of_production(preset):
    preset()
    with pytest.raises(ProviderConfigError, match="indirizzo di prova"):
        _transport(ScriptedWire(), base_url=None, extra={"auth_url": TEST_LOGIN})


# ── le intestazioni proprie ────────────────────────────────────────────────


def test_a_header_can_carry_another_credential():
    """ecosio: Basic più ``X-APP-KEY``; Billit: la chiave più ``PartyID``;
    Chorus Pro: il token più l'utenza tecnica in base64."""
    wire = ScriptedWire(ok({"id": "D1"}))
    _send(_transport(wire, company_id="42", extra={
        "auth_scheme": "basic", "app_key": "k-9",
        "headers": {"X-APP-KEY": "{app_key}", "PartyID": "{company_id}", "cpro-account": "{basic}"}}))
    sent = wire.seen[0].headers
    basic = base64.b64encode(b"app-1:s3greto-app").decode()
    assert (sent["x-app-key"], sent["partyid"], sent["cpro-account"]) == ("k-9", "42", basic)
    assert sent["authorization"] == f"Basic {basic}"


def test_a_header_that_wants_a_missing_credential_stops_at_the_start():
    with pytest.raises(ProviderConfigError, match="app_key"):
        _transport(ScriptedWire(), extra={"auth_scheme": "basic", "headers": {"X-APP-KEY": "{app_key}"}})


def test_text_in_braces_that_is_not_a_name_stays_as_it_is():
    wire = ScriptedWire(ok({"id": "D1"}))
    _send(_transport(wire, extra={"auth_scheme": "basic", "headers": {"X-Options": '{"a": 1}'}}))
    assert wire.seen[0].headers["x-options"] == '{"a": 1}'


def test_a_credential_in_a_header_with_a_plain_name_is_masked_too():
    """``cpro-account`` non sembra una chiave e porta una password."""
    basic = base64.b64encode(b"app-1:s3greto-app").decode()
    wire = ScriptedWire(ok({"message": f"account {basic} sconosciuto"}, 400))
    with pytest.raises(ProviderError) as caught:
        _send(_transport(wire, api_key="chiave-api", extra={"headers": {"cpro-account": "{basic}"}}))
    assert basic not in str(caught.value) + repr(caught.value.raw)


def test_the_answer_a_provider_wants_can_be_named():
    wire = ScriptedWire(ok({"id": "D1"}))
    _send(_transport(wire, extra={"auth_scheme": "basic", "headers": {"accept": "application/vnd.x+json"}}))
    assert wire.seen[0].headers.get_list("accept") == ["application/vnd.x+json"]


# ── quale accesso, quando il fornitore non lo dice ─────────────────────────


def _pair(user, password):
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


@pytest.mark.parametrize("given, sent", [
    ({"api_key": "chiave", "username": None, "password": None}, "Bearer chiave"),
    ({"username": "utente", "password": "parola"}, _pair("utente", "parola")),
    ({"api_key": "chiave", "username": "utente", "password": "parola"}, "Bearer chiave"),
])
def test_without_a_scheme_the_credentials_say_which_one(given, sent):
    wire = ScriptedWire(ok({"id": "D1"}))
    _send(_transport(wire, extra={}, **given))
    assert wire.seen[0].headers["authorization"] == sent


@pytest.mark.parametrize("scheme", ["bearer", "apikey"])
def test_a_scheme_that_wants_a_key_does_not_start_without_one(scheme):
    """Prima partiva un ``Bearer`` vuoto, e il fornitore rispondeva 401."""
    with pytest.raises(ProviderConfigError, match="api_key"):
        _transport(ScriptedWire(), extra={"auth_scheme": scheme})


@pytest.mark.parametrize("creds, given, sent", [
    (("api_key",), {"username": "utente", "password": "parola"}, _pair("chiave", "")),
    (("api_key", "password"), {"password": "parola"}, _pair("chiave", "parola")),
    (("username", "password"), {"username": "utente", "password": "parola"}, _pair("utente", "parola")),
])
def test_where_the_key_is_the_user_a_name_typed_beside_it_does_not_take_its_place(preset, creds, given, sent):
    """Invoicetronic: la chiave è il nome utente. Con un altro nome il controllo
    guardava la chiave di prova e al fornitore arrivava un'altra credenziale."""
    preset(creds=creds, extra={"auth_scheme": "basic"})
    wire = ScriptedWire(ok({"id": "D1"}))
    _send(_transport(wire, extra={}, base_url=None, api_key="chiave",
                     **{"username": None, "password": None, **given}))
    assert wire.seen[0].headers["authorization"] == sent


def test_who_writes_its_own_authorization_sends_that_one():
    wire = ScriptedWire(ok({"id": "D1"}))
    _send(_transport(wire, api_key="chiave", extra={"headers": {"authorization": "Token {api_key}"}}))
    assert wire.seen[0].headers.get_list("authorization") == ["Token chiave"]


@pytest.mark.parametrize("given, expected", [
    ({}, {"app_key": "simulator", "password": "simulator", "username": "simulator"}),
    ({"api_key": "chiave"}, {"app_key": "simulator"}),
    ({"username": "utente"}, {"app_key": "simulator"}),
])
def test_the_simulator_fills_only_what_nobody_gave(preset, given, expected):
    """Una credenziale in più cambierebbe la richiesta: il simulatore proverebbe
    un'altra strada."""
    made = preset(creds=("username", "password", "app_key"))
    config = TransportConfig(name="prova", **given)
    assert GenericHubTransport.simulator_credentials(config, made) == expected
