"""``ProviderAccount``: le credenziali vere e quelle di prova, e dove vanno i documenti."""
import asyncio
import json
import warnings

import pytest

from einvoice.errors import ProductionBlocked, ProviderConfigError, SandboxNotApplied, SandboxUnavailable
from einvoice.transport import PROVIDER_PRESETS, ProviderAccount, transport_for_provider
from test_environment_presets import (  # noqa: F401 - network è una fixture
    ACCOUNT,
    CONNECTED,
    CREDENTIALS,
    DECLARED,
    EXTRA,
    KEYS,
    MAIL,
    UNSPOKEN,
    _allowed_test,
    _exercise,
    _merged,
    network,
)
from wire_tools import ScriptedWire, ok, sale

LIVE = {"username": "vera", "password": "vera"}
TRIAL = {"username": "prova", "password": "prova"}


def _all(key, *parts):
    """Tutte le credenziali che un preset può volere, con gli ``extra`` uniti."""
    more = {name: "x" for name in PROVIDER_PRESETS[key].credentials if name not in (*CREDENTIALS, *EXTRA)}
    return _merged({**CREDENTIALS, "extra": {**more, **EXTRA}}, *parts)


# ── due gruppi di credenziali ───────────────────────────────────────────────


def test_each_environment_uses_its_own_credentials():
    account = ProviderAccount("aruba", credentials=LIVE, test_credentials=TRIAL)
    trial, live = account.transport(), account.transport("production")
    assert (trial.environment, trial.config.username, account.is_live) == ("sandbox", "prova", False)
    assert (live.environment, live.config.username) == ("production", "vera")
    account.environment = "production"
    assert account.is_live and account.transport().environment == "production"


@pytest.mark.parametrize("key", KEYS)
def test_the_live_credentials_never_make_a_trial(network, key):  # noqa: F811
    """Chi ha solo quelle vere prova nel simulatore, qualunque sia il fornitore."""
    account = ProviderAccount(key, credentials=_all(key))
    transport = account.transport()
    assert (transport.environment, account.trial().environment) == ("simulator", "simulator")
    assert not {CREDENTIALS["api_key"], CREDENTIALS["password"]} & {transport.config.api_key, transport.config.password}
    _exercise(transport, PROVIDER_PRESETS[key].renderer)
    assert network.hosts == set()


@pytest.mark.parametrize("key", [k for k in CONNECTED if k not in UNSPOKEN and k not in MAIL])
def test_the_test_credentials_lead_to_the_provider(network, key):  # noqa: F811
    """Con l'indirizzo di prova scritto dove un modulo lo mette: ``base_url``."""
    given = _all(key, _allowed_test(key))
    address = given.pop("sandbox_base_url", None)
    account = ProviderAccount(key, test_credentials={**given, **({"base_url": address} if address else {})})
    transport = account.transport()
    assert (transport.environment, account.trial().reason) == ("sandbox", "documented")
    _exercise(transport, PROVIDER_PRESETS[key].renderer)
    assert network.hosts and network.in_production(key) == []


def test_the_same_credentials_twice_are_refused_where_they_decide():
    """Un indirizzo solo: con quelle vere copiate fra quelle di prova partirebbe una fattura."""
    same = {"api_key": "sk_live_1", "company_id": "1"}
    account = ProviderAccount("pennylane", credentials=same,
                              test_credentials={**same, "confirm_test_credentials": True})
    with pytest.raises(ProviderConfigError, match="sono le stesse"):
        account.transport()
    account.test_credentials["api_key"] = "un'altra"
    assert account.transport().environment == "sandbox"
    # Dove la prova ha un indirizzo suo, le stesse credenziali sono di prova lì.
    assert ProviderAccount("aruba", credentials=LIVE, test_credentials=LIVE).transport().environment == "sandbox"


@pytest.mark.parametrize("company", ["77", 77, " 77 "])
def test_a_second_key_of_the_same_company_is_not_a_test_company(company):
    """Di prova lì è l'azienda: con un'altra chiave la prova creerebbe un documento in quella vera.
    Un modulo la scrive come testo, un file di configurazione come numero."""
    account = ProviderAccount("fattureincloud", credentials={"api_key": "vera", "company_id": 77},
                              test_credentials={"api_key": "altra", "company_id": company,
                                                "confirm_test_credentials": True})
    for ask in (account.transport, account.trial):
        with pytest.raises(ProviderConfigError, match="azienda di prova è quella della produzione"):
            ask()
    account.test_credentials["company_id"] = "78"
    assert account.transport().environment == "sandbox"


@pytest.mark.parametrize(("live", "declared"), [
    ("https://hub.example/api", "https://hub.example/api/"), ("https://hub.example/api", "https://HUB.example/API/v2"),
    ("http://hub.example/api", "https://hub.example/api"), ("https://hub.example/api/v2", "https://hub.example/api")])
@pytest.mark.parametrize("field", ["base_url", "sandbox_base_url"])
def test_the_live_address_declared_as_a_test_is_refused(live, declared, field):
    """Di questi fornitori il pacchetto non conosce la produzione: la dice l'altro gruppo."""
    account = ProviderAccount("zucchetti", credentials={"api_key": "vera", "base_url": live},
                              test_credentials={"api_key": "prova", field: declared})
    for ask in (account.transport, account.trial):
        with pytest.raises(SandboxUnavailable, match="indirizzo di prova è quello della produzione"):
            ask()
    account.test_credentials[field] = "https://prova.hub.example/api"
    assert (account.transport().environment, account.trial().reason) == ("sandbox", "documented")
    account.credentials["base_url"] = "indirizzo non ancora scritto bene"
    assert account.transport().environment == "sandbox"


def test_a_documented_test_address_among_the_live_credentials_does_not_stop_a_trial():
    """Scritto al posto sbagliato, resta un indirizzo di prova."""
    test = PROVIDER_PRESETS["aruba"].sandbox_url
    account = ProviderAccount("aruba", credentials={**LIVE, "base_url": test},
                              test_credentials={**TRIAL, "sandbox_base_url": test})
    assert account.transport().environment == "sandbox"


@pytest.mark.parametrize(("typed", "accepted"), [(True, True), ("true", True), ("on", True), (False, False),
                                                 ("false", False), ("", False), (None, False)])
def test_a_declaration_can_come_from_a_form(typed, accepted):
    account = ProviderAccount("pennylane", test_credentials={"api_key": "x", "confirm_test_credentials": typed})
    assert (account.transport().environment == "sandbox") is accepted


def test_the_address_of_the_preset_in_a_form_is_not_a_declaration():
    """Un modulo può rimandare l'indirizzo predefinito che ha mostrato."""
    for url in (PROVIDER_PRESETS["aruba"].base_url, PROVIDER_PRESETS["aruba"].sandbox_url + "/"):
        account = ProviderAccount("aruba", test_credentials={**TRIAL, "base_url": url})
        assert account.transport().addresses()[0] == PROVIDER_PRESETS["aruba"].sandbox_url


# ── un documento resta dove è nato ──────────────────────────────────────────


def test_the_status_is_asked_where_the_document_left(network):  # noqa: F811
    """La prova di ieri, e il cliente che oggi è in produzione."""
    account = ProviderAccount("aruba", credentials=LIVE)
    transport = account.transport()
    sent = asyncio.run(transport.transmit(*sale(transmitter=transport.transmitter)))
    account.environment = "production"
    found = asyncio.run(account.transport(sent.environment).fetch_status(sent.provider_id))
    assert found.status == "not_delivered" and network.hosts == set()  # senza codice destinatario


def test_the_scenario_is_for_the_trials_only():
    account = ProviderAccount("aruba", credentials=LIVE, test_credentials=TRIAL, scenario="rejected:00404")
    assert (account.transport().environment, account.trial().reason) == ("simulator", "scenario")
    assert account.transport("production").environment == "production"
    assert account.transport("sandbox").environment == "sandbox"


def test_what_a_send_needs_besides_the_credentials():
    seen, wire = [], ScriptedWire(ok({"id": "D1", "status": "sent"}))
    account = ProviderAccount("storecove", test_credentials={"api_key": "x", "company_id": "1",
                                                             "confirm_test_credentials": True})
    transport = account.transport("simulator", on_request=seen.append, timeout=7, extra={"note": "a"})
    assert (transport.config.timeout, transport.config.extra["note"]) == (7, "a")
    live = ProviderAccount("storecove", "production", credentials={"api_key": "x", "company_id": "1"})
    assert live.transport(wire=wire).config.wire is wire
    assert "note" not in account.test_credentials.get("extra", {})


# ── si salva, si rilegge ────────────────────────────────────────────────────


def test_it_goes_to_a_database_and_back():
    account = ProviderAccount("aruba", "production", credentials=LIVE, test_credentials=TRIAL, scenario="late")
    assert ProviderAccount.from_dict(json.loads(json.dumps(account.to_dict()))) == account
    assert "vera" not in repr(account) and "prova" not in repr(account)
    assert ProviderAccount.from_dict({"provider": "aruba"}).environment == "test"


@pytest.mark.parametrize(("provider", "environment", "word"), [
    ("inesistente", "test", "inesistente"), ("aruba", "prova", "prova"), ("aruba", "unknown", "unknown")])
def test_a_wrong_name_is_refused_at_once(provider, environment, word):
    with pytest.raises(ProviderConfigError, match=word):
        ProviderAccount(provider, environment)


def test_the_process_that_blocks_production_blocks_an_account(monkeypatch):
    monkeypatch.setenv("EINVOICE_BLOCK_PRODUCTION", "1")
    account = ProviderAccount("aruba", "production", credentials=LIVE)
    with pytest.raises(ProductionBlocked):
        account.transport()
    assert account.transport("test").environment == "simulator"


def test_who_wants_the_provider_and_nothing_else_says_sandbox():
    with pytest.raises(SandboxUnavailable):
        ProviderAccount("fiscozen", "sandbox").transport()


def test_the_diagnosis_of_an_account():
    account = ProviderAccount("aruba", credentials=LIVE)
    trial = asyncio.run(account.check(access=False))
    assert (trial.sending, trial.trial.reason, trial.ready) == ("simulated", "credentials", True)
    live = asyncio.run(account.check("production", access=False))
    assert (live.sending, live.missing, live.trial) == ("real", (), None)
    assert asyncio.run(ProviderAccount("aruba", "production").check(access=False)).missing == ("username", "password")


# ── dal vecchio interruttore ────────────────────────────────────────────────


@pytest.mark.parametrize("sandbox", [True, False])
@pytest.mark.parametrize("key", KEYS)
def test_who_had_the_switch_sends_where_it_sent(network, key, sandbox):  # noqa: F811
    """Il confronto è con il trasporto di allora, costruito con le stesse credenziali."""
    given = _all(key, {"base_url": ACCOUNT} if PROVIDER_PRESETS[key].needs_base_url else {})
    with warnings.catch_warnings(record=True) as said:
        warnings.simplefilter("always")
        account = ProviderAccount.from_switch(key, given, sandbox=sandbox)
    assert said == [], "leggere una configurazione non è mandare un documento"
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SandboxNotApplied)
        try:
            before = transport_for_provider(key, sandbox=sandbox, **given)
        except ProviderConfigError:
            before = None
    if account is None:
        assert sandbox and before.environment == "unknown"
        return
    if before is None or not before.opens_connections:
        return
    if account.is_live:
        assert not sandbox or before.environment in ("production", "prod")
        if key not in UNSPOKEN and not (PROVIDER_PRESETS[key].sandbox_auth_url and not PROVIDER_PRESETS[key].auth_url):
            assert account.transport().addresses() == before.addresses()
    else:
        assert before.environment in ("sandbox", "test")
        # Chi il pacchetto non sa ancora parlare riceveva richieste indovinate.
        assert account.transport().environment == ("simulator" if key in UNSPOKEN else "sandbox")


def test_the_switch_of_an_account_with_a_declared_test():
    account = ProviderAccount.from_switch("zucchetti", {
        "api_key": "x", "company_id": "1", "base_url": ACCOUNT, "sandbox_base_url": DECLARED}, sandbox=True)
    assert (account.is_live, account.credentials) == (False, {"base_url": ACCOUNT})
    assert account.transport().addresses() == (DECLARED,)


@pytest.mark.parametrize("unticked", ["false", "off", "0", "", False, None])
def test_a_box_left_empty_does_not_make_a_trial_of_the_past(unticked):
    """Un modulo manda anche la spunta che non c'è: con quella i documenti erano veri."""
    given = {"api_key": "x", "company_id": "1", "confirm_test_credentials": unticked}
    account = ProviderAccount.from_switch("fattureincloud", given, sandbox=True)
    assert account.is_live and account.test_credentials == {}
    given["confirm_test_credentials"] = "true"
    assert not ProviderAccount.from_switch("fattureincloud", given, sandbox=True).is_live


def test_a_switch_nobody_can_read_is_left_to_a_person():
    given = {"api_key": "x", "company_id": "1", "base_url": "https://gestionale.example/api"}
    assert ProviderAccount.from_switch("zucchetti", given, sandbox=True) is None
    assert ProviderAccount.from_switch("zucchetti", given, sandbox=False).is_live


def test_an_account_never_finished_is_a_trial_unless_its_address_is_its_own():
    """Senza la chiave non è mai partito niente. L'indirizzo scritto a mano però passerebbe fra
    quelli di prova, e potrebbe essere quello vero."""
    unfinished = ProviderAccount.from_switch("zucchetti", {"company_id": "1"}, sandbox=True)
    assert (unfinished.is_live, unfinished.test_credentials) == (False, {"company_id": "1"})
    given = {"company_id": "1", "base_url": "https://gestionale.example/api"}
    assert ProviderAccount.from_switch("zucchetti", given, sandbox=True) is None


@pytest.mark.parametrize("name", ["environment", "sandbox", "scenario", "wire", "on_request", "access"])
def test_a_choice_written_among_the_credentials_is_refused_by_name(name):
    """Prendeva il posto di quella dell'account, o fermava tutto con un ``TypeError``."""
    given = {"username": "u", "password": "p", name: "sandbox"}
    for account in (ProviderAccount("aruba", environment="production", credentials=given),
                    ProviderAccount("aruba", test_credentials=given)):
        for asked in (account.transport, account.trial if not account.is_live else account.transport):
            with pytest.raises(ProviderConfigError, match=f"Aruba.*{name}"):
                asked()
        with pytest.raises(ProviderConfigError, match=name):
            asyncio.run(account.check(access=False))
    with pytest.raises(ProviderConfigError, match=name):
        ProviderAccount.from_switch("aruba", given, sandbox=True)
