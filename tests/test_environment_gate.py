"""Le regole degli ambienti, per ogni stato della prova e per ogni adattatore.

Valgono per chi dice l'ambiente per nome. Chi scrive solo ``sandbox=`` ritrova la
0.12 (:mod:`einvoice.transport._legacy`): la prova è in ``test_upgrade_from_0_12.py``.

Il fornitore è inventato, l'adattatore è quello vero: così ogni regola si prova
su ognuno, qualunque cosa dicano oggi i dati dei preset (quelli li prova
``test_environment_presets.py``). Il filo risponde a tutti e ricorda chi è stato
chiamato.
"""
import asyncio
import base64
import warnings
from dataclasses import dataclass, field

import httpx
import pytest

from einvoice.errors import (
    ProductionBlocked,
    ProviderConfigError,
    SandboxNotApplied,
    SandboxUnavailable,
)
from einvoice.transport import (
    PROVIDER_PRESETS,
    SubmissionResult,
    Transport,
    TransportConfig,
    TransportStatus,
    get_transport,
    transport_for_provider,
)
from einvoice.transport.ksef import KSEF_API_URLS
from einvoice.transport.presets.model import ProviderPreset, SandboxCredential, _sandbox
from einvoice.transport.verifactu import ENDPOINTS, VerifactuTransport
from wire_tools import ScriptedWire, ok, sale

LIVE, TEST = "https://api.prova.example/v1", "https://test.prova.example/v1"
DECLARED = "https://collaudo.cliente.example/api"
#: La produzione di un fornitore che dà un host a ogni cliente.
ACCOUNT = "https://gw.cliente.example/api"
SOURCE = "https://docs.prova.example/sandbox"
READ = {"source": SOURCE, "verified_on": "2026-12-26"}
KEY = "chiave-vera-9999"


@dataclass(frozen=True)
class Adapter:
    name: str
    live: str = LIVE
    test: str | None = TEST
    credentials: dict = field(default_factory=lambda: {"api_key": KEY})


ADAPTERS = {a.name: a for a in (
    Adapter("hub"), Adapter("peppol"), Adapter("zucchetti"),
    Adapter("aruba", "https://ws.fatturazioneelettronica.aruba.it",
            "https://demows.fatturazioneelettronica.aruba.it", {"username": "u", "password": KEY}),
    Adapter("fattureincloud", "https://api-v2.fattureincloud.it", None, {"api_key": KEY, "company_id": "7"}),
    Adapter("ksef", KSEF_API_URLS["prod"], KSEF_API_URLS["test"], {"api_key": KEY, "company_id": "5265877635"}),
    Adapter("verifactu", ENDPOINTS["production"], ENDPOINTS["test"], {"password": KEY}),
    Adapter("sdicoop", "https://servizi.fatturapa.it/ricevi_file", None,
            {"extra": {"client_cert": "c.pem", "client_key": "k.pem"}}),
)}
#: Chi ha un indirizzo di prova suo, noto in anticipo.
WITH_TEST_HOST = sorted(name for name, a in ADAPTERS.items() if a.test)
ALL = sorted(ADAPTERS)
WAYS = ["key", "hand"]


class Answers(ScriptedWire):
    """Risponde a chiunque, e ricorda chi."""

    def __init__(self):
        super().__init__(routes={"GET ": ok(), "POST ": ok()})

    @property
    def hosts(self):
        return {r.url.host for r in self.seen}


@pytest.fixture
def build(monkeypatch):
    """Costruisce ``prova`` su un adattatore, con lo stato di prova dato: per
    chiave come i prodotti nuovi, a mano come quelli di prima."""
    def make(adapter, way, facts=None, *, wire=None, extra=None, **asked):
        chosen = ADAPTERS[adapter]
        monkeypatch.setitem(PROVIDER_PRESETS, "prova", ProviderPreset(
            key="prova", name="Prova Srl", countries=("IT",), transport=adapter, base_url=chosen.live,
            credentials=(), **(facts or {})))
        given = {**chosen.credentials, **asked}
        given["extra"] = {**chosen.credentials.get("extra", {}), **(extra or {})}
        wire = wire if wire is not None else Answers()
        if way == "key":
            return transport_for_provider("prova", wire=wire, **given)
        return get_transport(adapter, TransportConfig(name="prova", wire=wire, **given))
    return make


def _public(adapter):
    return _sandbox("public", url=ADAPTERS[adapter].test, **READ)


def _by_key(prefix="test_", live_prefix=""):
    return _sandbox("credentials", **READ, credential=SandboxCredential(
        credential="password" if prefix == "pw_" else "api_key", prefix=prefix, live_prefix=live_prefix, **READ))


def _knock(transport, *urls):
    """Quali di questi indirizzi lascia chiamare."""
    async def run():
        passed = []
        async with transport.wire.http(timeout=1.0) as client:
            for url in urls:
                try:
                    await client.request("GET", url, headers={})
                except SandboxUnavailable:
                    continue
                passed.append(url)
        return passed
    return asyncio.run(run())


# ── la produzione, solo se chiesta ──────────────────────────────────────────


@pytest.mark.parametrize("way", WAYS)
@pytest.mark.parametrize("adapter", ALL)
def test_production_is_reached_when_asked(build, adapter, way):
    live = ADAPTERS[adapter].live
    transport = build(adapter, way, base_url=live, environment="production")

    assert transport.environment == "production"
    assert transport.addresses()[0] == live
    assert _knock(transport, live + "/x") == [live + "/x"]


@pytest.mark.parametrize("way", WAYS)
@pytest.mark.parametrize("adapter", ALL)
@pytest.mark.parametrize("typed", ["hub.example.it/api", "https://", "https://utente:segreta@hub.example.it/api",
                                   "utente:segreta@hub.example.it", "https:\\\\utente:segreta@hub.example.it"])
def test_an_address_written_halfway_is_refused_at_once_and_without_its_password(build, adapter, way, typed):
    """Accettato, faceva fallire ogni invio uno alla volta, e ogni errore ripeteva la password."""
    with pytest.raises(ProviderConfigError, match="per intero") as error:
        build(adapter, way, base_url=typed, environment="production")
    assert "segreta" not in str(error.value) and "utente:" not in str(error.value)


def test_a_credential_in_clear_text_is_refused_at_once(build):
    with pytest.raises(ProviderConfigError, match="TLS"):
        build("hub", "key", base_url="http://hub.example.it", environment="production")
    own = build("hub", "key", base_url="http://127.0.0.1:8080", environment="production")
    assert own.addresses() == ("http://127.0.0.1:8080",)


@pytest.mark.parametrize("way", WAYS)
@pytest.mark.parametrize("adapter", ALL)
def test_a_test_stops_where_there_is_none(build, adapter, way):
    with pytest.raises(SandboxUnavailable):
        build(adapter, way, _sandbox("none", **READ), environment="sandbox")


#: Come dicono «produzione» i due adattatori che nella 0.12 avevano parole loro.
FORMER_WORDS = {"ksef": "prod", "sdicoop": "unknown"}


@pytest.mark.parametrize("way", WAYS)
@pytest.mark.parametrize("adapter", ALL)
@pytest.mark.parametrize("asked", [{}, {"sandbox": True}, {"sandbox": None}, {"sandbox": False}])
def test_the_switch_alone_does_what_it_did_and_says_when_the_document_is_real(build, adapter, way, asked):
    """Nella 0.12 un ``sandbox=True`` verso questi canali mandava per davvero, in silenzio.
    Fermarlo adesso bloccherebbe le fatture di chi lo ha acceso da sempre."""
    live = ADAPTERS[adapter].live
    with warnings.catch_warnings(record=True) as told:
        warnings.simplefilter("always")
        transport = build(adapter, way, _sandbox("none", **READ), base_url=live, **asked)

    assert transport.addresses()[0] == live and _knock(transport, live + "/x") == [live + "/x"]
    assert transport.environment == FORMER_WORDS.get(adapter, "production")
    asked_a_test = asked.get("sandbox", True)      # ``None`` è un interruttore spento
    assert [w.category for w in told] == ([SandboxNotApplied] if asked_a_test else [])
    assert all(w.filename == __file__ for w in told), "l'avviso indica chi chiama"


# ── public: l'indirizzo di prova, e nessun altro ────────────────────────────


@pytest.mark.parametrize("way", WAYS)
@pytest.mark.parametrize("adapter", WITH_TEST_HOST)
def test_a_public_test_environment_is_the_only_place_a_test_goes(build, adapter, way):
    chosen = ADAPTERS[adapter]
    transport = build(adapter, way, _public(adapter), environment="sandbox")

    assert transport.environment == "sandbox" and transport.addresses()[0] == chosen.test
    assert _knock(transport, chosen.test + "/x", chosen.live + "/x", "https://altrove.example/x") == [
        chosen.test + "/x"]


@pytest.mark.parametrize("way", WAYS)
@pytest.mark.parametrize("adapter", WITH_TEST_HOST)
@pytest.mark.parametrize("disguise", [
    lambda url: url,
    lambda url: url + "/",
    lambda url: url.replace("https://", "HTTPS://").upper().replace("HTTPS", "https", 1),
    lambda url: url.replace("https://", "http://"),
    lambda url: url.split("/", 3)[0] + "//" + url.split("/", 3)[2] + ":443/" + "".join(url.split("/", 3)[3:]),
    lambda url: url.split("/", 3)[0] + "//" + url.split("/", 3)[2] + "./" + "".join(url.split("/", 3)[3:]),
])
def test_the_production_address_typed_in_a_test_is_refused(build, adapter, way, disguise):
    with pytest.raises(SandboxUnavailable, match=r"produzione|documentato"):
        build(adapter, way, _public(adapter), environment="sandbox", base_url=disguise(ADAPTERS[adapter].live))


@pytest.mark.parametrize("way", WAYS)
@pytest.mark.parametrize("adapter", WITH_TEST_HOST)
def test_an_address_nobody_documents_is_not_a_test_address(build, adapter, way):
    with pytest.raises(SandboxUnavailable, match="non è un indirizzo di prova documentato"):
        build(adapter, way, _public(adapter), environment="sandbox", base_url="https://gw.cliente.example")


@pytest.mark.parametrize("way", WAYS)
@pytest.mark.parametrize("adapter", WITH_TEST_HOST)
def test_the_test_address_typed_by_hand_is_accepted(build, adapter, way):
    test = ADAPTERS[adapter].test
    assert build(adapter, way, _public(adapter), environment="sandbox", base_url=test).addresses()[0] == test


# ── private, none, unknown: senza un indirizzo dichiarato non si parte ──────

UNAVAILABLE = [
    ("none", _sandbox("none", **READ), "non ha un ambiente di prova"),
    ("private", _sandbox("private", **READ), "a un indirizzo che consegna con l'account"),
    ("unknown", _sandbox("unknown", **READ), "non documenta pubblicamente"),
]


@pytest.mark.parametrize("way", WAYS)
@pytest.mark.parametrize("adapter", ALL)
@pytest.mark.parametrize("status, facts, why", UNAVAILABLE)
def test_a_test_that_cannot_be_guaranteed_says_why_where_it_was_read_and_what_to_do(
        build, adapter, way, status, facts, why):
    wire = Answers()
    with pytest.raises(SandboxUnavailable, match=why) as caught:
        build(adapter, way, facts, environment="sandbox", wire=wire)

    said = str(caught.value)
    assert SOURCE in said and "2026-12-26" in said, "la fonte e il giorno"
    assert "environment='simulator'" in said and "environment='production'" in said and "sandbox_base_url" in said
    assert (caught.value.provider, caught.value.sandbox_status, caught.value.source) == ("prova", status, SOURCE)
    assert KEY not in said and wire.seen == []


def test_the_reason_comes_before_the_missing_credentials(monkeypatch):
    """Chiedere una chiave per poi dire che la prova non c'è fa perdere un giro."""
    monkeypatch.setitem(PROVIDER_PRESETS, "prova", ProviderPreset(
        key="prova", name="Prova", countries=("IT",), transport="hub", base_url=LIVE,
        credentials=("api_key",), **_sandbox("none", **READ)))
    with pytest.raises(SandboxUnavailable):
        transport_for_provider("prova", environment="sandbox")


@pytest.mark.parametrize("where", ["argument", "extra"])
@pytest.mark.parametrize("way", WAYS)
@pytest.mark.parametrize("adapter", ALL)
@pytest.mark.parametrize("status, facts, why", UNAVAILABLE)
def test_the_address_received_from_the_provider_opens_the_test(build, adapter, way, where, status, facts, why):
    declared = {"sandbox_base_url": DECLARED} if where == "argument" else {"extra": {"sandbox_base_url": DECLARED}}
    transport = build(adapter, way, facts, environment="sandbox", **declared)
    live = ADAPTERS[adapter].live

    assert transport.addresses()[0] == DECLARED
    assert _knock(transport, DECLARED + "/x", live + "/x") == [DECLARED + "/x"]


@pytest.mark.parametrize("way", WAYS)
@pytest.mark.parametrize("adapter", ALL)
@pytest.mark.parametrize("disguise", [
    lambda url: url,
    lambda url: url + "/sotto/percorso",
    lambda url: url.replace("https://", "http://"),
    lambda url: url.replace("https://", "https://utente@"),
    lambda url: url + "\\@test.prova.example",
])
def test_the_production_address_cannot_be_declared_as_a_test(build, adapter, way, disguise):
    declared = disguise(ADAPTERS[adapter].live)
    with pytest.raises(SandboxUnavailable, match="indirizzo"):
        build(adapter, way, _sandbox("private", **READ), environment="sandbox", sandbox_base_url=declared)


@pytest.mark.parametrize("adapter", ALL)
def test_the_production_of_another_provider_is_not_a_test_either(build, adapter):
    other = "https://api-v2.fattureincloud.it" if adapter != "fattureincloud" else "https://sdi.openapi.it"
    with pytest.raises(SandboxUnavailable, match="produzione"):
        build(adapter, "key", _sandbox("private", **READ), environment="sandbox", sandbox_base_url=other)


@pytest.mark.parametrize("way", WAYS)
@pytest.mark.parametrize("adapter", ["hub", "peppol", "zucchetti", "sdicoop"])
@pytest.mark.parametrize("test", [ACCOUNT, ACCOUNT + "/", ACCOUNT + "/v2", ACCOUNT.replace("https", "http"),
                                  "https://gw.cliente.example"])
def test_the_same_address_in_both_fields_is_a_mistake(build, adapter, way, test):
    """Di chi dà un host a ogni cliente la produzione la dice solo ``base_url``.
    Incollarla anche nel campo della prova manderebbe un documento vero."""
    facts = _sandbox("private", **READ)
    with pytest.raises(SandboxUnavailable, match="togliere base_url"):
        build(adapter, way, facts, environment="sandbox", base_url=ACCOUNT, sandbox_base_url=test)
    kept = build(adapter, way, facts, environment="sandbox", base_url=ACCOUNT, sandbox_base_url=DECLARED)
    assert _knock(kept, DECLARED + "/x", ACCOUNT + "/x") == [DECLARED + "/x"]


def test_an_adapter_that_reads_base_url_as_the_test_address_keeps_doing_it(build):
    for more in ({}, {"sandbox_base_url": DECLARED}):
        transport = build("sdicoop", "hand", _sandbox("private", **READ), environment="sandbox",
                          base_url=DECLARED, extra={"environment": "test"}, **more)
        assert transport.addresses() == (DECLARED,)


@pytest.mark.parametrize("way", WAYS)
def test_certified_mail_has_no_test_at_all(build, monkeypatch, way):
    """Nemmeno con un indirizzo dichiarato: ogni messaggio a SdI è vero."""
    monkeypatch.setitem(ADAPTERS, "pec", Adapter("pec", credentials={
        "username": "u@pec.example", "password": KEY,
        "extra": {"smtp_host": "smtp.example", "imap_host": "imap.example"}}))
    with pytest.raises(SandboxUnavailable) as caught:
        build("pec", way, _sandbox("none", **READ), environment="sandbox", sandbox_base_url=DECLARED)
    assert "sandbox_base_url" not in str(caught.value), "non è una strada: non la si propone"


# ── credentials: decide la credenziale ──────────────────────────────────────

WITH_KEY = ["hub", "ksef", "peppol", "zucchetti", "fattureincloud"]


@pytest.mark.parametrize("way", WAYS)
@pytest.mark.parametrize("adapter", WITH_KEY)
def test_a_real_key_does_not_start_a_test(build, adapter, way):
    with pytest.raises(SandboxUnavailable, match="comincia per 'test_'") as caught:
        build(adapter, way, _by_key(), environment="sandbox")
    assert KEY not in str(caught.value) and SOURCE in str(caught.value)


@pytest.mark.parametrize("way", WAYS)
@pytest.mark.parametrize("adapter", WITH_KEY)
def test_a_test_key_starts_a_test_and_never_a_real_document(build, adapter, way):
    transport = build(adapter, way, _by_key(), environment="sandbox", api_key="test_1")
    assert transport.environment == "sandbox" and transport.addresses()[0] == ADAPTERS[adapter].live
    with pytest.raises(ProviderConfigError, match="credenziale di prova"):
        build(adapter, way, _by_key(), environment="production", api_key="test_1")


@pytest.mark.parametrize("way", WAYS)
@pytest.mark.parametrize("adapter", ALL)
def test_credentials_nobody_can_tell_apart_are_declared_by_name(build, adapter, way):
    facts = _sandbox("credentials", **READ)
    with pytest.raises(SandboxUnavailable, match="confirm_test_credentials=True") as caught:
        build(adapter, way, facts, environment="sandbox")
    assert SOURCE in str(caught.value)

    typed = {} if adapter != "sdicoop" else {"base_url": ADAPTERS[adapter].live}
    confirmed = build(adapter, way, facts, environment="sandbox", confirm_test_credentials=True, **typed)
    assert confirmed.environment == "sandbox"
    with pytest.raises(ProviderConfigError, match="dichiarate di prova"):
        build(adapter, way, facts, environment="production", confirm_test_credentials=True)


def test_only_a_true_confirms(build):
    """Un ``"false"`` arrivato da un modulo non è un sì."""
    for said in ("false", "0", "no", 1):
        with pytest.raises(SandboxUnavailable):
            build("hub", "key", _sandbox("credentials", **READ), environment="sandbox",
                  extra={"confirm_test_credentials": said})


def test_a_key_changed_after_the_start_is_checked_again(build):
    transport = build("hub", "key", _by_key(), environment="sandbox", api_key="test_1")
    transport.config.api_key = KEY
    assert _knock(transport, LIVE + "/x") == []


def _basic(user, password=""):
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


#: Una credenziale diversa da quella della configurazione, nella richiesta.
ANOTHER_KEY = {
    "Authorization": {"headers": {"Authorization": f"Bearer {KEY}"}},
    "Authorization senza schema": {"headers": {"Authorization": KEY}},
    "Authorization Basic": {"headers": {"authorization": _basic(KEY)}},
    "la sua intestazione": {"auth_scheme": "apikey", "auth_header": "X-Chiave", "headers": {"x-chiave": KEY}},
    "una qualunque, con il prefisso di quelle vere": {"headers": {"X-Altro": "live_1"}},
}


@pytest.mark.parametrize("way", WAYS)
@pytest.mark.parametrize("extra", ANOTHER_KEY.values(), ids=ANOTHER_KEY)
def test_the_key_that_travels_is_the_test_one(build, way, extra):
    """La chiave della configurazione è di prova, quella che parte no."""
    wire = Answers()
    transport = build("hub", way, _by_key(live_prefix="live_"), environment="sandbox", api_key="test_1",
                      extra=extra, wire=wire)

    with pytest.raises(SandboxUnavailable, match="la richiesta porta") as caught:
        asyncio.run(transport.fetch_status("1"))
    assert wire.seen == [] and KEY not in str(caught.value) and SOURCE in str(caught.value)


@pytest.mark.parametrize("extra", [
    {"headers": {"Authorization": "Bearer test_2"}}, {"headers": {"Authorization": _basic("test_2")}},
    {"headers": {"X-Client": "gestionale"}}, {"auth_scheme": "basic"}, {"auth_scheme": "apikey"}])
def test_a_test_key_travels_however_it_is_written(build, extra):
    wire = Answers()
    transport = build("hub", "key", _by_key(), environment="sandbox", api_key="test_1", extra=extra, wire=wire)
    asyncio.run(transport.fetch_status("1"))
    assert len(wire.seen) == 1


@pytest.mark.parametrize("extra", [
    {"headers": {"Authorization": "Bearer test_2"}}, {"headers": {"X-API-Key": "test_2"}}])
def test_a_test_key_never_carries_a_real_document(build, extra):
    wire = Answers()
    transport = build("hub", "key", _by_key(), environment="production", extra=extra, wire=wire)
    with pytest.raises(ProviderConfigError, match="credenziale di prova"):
        asyncio.run(transport.fetch_status("1"))
    assert wire.seen == []


# ── la produzione non si fa con le cose della prova ─────────────────────────


@pytest.mark.parametrize("way", WAYS)
@pytest.mark.parametrize("adapter", WITH_TEST_HOST)
def test_a_real_document_does_not_go_to_the_test_address(build, adapter, way):
    """Un cliente aspetterebbe una fattura mai arrivata."""
    with pytest.raises(ProviderConfigError, match="indirizzo di prova"):
        build(adapter, way, _public(adapter), environment="production", base_url=ADAPTERS[adapter].test)


def test_the_declared_test_address_is_not_production(build):
    with pytest.raises(ProviderConfigError, match="indirizzo di prova"):
        build("hub", "key", _sandbox("private", **READ), environment="production",
              base_url=DECLARED + "/", sandbox_base_url=DECLARED)


def test_production_ignores_a_test_address_kept_in_the_settings(build):
    transport = build("hub", "key", _sandbox("private", **READ), environment="production",
                      sandbox_base_url=DECLARED)
    assert transport.addresses() == (LIVE,)


# ── il simulatore ───────────────────────────────────────────────────────────

EVERY_STATUS = [("public", None), *((status, facts) for status, facts, _ in UNAVAILABLE),
                ("credentials", _by_key())]


@pytest.mark.parametrize("way", WAYS)
@pytest.mark.parametrize("adapter", ALL)
@pytest.mark.parametrize("status, facts", EVERY_STATUS)
def test_the_simulator_works_for_every_provider_and_never_leaves(build, adapter, way, status, facts):
    wire = Answers()
    wire.simulated = True
    live = ADAPTERS[adapter].live
    transport = build(adapter, way, facts, environment="simulator", wire=wire, base_url=live)

    assert transport.environment == "simulator"
    assert all(a.split("/")[2].endswith(".simulator.invalid") for a in transport.addresses())
    assert _knock(transport, live + "/x", transport.addresses()[0] + "/x") == [transport.addresses()[0] + "/x"]
    assert all(host.endswith(".simulator.invalid") for host in wire.hosts)


@pytest.mark.parametrize("way", WAYS)
@pytest.mark.parametrize("adapter", ALL)
def test_the_simulator_refuses_a_wire_that_opens_connections(build, adapter, way):
    with pytest.raises(ProviderConfigError, match="connessioni vere"):
        build(adapter, way, environment="simulator", wire=Answers())


@pytest.mark.parametrize("adapter", ALL)
def test_a_simulated_wire_is_not_a_test_of_the_provider(build, adapter):
    wire = Answers()
    wire.simulated = True
    for asked in ("production", "sandbox"):
        with pytest.raises(ProviderConfigError, match="simulato"):
            build(adapter, "hand", environment=asked, wire=wire)
    assert build(adapter, "hand", wire=wire).environment == "simulator", "senza un nome, si capisce da sé"


def test_the_simulator_on_this_machine_is_reached_and_nothing_else(monkeypatch):
    """``einvoice simulator --port 8080``: un server vero, sulla macchina."""
    transport = transport_for_provider("aruba", environment="simulator", sandbox_base_url="http://127.0.0.1:8080")
    assert transport.addresses()[0] == "http://127.0.0.1:8080"
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", _answer_all)
    assert _knock(transport, "http://127.0.0.1:8080/auth/signin", "http://127.0.0.1:9/x",
                  ADAPTERS["aruba"].live + "/x") == ["http://127.0.0.1:8080/auth/signin"]


async def _answer_all(_self, request):
    return httpx.Response(200, json={}, request=request)


# ── dopo la costruzione ─────────────────────────────────────────────────────


def _mutations(adapter):
    live = ADAPTERS[adapter].live
    yield "base", lambda t: setattr(t, "base", live)
    yield "endpoint", lambda t: setattr(type(t), "endpoint", live)
    yield "config.base_url", lambda t: setattr(t.config, "base_url", live)
    yield "config.sandbox", lambda t: setattr(t.config, "sandbox", False)
    yield "config.environment", lambda t: setattr(t.config, "environment", "production")
    yield "environment", lambda t: setattr(t, "environment", "production")


@pytest.mark.parametrize("field", ["base", "endpoint", "config.base_url", "config.sandbox",
                                   "config.environment", "environment"])
@pytest.mark.parametrize("adapter", WITH_TEST_HOST)
def test_a_field_rewritten_after_the_start_does_not_open_production(build, monkeypatch, adapter, field):
    wire = Answers()
    transport = build(adapter, "key", _public(adapter), environment="sandbox", wire=wire)
    if field == "endpoint":
        monkeypatch.setattr(type(transport), "endpoint", ADAPTERS[adapter].live, raising=False)
    else:
        dict(_mutations(adapter))[field](transport)

    rendered, invoice = sale(transmitter=transport.transmitter) if adapter == "aruba" else sale()
    if adapter == "verifactu":
        rendered.standard = "verifactu"
    for call in (transport.transmit(rendered, invoice), transport.fetch_status("D1")):
        try:
            asyncio.run(call)
        except Exception as exc:  # la risposta vuota ferma ognuno in un punto suo
            assert not isinstance(exc, AttributeError), exc
    assert httpx.URL(ADAPTERS[adapter].live).host not in wire.hosts


def test_the_switch_of_the_process_stops_a_transport_already_built(build, monkeypatch):
    wire = Answers()
    transport = build("hub", "key", environment="production", wire=wire)
    monkeypatch.setenv("EINVOICE_BLOCK_PRODUCTION", "1")

    with pytest.raises(ProductionBlocked):
        asyncio.run(transport.fetch_status("D1"))
    assert wire.seen == []


@pytest.mark.parametrize("path", ["/../../x", "/%2e%2e/%2e%2e/x", "/..;/x", "/.%252e/x"])
def test_a_path_that_climbs_does_not_leave_the_test_address(build, path):
    transport = build("hub", "key", _public("hub"), environment="sandbox")
    assert _knock(transport, TEST + path) == []


def test_an_id_never_changes_the_address(build):
    """In prova si ferma, in produzione resta un pezzo di percorso."""
    wire = Answers()
    with pytest.raises(SandboxUnavailable, match="non si legge in un modo solo"):
        asyncio.run(build("hub", "key", _public("hub"), environment="sandbox", wire=wire).fetch_status("../../x?y=1"))
    assert wire.seen == []
    asyncio.run(build("hub", "key", environment="production", wire=wire).fetch_status("../../x?y=1"))
    assert str(wire.seen[0].url) == LIVE + "/invoices/..%2F..%2Fx%3Fy%3D1"


@pytest.mark.parametrize("path", ["@api.prova.example/v1/invoices", ".evil.example/invoices", ":8443/invoices"])
def test_a_path_that_rewrites_the_host_does_not_leave(build, path):
    """``https://test.prova.example`` + ``@api.prova.example`` è un altro host."""
    wire = Answers()
    facts = _sandbox("public", url="https://test.prova.example", **READ)
    transport = build("hub", "key", facts, environment="sandbox", wire=wire, extra={"upload_path": path})
    with pytest.raises(SandboxUnavailable):
        asyncio.run(transport.transmit(*sale()))
    assert wire.seen == []


# ── i client passati da fuori ───────────────────────────────────────────────


def _redirecting(live, seen):
    """Un client che segue i redirect, e un servizio che manda in produzione."""
    def answer(request):
        seen.append(str(request.url))
        return httpx.Response(307, headers={"location": live + "/x"}) if live not in str(request.url) else (
            httpx.Response(200, json={}))
    return httpx.MockTransport(answer)


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
@pytest.mark.parametrize("adapter", ["hub", "peppol", "zucchetti", "aruba"])
def test_a_redirect_is_never_followed(build, adapter, status):
    live, wire = ADAPTERS[adapter].live, Answers()
    wire.routes = {"GET ": httpx.Response(status, headers={"location": live + "/x"}),
                   "POST ": httpx.Response(status, headers={"location": live + "/x"})}
    transport = build(adapter, "key", _public(adapter), environment="sandbox", wire=wire)

    with pytest.raises(Exception, match=r"redirect|spostat|HTTP 30"):
        asyncio.run(transport.fetch_status("D1"))
    assert len(wire.seen) == 1 and httpx.URL(live).host not in wire.hosts


def test_an_own_client_that_follows_redirects_does_not_follow_them(build, monkeypatch):
    seen: list[str] = []
    sdicoop = build("sdicoop", "hand", _sandbox("private", **READ), environment="sandbox",
                    sandbox_base_url=DECLARED, extra={"http_client": httpx.AsyncClient(
                        transport=_redirecting(ADAPTERS["sdicoop"].live, seen), follow_redirects=True)})
    with pytest.raises(Exception, match="30"):
        asyncio.run(sdicoop.transmit(*sale()))

    verifactu = VerifactuTransport(
        TransportConfig(name="verifactu", password="p", environment="sandbox"),
        client_factory=lambda: httpx.AsyncClient(
            transport=_redirecting(ENDPOINTS["production"], seen), follow_redirects=True))
    with pytest.raises(Exception, match="30"):
        asyncio.run(verifactu.send(b"<x/>"))
    assert seen == [DECLARED, ENDPOINTS["test"]]


def test_an_own_client_is_checked_like_the_wire(build):
    seen: list[str] = []
    transport = build("ksef", "hand", _public("ksef"), environment="sandbox",
                      extra={"http_transport": _redirecting("https://nessuno.example", seen)})
    transport.base = KSEF_API_URLS["prod"]
    with pytest.raises(SandboxUnavailable):
        asyncio.run(transport.check_access())
    assert seen == []


@pytest.mark.parametrize("adapter, own", [
    ("sdicoop", {"http_client": object()}), ("ksef", {"http_transport": object()})])
def test_the_simulator_does_not_take_a_client_from_outside(build, adapter, own):
    wire = Answers()
    wire.simulated = True
    transport = build(adapter, "hand", environment="simulator", wire=wire, extra=own)
    with pytest.raises(ProviderConfigError, match="simulator"):
        asyncio.run(transport.check_access() if adapter == "ksef" else transport.transmit(*sale()))


# ── ciò che ogni adattatore ha di suo ───────────────────────────────────────


@pytest.mark.parametrize("typed", ["https://auth.fatturazioneelettronica.aruba.it", "https://altrove.example"])
def test_aruba_never_signs_in_in_production_during_a_test(typed):
    with pytest.raises(SandboxUnavailable, match="auth_url"):
        transport_for_provider("aruba", environment="sandbox", username="u", password="p",
                               extra={"auth_url": typed})


def test_the_ministry_names_do_not_turn_a_test_into_a_real_sending():
    config = {"api_key": "t", "company_id": "5265877635"}
    for asked in ("sandbox", "simulator"):
        with pytest.raises(ProviderConfigError, match="contraddicono"):
            transport_for_provider("ksef", **config, environment=asked, extra={"environment": "prod"})
    demo = transport_for_provider("ksef", **config, environment="sandbox", extra={"environment": "demo"})
    assert demo.addresses() == (KSEF_API_URLS["demo"],)
    # Senza ``environment=`` la parola del ministero resta l'unica scelta, come nella 0.12.
    real = transport_for_provider("ksef", **config, extra={"environment": "prod"})
    assert real.addresses() == (KSEF_API_URLS["prod"],) and real.environment == "prod"


def test_sdicoop_does_not_take_the_word_production_in_a_test():
    with pytest.raises(SandboxUnavailable, match="indirizzo vero"):
        get_transport("sdicoop", TransportConfig(
            name="sdicoop", base_url=ACCOUNT, sandbox_base_url=DECLARED, environment="sandbox",
            extra={"environment": "production", "client_cert": "c", "client_key": "k"}))


@pytest.mark.parametrize("url", ["https://servizi.fatturapa.it/ricevi_notifica", "https://altrove.example/n"])
def test_the_outcome_of_a_customer_stays_in_the_test_too(build, url):
    wire = Answers()
    transport = build("sdicoop", "hand", _sandbox("private", **READ), environment="sandbox",
                      sandbox_base_url=DECLARED, wire=wire, extra={"notifica_url": url})
    with pytest.raises(SandboxUnavailable):
        asyncio.run(transport.send_customer_outcome("1", "IT01234567897_00001_EC_001.xml", b"<x/>"))
    assert wire.seen == []


def test_the_seal_uses_the_other_host_of_the_same_environment():
    for environment, side in (("sandbox", "test_seal"), ("production", "production_seal")):
        transport = transport_for_provider("verifactu", environment=environment, password="p",
                                           wire=Answers(), extra={"seal": True, "p12": b"x"})
        assert transport.endpoint == ENDPOINTS[side]


# ── un adattatore scritto fuori dal pacchetto ───────────────────────────────


class _Own(Transport):
    """Usa il filo e nient'altro: non dichiara né preset né indirizzi."""

    name = "mio"
    target = DECLARED + "/invii"
    through_the_wire = True

    async def transmit(self, rendered, invoice):
        client = self.wire.http(timeout=1.0) if self.through_the_wire else httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(200, json={})))
        async with client:
            await client.post(self.target, content=b"x", headers={})
        return SubmissionResult(transport=self.name, status="submitted")

    async def fetch_status(self, provider_id):
        return TransportStatus(transport=self.name, provider_id=provider_id, status="unknown")


def _own(wire, **config):
    return _Own(TransportConfig(name="mio", base_url=LIVE, wire=wire, **config))


def test_an_outside_adapter_reaches_only_the_declared_test_address():
    wire = Answers()
    result = asyncio.run(_own(wire, sandbox_base_url=DECLARED).transmit(*sale()))
    assert result.environment == "sandbox" and wire.hosts == {"collaudo.cliente.example"}

    with pytest.raises(SandboxUnavailable):
        asyncio.run(_own(wire, environment="sandbox").transmit(*sale()))
    with pytest.raises(SandboxUnavailable, match="produzione"):
        _own(wire, sandbox_base_url="https://sdi.openapi.it/invii")


def test_an_outside_adapter_of_before_keeps_going_where_it_went():
    """Scritto per la 0.12, che non controllava dove andava."""
    wire = Answers()
    assert asyncio.run(_own(wire).transmit(*sale())).status == "submitted" and len(wire.seen) == 1


def test_nobody_says_it_was_a_test_when_nobody_checked():
    """Chi apre le connessioni da sé va dove vuole: scrivere ``sandbox`` sul suo
    risultato direbbe che un documento vero era una prova."""
    transport = _own(Answers(), sandbox_base_url=DECLARED)
    transport.through_the_wire = False
    assert asyncio.run(transport.transmit(*sale())).environment is None


# ── la configurazione di chi chiama ─────────────────────────────────────────


@pytest.mark.parametrize("adapter", ALL)
def test_the_configuration_passed_in_stays_as_it_was(build, adapter):
    """La stessa configurazione serve spesso a più trasporti."""
    config = TransportConfig(name=adapter, environment="simulator", extra={"mio": 1})
    before = (dict(vars(config)), dict(config.extra))
    transport = get_transport(adapter, config)

    assert (vars(config), config.extra) == before
    assert transport.config is not config and transport.config.environment == "simulator"
