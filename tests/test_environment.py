"""La scelta dell'ambiente: produzione solo se chiesta, e mai dove il processo
la vieta. Qui il nome; che il collegamento ci vada davvero lo dicono
``test_environment_gate.py`` e ``test_environment_presets.py``."""
import pickle

import pytest

from einvoice.errors import EInvoiceError, ProductionBlocked, ProviderConfigError, SandboxUnavailable
from einvoice.transport import (
    Environment,
    TransportConfig,
    get_transport,
    resolve_environment,
    transport_for_provider,
)
from einvoice.transport.environment import (
    BLOCK_PRODUCTION_VARIABLE,
    ENVIRONMENT_VARIABLE,
    production_block_reason,
)

PRODUCTION, SANDBOX, SIMULATOR = Environment.PRODUCTION, Environment.SANDBOX, Environment.SIMULATOR


@pytest.fixture(autouse=True)
def _clean_process(monkeypatch):
    monkeypatch.delenv(ENVIRONMENT_VARIABLE, raising=False)
    monkeypatch.delenv(BLOCK_PRODUCTION_VARIABLE, raising=False)


# ── il nome ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("asked, sandbox, expected", [
    (None, None, SANDBOX),              # niente di chiesto: una prova
    (None, True, SANDBOX),
    (None, False, PRODUCTION),          # l'interruttore delle versioni precedenti
    (None, 0, PRODUCTION),              # lo stesso False, da una colonna del database
    ("production", None, PRODUCTION),
    ("production", False, PRODUCTION),
    ("sandbox", None, SANDBOX),
    ("sandbox", True, SANDBOX),
    ("simulator", None, SIMULATOR),
    ("simulator", True, SIMULATOR),
    (" Production ", None, PRODUCTION),
    (SIMULATOR, None, SIMULATOR),
])
def test_the_environment_is_the_one_asked_for(asked, sandbox, expected):
    assert resolve_environment(asked, sandbox) is expected


@pytest.mark.parametrize("sandbox", [None, "", "false", "0", [], "no"])
def test_a_field_left_empty_never_turns_production_on(sandbox):
    """Un campo non compilato o una stringa di un modulo non sono una richiesta."""
    assert resolve_environment(None, sandbox) is SANDBOX


@pytest.mark.parametrize("asked, sandbox", [
    ("production", True), ("sandbox", False), ("simulator", False),
])
def test_two_answers_that_disagree_are_refused(asked, sandbox):
    with pytest.raises(ProviderConfigError, match="contraddicono"):
        resolve_environment(asked, sandbox)


@pytest.mark.parametrize("name", ["prod", "live", "staging", "", "sandbox;production", "tests"])
def test_a_name_that_is_not_an_environment_is_refused(name):
    with pytest.raises(ProviderConfigError, match="production, sandbox, simulator, test"):
        resolve_environment(name)


@pytest.mark.parametrize("name", ["test", " TEST "])
def test_a_trial_is_decided_together_with_the_provider(name):
    """``test`` non è un ambiente: senza sapere con chi, nessuno può dire dove si prova."""
    with pytest.raises(ProviderConfigError, match="trial_for"):
        resolve_environment(name)


def test_an_environment_reads_and_compares_like_its_name():
    assert SANDBOX == "sandbox" and str(PRODUCTION) == "production" and f"{SIMULATOR}" == "simulator"


# ── l'interruttore del processo ────────────────────────────────────────────


@pytest.mark.parametrize("ceiling", ["sandbox", "simulator", " SANDBOX "])
def test_the_process_switch_stops_production(monkeypatch, ceiling):
    monkeypatch.setenv(ENVIRONMENT_VARIABLE, ceiling)
    for asked in ({"environment": "production"}, {"sandbox": False}):
        with pytest.raises(ProductionBlocked, match=ENVIRONMENT_VARIABLE):
            resolve_environment(**asked)


@pytest.mark.parametrize("value", ["1", "true", "yes", "on", "si", "ture"])
def test_block_production_stops_it_whatever_the_value_looks_like(monkeypatch, value):
    """Un refuso in ``true`` non deve riaprire la produzione su uno staging."""
    monkeypatch.setenv(BLOCK_PRODUCTION_VARIABLE, value)
    with pytest.raises(ProductionBlocked, match=BLOCK_PRODUCTION_VARIABLE):
        resolve_environment("production")
    assert resolve_environment("sandbox") is SANDBOX


@pytest.mark.parametrize("value", ["", "0", "false", "No", "OFF"])
def test_block_production_can_be_switched_off(monkeypatch, value):
    monkeypatch.setenv(BLOCK_PRODUCTION_VARIABLE, value)
    assert production_block_reason() is None
    assert resolve_environment("production") is PRODUCTION


def test_the_process_switch_never_turns_production_on(monkeypatch):
    monkeypatch.setenv(ENVIRONMENT_VARIABLE, "production")
    assert resolve_environment() is SANDBOX
    assert resolve_environment(None, True) is SANDBOX
    monkeypatch.setenv(BLOCK_PRODUCTION_VARIABLE, "1")
    with pytest.raises(ProductionBlocked):
        resolve_environment("production")


def test_a_process_kept_on_the_simulator_turns_every_test_into_a_simulation(monkeypatch):
    """La CI: ``sandbox=True`` del codice sotto prova diventa il simulatore;
    chiedere per nome la prova del fornitore è un errore che si vede."""
    monkeypatch.setenv(ENVIRONMENT_VARIABLE, "simulator")
    assert resolve_environment() is SIMULATOR
    assert resolve_environment(None, True) is SIMULATOR
    with pytest.raises(SandboxUnavailable, match="simulator"):
        resolve_environment("sandbox")


@pytest.mark.parametrize("asked", [None, "production", "sandbox", "simulator"])
def test_a_typo_in_the_process_switch_stops_everything(monkeypatch, asked):
    """``EINVOICE_ENVIRONMENT=stagin`` ignorato vorrebbe dire produzione aperta."""
    monkeypatch.setenv(ENVIRONMENT_VARIABLE, "stagin")
    with pytest.raises(ProviderConfigError, match="stagin"):
        resolve_environment(asked)


def test_the_switch_is_read_by_every_way_of_building_a_transport(monkeypatch):
    monkeypatch.setenv(BLOCK_PRODUCTION_VARIABLE, "1")
    with pytest.raises(ProductionBlocked):
        transport_for_provider("aruba", username="u", password="p", environment="production")
    with pytest.raises(ProductionBlocked):
        get_transport("aruba", TransportConfig(name="aruba", username="u", password="p", sandbox=False))
    with pytest.raises(ProductionBlocked):
        get_transport("file", TransportConfig(name="file", environment=PRODUCTION))
    assert transport_for_provider("aruba", username="u", password="p").environment == "sandbox"


# ── gli errori ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("error", [
    SandboxUnavailable("perché", provider="fattura24", sandbox_status="none", source="https://x.example/"),
    ProductionBlocked("perché"),
])
def test_the_refusals_are_configuration_errors_and_survive_a_queue(error):
    """Chi intercetta ``ProviderConfigError`` continua a farlo; un worker li
    passa da un processo all'altro senza perdere i dati."""
    assert isinstance(error, ProviderConfigError) and isinstance(error, EInvoiceError)
    copy = pickle.loads(pickle.dumps(error))
    assert type(copy) is type(error) and str(copy) == "perché" and copy.__dict__ == error.__dict__
