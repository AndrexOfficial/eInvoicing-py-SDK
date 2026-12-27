"""La diagnosi: che cosa farebbe un invio, senza mandarne uno.

``transport.check()`` guarda un trasporto costruito, ``check_provider`` anche
una configurazione che non basta a costruirlo.
"""
import asyncio

import httpx
import pytest

from einvoice.errors import ProviderConfigError
from einvoice.i18n import LOCALES, translate
from einvoice.transport import (
    PROVIDER_PRESETS,
    TransportConfig,
    check_provider,
    get_transport,
    transport_for_provider,
)
from einvoice.transport.diagnosis import ACCESS, SENDING, Diagnosis
from einvoice.transport.presets.model import AccessCheck, ProviderPreset, SandboxCredential, _sandbox
from wire_tools import ScriptedWire, lost, ok

DEMO = ("https://demows.fatturazioneelettronica.aruba.it",
        "https://demoauth.fatturazioneelettronica.aruba.it")
SIGN_IN = ok({"access_token": "t", "refresh_token": "r", "expires_in": 1800})
READ = {"source": "https://docs.example/api", "verified_on": "2026-12-26"}


def _run(coroutine):
    return asyncio.run(coroutine)


def _aruba(*replies, environment="sandbox", **options):
    wire = ScriptedWire(*replies)
    transport = transport_for_provider("aruba", environment=environment, username="u", password="p",
                                       wire=wire, **options)
    return transport, wire


@pytest.fixture
def hub(monkeypatch):
    """Un fornitore della prova, con la chiamata di sola lettura documentata."""
    def build(**facts):
        preset = ProviderPreset(key="prova", name="Prova", countries=("IT",), transport="hub",
                                base_url="https://api.prova.example", **facts)
        monkeypatch.setitem(PROVIDER_PRESETS, "prova", preset)
        return preset
    return build


# ── dove andrebbe un documento ──────────────────────────────────────────────


@pytest.mark.parametrize("environment, sending, hosts", [
    ("sandbox", "test", DEMO),
    ("production", "real", tuple(host.replace("demo", "", 1).replace("//ws", "//ws") for host in DEMO)),
])
def test_it_says_the_environment_the_addresses_and_what_a_send_would_do(environment, sending, hosts):
    transport, wire = _aruba(environment=environment)

    report = _run(transport.check(access=False))

    assert (report.environment, report.sending, report.addresses) == (environment, sending, hosts)
    assert report.access == "not_tried" and report.ready
    assert wire.seen == [], "access=False non apre connessioni"


def test_the_simulator_says_that_nobody_receives_it():
    report = _run(check_provider("aruba", environment="simulator"))

    assert report.sending == "simulated" and report.ready
    assert all(address.endswith(".simulator.invalid") for address in report.addresses)


def test_a_manual_channel_writes_a_file():
    report = _run(check_provider("agenzia_entrate"))

    assert report.sending == "file" and report.addresses == () and report.ready
    assert report.access == "not_tried"


def test_the_mock_channel_has_a_report_too():
    """Il suo ``environment`` è il servizio simulato, non un nome."""
    report = _run(get_transport("mock").check())

    assert (report.environment, report.sending, report.ready) == ("simulator", "simulated", True)
    assert report.sentences("it")


@pytest.mark.parametrize("environment, sending", [("sandbox", "test"), ("production", "real")])
def test_what_somebody_writes_on_the_transport_does_not_change_the_report(environment, sending):
    """Conta l'ambiente che il cancello fa rispettare."""
    transport, _ = _aruba(environment=environment)
    transport.environment = "collaudo"
    report = _run(transport.check(access=False))

    assert (report.environment, report.sending) == (environment, sending)
    assert bool(report.sandbox_notes) is (environment == "sandbox")


def test_what_a_test_does_not_do_comes_with_its_page():
    transport, _ = _aruba()
    in_test = _run(transport.check(access=False))
    live = _run(_aruba(environment="production")[0].check(access=False))

    assert "simulatore SdI" in in_test.sandbox_notes and in_test.sandbox_source.startswith("https://")
    assert live.sandbox_notes == "" and live.sandbox_source == ""


# ── l'accesso, con una chiamata di sola lettura ─────────────────────────────


def test_an_accepted_access_reads_and_never_writes():
    transport, wire = _aruba(SIGN_IN, ok({"username": "u", "accountStatus": {"expired": False}}))

    report = _run(transport.check())

    assert report.access == "accepted" and report.ready
    assert [(r.method, r.url.path) for r in wire.seen] == [("POST", "/auth/signin"), ("GET", "/auth/userInfo")]


@pytest.mark.parametrize("replies, access", [
    ((ok({"error": "invalid_grant"}, 401),), "refused"),
    ((SIGN_IN, ok({"accountStatus": {"expired": True, "expirationDate": "2026-11-30"}})), "refused"),
    ((lost(httpx.ConnectError),), "failed"),
    ((ok("<html>manutenzione</html>", 503),), "failed"),
])
def test_an_access_that_fails_is_in_the_report_not_an_exception(replies, access, monkeypatch):
    from einvoice.transport import _http

    async def no_pause(_seconds):
        return None

    monkeypatch.setattr(_http, "_sleep", no_pause)
    transport, _ = _aruba(*replies)

    report = _run(transport.check())

    assert report.access == access and report.access_error
    assert not report.ready


def test_an_expired_account_says_when_it_expired():
    transport, _ = _aruba(SIGN_IN, ok({"accountStatus": {"expired": True, "expirationDate": "2026-11-30"}}))

    assert "2026-11-30" in _run(transport.check()).access_error


def test_a_hub_uses_the_call_its_preset_documents(hub):
    hub(access_check=AccessCheck(path="/accounts/{company_id}", **READ))
    wire = ScriptedWire(ok({"id": 7}))
    transport = transport_for_provider("prova", environment="production", api_key="k", company_id="7", wire=wire)

    assert _run(transport.check()).access == "accepted"
    [request] = wire.seen
    assert (request.method, str(request.url)) == ("GET", "https://api.prova.example/accounts/7")


def test_without_a_documented_call_nothing_is_tried(hub):
    """Una richiesta a caso potrebbe creare qualcosa: si dice che non si sa."""
    hub()
    wire = ScriptedWire()
    transport = transport_for_provider("prova", environment="production", api_key="k", wire=wire)

    report = _run(transport.check())

    assert report.access == "not_documented" and report.ready
    assert wire.seen == []


# ── una configurazione che non basta ────────────────────────────────────────


def test_missing_credentials_are_named_and_nothing_raises():
    report = _run(check_provider("aruba", environment="sandbox", username="u"))

    assert report.missing == ("password",) and report.sending == "nothing"
    assert report.problem == "", "lo dice già «missing»"
    assert report.addresses == DEMO, "dove sarebbe andato"
    assert not report.ready


def test_a_hub_built_by_hand_says_the_company_is_missing(hub):
    """Il trasporto si costruisce lo stesso, e scriverebbe a un indirizzo senza azienda."""
    hub(credentials=("api_key", "company_id"))
    transport = get_transport("hub", TransportConfig(name="prova", api_key="k", environment="production",
                                                     wire=ScriptedWire()))

    report = _run(transport.check())

    assert report.missing == ("company_id",) and not report.ready


def test_a_test_that_cannot_be_guaranteed_says_why():
    report = _run(check_provider("fattura24", environment="sandbox", api_key="k", base_url="https://x.example"))

    assert report.sending == "nothing" and not report.ready
    assert "non ha un ambiente di prova" in report.problem and "simulator" in report.problem


@pytest.mark.parametrize("variable, value, environment, sending", [
    ("EINVOICE_BLOCK_PRODUCTION", "1", "production", "nothing"),
    ("EINVOICE_ENVIRONMENT", "sandbox", "production", "nothing"),
    ("EINVOICE_ENVIRONMENT", "simulator", "sandbox", "nothing"),
    ("EINVOICE_ENVIRONMENT", "simulator", None, "simulated"),
])
def test_the_switch_of_the_process_is_in_the_report(monkeypatch, variable, value, environment, sending):
    monkeypatch.setenv(variable, value)

    report = _run(check_provider("aruba", environment=environment, username="u", password="p", access=False))

    assert report.sending == sending
    assert (variable in report.problem) is (sending == "nothing")
    assert report.environment == (environment or "simulator")


def test_a_test_credential_that_is_not_one_is_the_problem(hub):
    hub(**_sandbox("credentials", source=READ["source"], credential=SandboxCredential(prefix="test_", **READ)))

    live_key = _run(check_provider("prova", environment="sandbox", api_key="live_1"))
    test_key = _run(check_provider("prova", environment="sandbox", api_key="test_1", access=False))

    assert "test_" in live_key.problem and "live_1" not in live_key.problem
    assert test_key.ready and test_key.sending == "test"


@pytest.mark.parametrize("key, environment", [("non_esiste", None), ("aruba", "prod")])
def test_an_unknown_provider_or_environment_is_a_mistake_of_the_caller(key, environment):
    with pytest.raises(ProviderConfigError):
        _run(check_provider(key, environment=environment))


@pytest.mark.parametrize("key", sorted(PROVIDER_PRESETS))
@pytest.mark.parametrize("environment", ["production", "sandbox", "simulator"])
def test_every_provider_has_a_report_without_a_connection(key, environment):
    """La pagina delle impostazioni la chiede per una riga appena scelta, vuota."""
    report = _run(check_provider(key, environment=environment, access=False))

    assert report.provider == key and report.sending in SENDING and report.access in ACCESS
    assert report.sentences("it") and report.to_dict()["ready"] is report.ready
    if environment != "production" and report.sending != "nothing":
        assert report.sending != "real"


@pytest.mark.parametrize("key", sorted(PROVIDER_PRESETS))
def test_a_trial_of_every_provider_is_ready_at_once(key):
    """Senza un account la prova si fa comunque, e il motivo è scritto."""
    report = _run(check_provider(key, environment="test", access=False))

    assert (report.sending, report.environment, report.ready) == ("simulated", "simulator", True)
    assert report.trial.reason != "documented" and report.missing == () and report.problem == ""
    assert report.sentences("it") == report.trial.sentences("it")
    assert report.to_dict()["trial"]["reason"] == report.trial.reason


def test_a_trial_with_the_provider_tries_the_access_there():
    wire = ScriptedWire(SIGN_IN, ok({"username": "u"}))
    report = _run(check_provider("aruba", environment="test", username="u", password="p", wire=wire))

    assert (report.sending, report.environment, report.access) == ("test", "sandbox", "accepted")
    assert report.trial.reason == "documented" and {r.url.host for r in wire.seen} == {DEMO[1].rpartition("/")[2]}


def test_a_trial_that_contradicts_itself_says_what_is_wrong():
    report = _run(check_provider("aruba", environment="test", username="u", password="p",
                                 sandbox_base_url=PROVIDER_PRESETS["aruba"].base_url))

    assert (report.sending, report.ready) == ("nothing", False) and "produzione" in report.problem
    assert report.problem in report.sentences("it")


# ── il testo ────────────────────────────────────────────────────────────────


def _reports():
    base = {"provider": "x", "name": "Prova", "environment": "sandbox"}
    yield from (Diagnosis(sending=sending, **base) for sending in SENDING)
    yield from (Diagnosis(sending="test", access=access, **base) for access in ACCESS)
    yield Diagnosis(sending="nothing", missing=("api_key", "company_id"), **base)


@pytest.mark.parametrize("locale", LOCALES)
def test_every_answer_has_its_sentence_in_every_language(locale):
    for report in _reports():
        for sentence in report.sentences(locale):
            assert not sentence.startswith("check.") and "{" not in sentence, (locale, sentence)
    missing = Diagnosis("x", "Prova", "sandbox", "nothing", missing=("api_key", "company_id"))
    assert missing.sentences(locale) == [translate("check.missing", locale, credentials="api_key, company_id")]


def test_the_report_never_carries_a_credential():
    report = _run(check_provider("aruba", environment="sandbox", username="chi@pec.example", password="s3greta",
                                 access=False))

    assert "s3greta" not in str(report.to_dict()) and "chi@pec.example" not in str(report.to_dict())
