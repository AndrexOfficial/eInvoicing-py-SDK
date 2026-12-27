"""``environment="test"``: una prova con qualunque fornitore, mai un documento vero.

La rete è quella intercettata di ``test_environment_presets``: annota ogni tentativo
di uscire e non fa uscire nessuno.
"""
import asyncio
import json
import re
from contextlib import suppress
from dataclasses import replace

import pytest

from einvoice.errors import EInvoiceError, ProviderConfigError
from einvoice.i18n import LOCALES
from einvoice.onboarding import trial_credential_fields
from einvoice.simulator import simulated_wire
from einvoice.transport import (
    PROVIDER_PRESETS,
    TEST,
    TRIAL_REASONS,
    Environment,
    TransportConfig,
    get_transport,
    transport_for_provider,
    trial_for,
)
from einvoice.transport.registry import transport_class
from einvoice.transport.trial import is_simulated
from test_environment_presets import (  # noqa: F401 - network è una fixture
    ACCOUNT,
    CONNECTED,
    CREDENTIALS,
    DECLARED,
    EXTRA,
    KEYS,
    SPOKEN,
    UNSPOKEN,
    _allowed_test,
    _exercise,
    _merged,
    _ways,
    network,
)
from wire_tools import ScriptedWire, ok, sale

BY_HAND = [k for k in KEYS if k not in CONNECTED]


def _more(key):
    """Le credenziali che un preset ha di suo (il paese, la chiave del partner)."""
    return {name: "x" for name in PROVIDER_PRESETS[key].credentials if name not in (*CREDENTIALS, *EXTRA)}


def _given(key, *parts):
    return _merged({**CREDENTIALS, "extra": {**_more(key), **EXTRA}}, *parts)


# ── senza niente ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("key", KEYS)
def test_a_trial_needs_nothing_and_leaves_the_machine_nowhere(network, key):  # noqa: F811
    """Un fornitore appena scelto, senza un account: si prova lo stesso."""
    transport = transport_for_provider(key, environment="test")
    _exercise(transport, PROVIDER_PRESETS[key].renderer)
    assert (transport.environment, network.hosts) == ("simulator", set())
    assert transport.trial.simulated and transport.trial.reason in TRIAL_REASONS
    assert transport.trial == trial_for(key)


@pytest.mark.parametrize(("key", "reason", "missing"), [
    ("aruba", "credentials", ("username", "password")), ("fiscozen", "unknown", ()), ("fattura24", "adapter", ()),
    ("agenzia_entrate", "by_hand", ()), ("sdi_pec", "none", ()), ("infocert", "credentials", ("api_key",)),
    ("sdicoop", "address", ())])
def test_it_says_why_the_trial_is_simulated(key, reason, missing):
    trial = trial_for(key)
    assert (trial.reason, trial.missing, trial.environment) == (reason, missing, Environment.SIMULATOR)
    assert trial.name == PROVIDER_PRESETS[key].name


# ── con le credenziali ──────────────────────────────────────────────────────


@pytest.mark.parametrize("key", KEYS)
def test_a_trial_never_reaches_production(network, key):  # noqa: F811
    """Con le credenziali vere e in tutti i modi di puntarla alla produzione."""
    for way, pointed in _ways(key).items():
        for opened in ({}, _allowed_test(key) if key in CONNECTED else {}):
            with suppress(ProviderConfigError):
                transport = transport_for_provider(key, environment="test", **_given(key, opened, pointed))
                assert transport.environment in ("sandbox", "simulator"), way
                _exercise(transport, PROVIDER_PRESETS[key].renderer)
            assert network.in_production(key) == [], way


@pytest.mark.parametrize("key", SPOKEN)
def test_what_the_provider_wants_leads_to_its_own_environment(network, key):  # noqa: F811
    """Chi ha dato tutto prova dal fornitore, non nel simulatore: è l'altra metà di
    «non esce niente»."""
    given = _given(key, _allowed_test(key))
    if PROVIDER_PRESETS[key].transport == "pec":
        return
    transport = transport_for_provider(key, environment="test", **given)
    assert (transport.environment, transport.trial.reason) == ("sandbox", "documented")
    _exercise(transport, PROVIDER_PRESETS[key].renderer)
    assert network.hosts and network.in_production(key) == []


@pytest.mark.parametrize("key", KEYS)
def test_the_answer_without_building_is_the_one_of_the_transport(key):
    """``trial_for`` è ciò che uno schermo mostra prima di salvare."""
    for opened in ({}, _allowed_test(key) if key in CONNECTED else {}):
        for given in (dict(opened), _given(key, opened)):
            try:
                built = transport_for_provider(key, environment=TEST, **given)
            except ProviderConfigError:
                continue
            assert built.trial == trial_for(key, **given)
            assert built.environment == built.trial.environment


def test_the_three_ways_a_provider_marks_a_test():
    """Un prefisso, una dichiarazione, un indirizzo consegnato."""
    assert trial_for("invoicetronic", api_key="ik_live_1").reason == "live_credentials"
    assert trial_for("invoicetronic", api_key="ik_test_1").reason == "documented"
    pennylane = {"api_key": "x"}
    assert trial_for("pennylane", **pennylane).reason == "confirmation"
    assert trial_for("pennylane", confirm_test_credentials=True, **pennylane).reason == "documented"
    assert trial_for("zucchetti", api_key="x", company_id="1").reason == "address"
    assert trial_for("zucchetti", api_key="x", company_id="1", sandbox_base_url=DECLARED).reason == "documented"


def test_a_live_key_stays_a_live_key_at_a_test_address():
    """L'indirizzo dichiarato non rende di prova una chiave che dice di essere vera."""
    given = {"api_key": "ik_live_1", "sandbox_base_url": DECLARED}
    trial = trial_for("invoicetronic", **given)
    assert (trial.environment, trial.reason, trial.missing) == ("simulator", "live_credentials", ("api_key",))
    assert transport_for_provider("invoicetronic", environment="test", **given).environment == "simulator"


@pytest.mark.parametrize("key", [k for k in SPOKEN if PROVIDER_PRESETS[k].sandbox_url
                                 and PROVIDER_PRESETS[k].transport not in ("pec", "ksef", "verifactu")])
def test_the_address_of_the_live_account_does_not_stop_a_trial(network, key):  # noqa: F811
    """Chi tiene l'indirizzo del proprio account insieme alle credenziali non lo deve togliere."""
    preset = PROVIDER_PRESETS[key]
    given = _given(key, _allowed_test(key))
    if given.get("sandbox_base_url"):
        pytest.skip("la prova sta a un indirizzo dichiarato da chi chiama")
    for own in ("https://gestionale.example/api", preset.base_url):
        transport = transport_for_provider(key, environment="test", **{**given, "base_url": own})
        assert (transport.environment, transport.trial.reason) == ("sandbox", "documented")
        _exercise(transport, preset.renderer)
    assert network.hosts and "gestionale.example" not in network.hosts
    assert network.in_production(key) == []


def test_fatture_in_cloud_asks_to_declare_the_company():
    trial = trial_for("fattureincloud", api_key="x", company_id="1")
    assert (trial.reason, trial.confirms) == ("confirmation", "confirm_test_account")
    assert "confirm_test_credentials" not in " ".join(trial.sentences())


# ── le contraddizioni si rifiutano ──────────────────────────────────────────


@pytest.mark.parametrize("key", [k for k in SPOKEN if PROVIDER_PRESETS[k].base_url and k != "sdi_pec"
                                 and PROVIDER_PRESETS[k].sandbox_status != "credentials"])
def test_production_declared_as_a_test_is_refused(key):
    with pytest.raises(ProviderConfigError):
        transport_for_provider(key, environment="test",
                               **_given(key, {"sandbox_base_url": PROVIDER_PRESETS[key].base_url}))


def test_an_argument_nobody_knows_is_refused():
    with pytest.raises(ProviderConfigError, match="segreto_client"):
        trial_for("aruba", segreto_client="x")
    with pytest.raises(ProviderConfigError, match="inesistente"):
        trial_for("inesistente")


# ── lo scenario, il filo e il processo ──────────────────────────────────────


def test_a_scenario_wants_the_simulator():
    given = {"username": "u", "password": "p"}
    assert trial_for("aruba", **given).environment == "sandbox"
    assert trial_for("aruba", scenario="auto", **given).environment == "sandbox"
    trial = trial_for("aruba", scenario="rejected:00404", **given)
    assert (trial.environment, trial.reason) == ("simulator", "scenario")
    transport = transport_for_provider("aruba", environment="test", scenario="rejected:00404", **given)
    sent = asyncio.run(transport.transmit(*sale(transmitter=transport.transmitter)))
    assert asyncio.run(transport.fetch_status(sent.provider_id)).status == "rejected"


def test_a_real_wire_is_not_used_by_a_simulated_trial():
    """Il filo di chi chiama porta fuori: nel simulatore non serve, e non è un errore."""
    wire = ScriptedWire()
    transport = transport_for_provider("aruba", environment="test", wire=wire)
    asyncio.run(transport.transmit(*sale(transmitter=transport.transmitter)))
    assert wire.seen == [] and transport.environment == "simulator"


def test_a_simulated_wire_is_the_provider_of_the_trial():
    wire = simulated_wire("aruba", scenario="delivered")
    transport = transport_for_provider("aruba", environment="test", wire=wire, username="u", password="p")
    asyncio.run(transport.transmit(*sale(transmitter=transport.transmitter)))
    assert len(wire.documents) == 1 and transport.trial.reason == "simulated"


@pytest.mark.parametrize("key", ["aruba", "ksef", "storecove"])
def test_the_process_can_keep_every_trial_at_home(monkeypatch, key):
    given = _given(key, _allowed_test(key))
    assert trial_for(key, **given).environment == "sandbox"
    monkeypatch.setenv("EINVOICE_ENVIRONMENT", "simulator")
    assert (trial_for(key, **given).reason, trial_for(key, **given).environment) == ("process", "simulator")


@pytest.mark.parametrize("variable, value", [("EINVOICE_BLOCK_PRODUCTION", "1"), ("EINVOICE_ENVIRONMENT", "sandbox"),
                                             ("EINVOICE_ENVIRONMENT", "test")])
def test_a_process_without_production_still_makes_trials(monkeypatch, variable, value):
    monkeypatch.setenv(variable, value)
    assert transport_for_provider("aruba", environment="test", username="u", password="p").environment == "sandbox"
    assert transport_for_provider("fiscozen", environment="test").environment == "simulator"
    with pytest.raises(EInvoiceError):
        transport_for_provider("aruba", environment="production", username="u", password="p")


def test_a_configuration_can_ask_for_it_too():
    """Con ``get_transport`` e con il ``config`` di un preset, come con ``transport_for_provider``."""
    config = TransportConfig(name="aruba", environment="test")
    transport = get_transport("aruba", config)
    assert (transport.environment, transport.trial.reason) == ("simulator", "credentials")
    assert config.environment == "test", "la configurazione di chi chiama resta com'era"
    prepared = PROVIDER_PRESETS["aruba"].config(environment="test", username="u", password="p")
    assert prepared.environment == "sandbox"
    assert get_transport("mock", TransportConfig(name="mock", environment="test")).trial.reason == "simulated"
    assert transport_for_provider("aruba", environment="simulator").trial is None


# ── come si legge ───────────────────────────────────────────────────────────


@pytest.mark.parametrize("locale", LOCALES)
def test_every_reason_has_its_sentence(locale):
    trial = trial_for("aruba")
    for reason in TRIAL_REASONS:
        said = replace(trial, reason=reason).sentences(locale)
        assert 1 <= len(said) <= 2 and not re.search(r"[{}]|trial\.|check\.|credential\.", " ".join(said)), reason
        assert (len(said) == 2) is (reason not in ("documented", "simulated"))


def test_the_sentence_names_the_provider_and_what_is_missing():
    where, why = trial_for("aruba").sentences("it")
    assert "Aruba" in where + why and "Username, Password" in why


def test_the_missing_credentials_have_the_names_of_the_form():
    """Chi legge la frase ha davanti i campi del modulo, non i nomi del codice."""
    trial = trial_for("fattureincloud")
    assert trial.missing == ("api_key", "company_id")
    said = trial.sentences("it")[1]
    labels = [field["label"] for field in trial_credential_fields(PROVIDER_PRESETS["fattureincloud"], "it")]
    assert labels[0] in said and labels[1] in said and "api_key" not in said and "company_id" not in said


def test_it_goes_in_json():
    said = json.loads(json.dumps(trial_for("aruba").to_dict()))
    assert said["environment"] == "simulator" and said["missing"] == ["username", "password"]
    assert said["source"].startswith("https://")


# ── uno stato non attraversa gli ambienti ───────────────────────────────────


@pytest.mark.parametrize("key", [k for k in KEYS if k not in UNSPOKEN])
def test_a_simulated_document_is_never_asked_to_the_real_provider(network, key):  # noqa: F811
    """Un documento provato ieri, e il cliente che oggi è in produzione."""
    trial = transport_for_provider(key, environment="simulator")
    renderer = PROVIDER_PRESETS[key].renderer
    rendered, invoice = sale(transmitter=trial.transmitter)
    try:
        sent = asyncio.run(trial.transmit(replace(rendered, standard=renderer), invoice))
    except EInvoiceError:
        pytest.skip("questo documento il fornitore non lo prende")
    if not is_simulated(sent.provider_id):
        return  # ha la forma di uno vero, e lo dice il documento salvato
    preset = PROVIDER_PRESETS[key]
    told = {"extra": {"auth_url": ACCOUNT}} if preset.sandbox_auth_url and not preset.auth_url else {}
    live = transport_for_provider(key, environment="production", **_given(
        key, told, {"base_url": ACCOUNT} if preset.needs_base_url else {}))
    status = asyncio.run(live.fetch_status(sent.provider_id))
    assert (status.status, status.environment, status.real) == ("unknown", "simulator", False)
    assert network.hosts == set()


def test_only_what_is_surely_simulated_is_stopped():
    assert is_simulated("SIM-mk1~0~5~x") and is_simulated("mk1~0")
    assert not any(is_simulated(real) for real in (None, "", "IT01234567897_00001.xml", "MK1~0", "123456789", 7))


@pytest.mark.parametrize(("environment", "real"), [("production", True), ("sandbox", False), ("simulator", False)])
def test_a_result_says_if_it_is_a_real_document(environment, real):
    wire = None if environment == "simulator" else ScriptedWire()
    transport = transport_for_provider("aruba", environment=environment, username="u", password="p", wire=wire)
    if wire is not None:
        wire.replies += [ok({"access_token": "t", "refresh_token": "r", "expires_in": 1800}),
                         ok({"errorCode": "0000", "uploadFileName": "IT01234567897_00001.xml.p7m"})]
    sent = asyncio.run(transport.transmit(*sale(transmitter=transport.transmitter)))
    assert (sent.environment, sent.real) == (environment, real)


def test_where_nobody_knows_a_result_does_not_pretend():
    """Il vecchio interruttore con un indirizzo di chi chiama: può essere vero."""
    transport = get_transport("hub", TransportConfig(name="hub", base_url=ACCOUNT, api_key="x", sandbox=True,
                                                     wire=ScriptedWire(ok({"id": "D1", "status": "sent"}))))
    sent = asyncio.run(transport.transmit(*sale()))
    assert (transport.environment, sent.environment, sent.real) == ("unknown", None, None)


def test_a_class_without_a_preset_can_be_tried_too():
    """Un trasporto usato per nome: la prova porta quello, o la scheda che il trasporto ha."""
    for name, provider in (("peppol", "mio-gateway"), ("hub", "mio-gateway"), ("zucchetti", "zucchetti")):
        transport = transport_class(name)(TransportConfig(name="mio-gateway", environment="test"))
        assert (transport.environment, transport.trial.provider) == ("simulator", provider)
