"""Le vie laterali verso la produzione: un'intestazione, una maiuscola, un'altra
versione della stessa API, l'indirizzo vero di un altro fornitore.

I fornitori sono quelli veri, con i loro indirizzi: le regole una per una sono in
``test_environment_gate.py``.
"""
import asyncio

import httpx
import pytest

from einvoice.errors import SandboxUnavailable
from einvoice.transport import PROVIDER_PRESETS, TransportConfig, get_transport, transport_for_provider
from wire_tools import ScriptedWire, ok, sale

ELSEWHERE = "https://collaudo.cliente.example/api"
ONE_ADDRESS = sorted(key for key, preset in PROVIDER_PRESETS.items() if preset.sandbox_status == "credentials")


def _build(key, *, wire=None, environment="sandbox", extra=None, **options):
    """Con un percorso suo parte anche chi il pacchetto non sa ancora servire."""
    given = dict.fromkeys(PROVIDER_PRESETS[key].credentials, "x")
    return transport_for_provider(key, environment=environment, **{
        **given, **options, "wire": wire if wire is not None else ScriptedWire(),
        "extra": {"upload_path": "/send", **(extra or {})}})


# ── l'intestazione Host ─────────────────────────────────────────────────────


def _infocert(name, value, environment="sandbox"):
    wire = ScriptedWire(ok({"id": "1"}))
    transport = _build("infocert", wire=wire, environment=environment, extra={"headers": {name: value}})
    return transport, wire


@pytest.mark.parametrize("name", ["Host", "host", "HOST "])
def test_a_test_does_not_name_another_host(name):
    """Dietro lo stesso ingresso è ``Host`` a dire se è la prova o la produzione."""
    transport, wire = _infocert(name, "api.infocert.digital")
    with pytest.raises(SandboxUnavailable, match=r"Host.*non è partita"):
        asyncio.run(transport.transmit(*sale()))
    assert wire.seen == []


@pytest.mark.parametrize("environment, host", [
    ("sandbox", "apisit.infocert.digital"), ("sandbox", "APISIT.infocert.digital:443"), ("production", "gw.cliente.example")])
def test_its_own_host_is_fine_and_production_decides_for_itself(environment, host):
    transport, wire = _infocert("Host", host, environment)
    asyncio.run(transport.transmit(*sale()))
    assert len(wire.seen) == 1


def test_the_host_of_a_client_from_outside_is_checked_too():
    seen = []
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: seen.append(r) or httpx.Response(200)),
                               headers={"Host": "servizi.fatturapa.it"})
    transport = get_transport("sdicoop", TransportConfig(
        name="sdicoop", environment="sandbox", sandbox_base_url=ELSEWHERE,
        extra={"client_cert": "c.pem", "client_key": "k.pem", "http_client": client}))
    with pytest.raises(SandboxUnavailable, match="Host"):
        asyncio.run(transport.transmit(*sale()))
    assert seen == []


# ── la produzione di un altro ───────────────────────────────────────────────


@pytest.mark.parametrize("key", ONE_ADDRESS)
def test_who_has_one_address_does_not_take_the_production_of_another(key):
    own = PROVIDER_PRESETS[key].base_url
    others = sorted({p.base_url for p in PROVIDER_PRESETS.values() if p.base_url and p.base_url != own})
    options = {"confirm_test_credentials": True}
    mark = PROVIDER_PRESETS[key].sandbox_credential
    if mark is not None and mark.prefix:
        options[mark.credential] = mark.prefix + "1"

    assert len(others) > 20
    for url in others:
        with pytest.raises(SandboxUnavailable, match="indirizzo di produzione"):
            _build(key, base_url=url, **options)
    if own:
        assert _build(key, base_url=own, **options).addresses()[0] == own


# ── lo stesso posto, scritto in un altro modo ───────────────────────────────


@pytest.mark.parametrize("url", [
    "https://ws.smartbill.ro/sboro/api", "https://ws.smartbill.ro/SBORO/API/v1", "https://ws.smartbill.ro/SB%4FRO/api",
    "https://ws.smartbill.ro/SB%254FRO/api", "http://ws.smartbill.ro/sboro/api"])
def test_the_live_address_in_another_case_is_still_live(url):
    for confirmed in (False, True):
        with pytest.raises(SandboxUnavailable, match="indirizzo di produzione"):
            _build("smartbill", sandbox_base_url=url, confirm_test_credentials=confirmed)


@pytest.mark.parametrize("url", ["https://ws.smartbill.ro/./SBORO/api", "https://ws.smartbill.ro/%2e/SBORO/api"])
def test_a_path_with_a_dot_is_not_read(url):
    with pytest.raises(SandboxUnavailable, match="non si legge"):
        _build("smartbill", sandbox_base_url=url, confirm_test_credentials=True)


@pytest.mark.parametrize("key, url", [
    ("storecove", "https://api.storecove.com/api/v1"),          # la versione di prima: è vera
    ("storecove", "https://api.storecove.com:8443/api/v2"),
    ("smartbill", "https://ws.smartbill.ro/test/api"),
    ("smartbill", "https://api.storecove.com/api/v1"),          # la produzione di un altro
])
def test_the_host_of_production_needs_a_word_more(key, url):
    """Un altro percorso sullo stesso host può essere la prova o un'altra
    versione dell'API vera: lo sa chi ha avuto l'indirizzo."""
    with pytest.raises(SandboxUnavailable, match=r"host della produzione.*confirm_test_credentials=True"):
        _build(key, sandbox_base_url=url)
    assert _build(key, sandbox_base_url=url, confirm_test_credentials=True).addresses() == (url,)


@pytest.mark.parametrize("key", sorted(k for k, p in PROVIDER_PRESETS.items() if p.transport != "file"))
def test_no_provider_is_tested_by_mistake_where_somebody_is_in_production(key):
    preset = PROVIDER_PRESETS[key]
    tested = {httpx.URL(url).host for url in (preset.sandbox_url, preset.sandbox_auth_url) if url}
    live = {httpx.URL(PROVIDER_PRESETS[name].base_url).host for name in ("aruba", "storecove", "smartbill")}
    live |= {httpx.URL(url).host for url in (preset.base_url, preset.auth_url) if url}

    for host in sorted(live - tested):
        with pytest.raises(SandboxUnavailable):
            _build(key, sandbox_base_url=f"https://{host}/un-altro-percorso")


def test_a_documented_test_on_the_same_host_and_another_host_need_nothing():
    documented = PROVIDER_PRESETS["fattura_elettronica_api"]
    assert httpx.URL(documented.base_url).host == httpx.URL(documented.sandbox_url).host
    for declared in (None, documented.sandbox_url):
        assert _build("fattura_elettronica_api", sandbox_base_url=declared).addresses() == (documented.sandbox_url,)
    assert _build("storecove", sandbox_base_url=ELSEWHERE).addresses() == (ELSEWHERE,)


# ── una chiave vera che si riconosce ────────────────────────────────────────


@pytest.mark.parametrize("key, live", [("invoicetronic", "ik_live_1"), ("b2brouter", "prod_1")])
def test_a_live_key_is_not_used_in_a_test_wherever_it_goes(key, live):
    with pytest.raises(SandboxUnavailable, match="credenziale vera"):
        _build(key, sandbox_base_url=ELSEWHERE, api_key=live)

    wire = ScriptedWire(ok({"id": "1"}))
    header = PROVIDER_PRESETS[key].extra.get("auth_header") or "Authorization"
    transport = _build(key, sandbox_base_url=ELSEWHERE, api_key="una-loro", wire=wire,
                       extra={"headers": {header: live}})
    with pytest.raises(SandboxUnavailable, match="non è partita"):
        asyncio.run(transport.transmit(*sale()))
    assert wire.seen == []


def test_a_key_that_does_not_say_what_it_is_goes_to_the_declared_address():
    wire = ScriptedWire(ok({"id": "1"}))
    transport = _build("invoicetronic", sandbox_base_url=ELSEWHERE, api_key="una-loro", wire=wire)
    asyncio.run(transport.transmit(*sale()))
    assert [r.url.host for r in wire.seen] == ["collaudo.cliente.example"]
