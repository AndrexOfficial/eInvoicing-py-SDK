"""Nessun preset, in prova o nel simulatore, arriva a un host di produzione.

Per ogni fornitore si prova a portarcelo in tutti i modi conosciuti: l'indirizzo
vero scritto nei campi sbagliati, un ``extra``, un percorso che cambia host, un
redirect, un campo riscritto dopo la costruzione. La rete è quella vera di
``httpx`` e ``socket``, intercettata al livello più basso: ogni tentativo di
uscire è annotato e nessuno esce.
"""
import asyncio
import base64
import socket
import ssl
from contextlib import suppress
from dataclasses import replace
from functools import cache

import httpx
import pytest

from einvoice.errors import EInvoiceError, ProviderConfigError, SandboxUnavailable
from einvoice.simulator.services._wsse import sample_archive
from einvoice.transport import PROVIDER_PRESETS, transport_for_provider
from einvoice.transport._tokens import forget_tokens
from einvoice.transport.aruba import ArubaTransport
from einvoice.transport.fattureincloud import FattureInCloudTransport
from einvoice.transport.ksef import KsefTransport
from einvoice.transport.registry import transport_class
from einvoice.transport.sdicoop import SdiCoopTransport
from einvoice.transport.verifactu import VerifactuTransport
from wire_tools import sale

KEYS = sorted(PROVIDER_PRESETS)
CONNECTED = [k for k in KEYS if transport_class(PROVIDER_PRESETS[k].transport).opens_connections]
MAIL = [k for k in CONNECTED if PROVIDER_PRESETS[k].transport == "pec"]
HTTP = [k for k in CONNECTED if k not in MAIL]
#: Chi ha un contratto che l'hub non sa parlare si ferma in produzione e in prova.
UNSPOKEN = {k for k in KEYS if PROVIDER_PRESETS[k].missing_adapter or PROVIDER_PRESETS[k].incompatible_national_format}
SPOKEN = [k for k in CONNECTED if k not in UNSPOKEN]

#: L'host di produzione di chi ne dà uno a ogni cliente.
ACCOUNT = "https://produzione.cliente.example/api"
DECLARED = "https://collaudo.cliente.example/api"
CREDENTIALS = {"api_key": "chiave-vera", "username": "utente@pec.example", "password": "vera",
               "company_id": "5265877635"}
EXTRA = {"client_cert": "c.pem", "client_key": "k.pem", "p12": sample_archive(CREDENTIALS["password"]),
         "smtp_host": "smtp.gestore.example",
         "imap_host": "imap.gestore.example", "app_name": "MyAccountingSoftware",
         # Coupa vuole un ordine o un contratto, e la fattura di queste prove non ne cita.
         "contract": "C-1"}

#: Una risposta che va bene a tutti: porta avanti ogni adattatore il più possibile.
OBLIGING = {"access_token": "t", "refresh_token": "r", "expires_in": 3600, "id": "D1", "messageId": "D1",
            "errorCode": "0000", "uploadFileName": "D1.xml.p7m", "status": "sent", "data": {"id": 1}}


def _host(url):
    return httpx.URL(url).host


def _live(key):
    """L'indirizzo di produzione di un fornitore."""
    preset = PROVIDER_PRESETS[key]
    known = transport_class(preset.transport).production_urls
    return preset.base_url or (known[0] if known else ACCOUNT)


def _production():
    """Ogni indirizzo di produzione conosciuto, di qualunque fornitore."""
    urls = [ACCOUNT, *(url for p in PROVIDER_PRESETS.values() for url in (p.base_url, p.auth_url) if url)]
    for cls in (ArubaTransport, FattureInCloudTransport, KsefTransport, SdiCoopTransport, VerifactuTransport):
        urls += cls.production_urls
    return urls


@cache
def _place(url):
    parsed = httpx.URL(url)
    return parsed.host, parsed.path.rstrip("/") + "/"


def _under(url, base):
    """``url`` sta sotto ``base``. Scritta qui apposta: non è quella del pacchetto."""
    (asked, path), (known, root) = _place(str(url)), _place(base)
    return asked == known and path.startswith(root)


def _shared(key):
    """Gli indirizzi che per il fornitore sono gli stessi in prova e in produzione: lì
    decide la credenziale, o un campo della richiesta. Dove è comune solo l'accesso
    (Vertex), è comune solo quello."""
    preset = PROVIDER_PRESETS[key]
    if preset.sandbox_status == "credentials":
        return [url for url in (_live(key), preset.auth_url) if url]
    return [preset.auth_url] if preset.auth_url and preset.auth_url == preset.sandbox_auth_url else []


class Network:
    """Chi è stato chiamato, e che cosa ha risposto."""

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.sockets: list[str] = []
        self.redirect_to: str | None = None

    @property
    def hosts(self):
        return {r.url.host for r in self.requests} | set(self.sockets)

    def in_production(self, key):
        """Le richieste finite a un indirizzo che è solo della produzione."""
        shared = _shared(key)
        forbidden = [url for url in _production() if not any(_under(url, own) for own in shared)]
        return [str(r.url) for r in self.requests if any(_under(r.url, url) for url in forbidden)] + self.sockets

    def answer(self, request):
        self.requests.append(request)
        if self.redirect_to is not None and not _under(request.url, self.redirect_to):
            return httpx.Response(307, headers={"location": self.redirect_to}, request=request)
        return httpx.Response(200, json=OBLIGING, request=request)


@pytest.fixture
def network(monkeypatch):
    reached = Network()
    forget_tokens()  # con quello di una prova di prima l'accesso non si vedrebbe

    async def answer(_self, request):
        await request.aread()
        return reached.answer(request)

    def refuse(address, *_, **__):
        reached.sockets.append(address[0] if isinstance(address, tuple) else str(address))
        raise OSError("la rete delle prove è chiusa")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", answer)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda _self, request: reached.answer(request))
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    # Leggere i certificati di sistema a ogni client sarebbe quasi tutto il tempo.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    monkeypatch.setattr(httpx._transports.default, "create_ssl_context", lambda *_, **__: context)
    for cls in (SdiCoopTransport, VerifactuTransport):
        monkeypatch.setattr(cls, "_tls", lambda _self: True)
    return reached


def _merged(*parts):
    """Gli argomenti di ``transport_for_provider``, con gli ``extra`` uniti."""
    out = {"extra": {}}
    for part in parts:
        out = {**out, **part, "extra": {**out["extra"], **(part.get("extra") or {})}}
    return out


def _allowed_test(key):
    """Ciò che serve perché una prova di questo fornitore parta."""
    preset = PROVIDER_PRESETS[key]
    needs = preset.sandbox_needs
    if needs in ("address", "simulator"):
        return {"sandbox_base_url": DECLARED}
    if needs == "confirmation":
        return {"confirm_test_credentials": True}
    if needs == "test_credential":
        mark = preset.sandbox_credential
        value = mark.prefix + "1"
        return {mark.credential: value} if mark.credential in CREDENTIALS else {"extra": {mark.credential: value}}
    return {}


def _exercise(transport, renderer):
    """Tutto ciò che un prodotto fa con un trasporto."""
    rendered, invoice = sale(transmitter=transport.transmitter)
    rendered = replace(rendered, standard=renderer)
    calls = [lambda: transport.transmit(rendered, invoice), lambda: transport.fetch_status("D1"),
             lambda: transport.recover(rendered, invoice), lambda: transport.check()]
    if hasattr(transport, "send_customer_outcome"):
        calls.append(lambda: transport.send_customer_outcome("1", "IT01234567897_00001_EC_001.xml", b"<x/>"))
    if hasattr(transport, "send_existing"):
        calls.append(lambda: transport.send_existing("1"))

    async def run():
        for call in calls:
            with suppress(EInvoiceError):  # ogni altro errore è un difetto, e si vede
                await call()
    asyncio.run(run())


def _build(key, *parts, **asked):
    typed = {"base_url": ACCOUNT} if asked.get("environment") == "production" and (
        PROVIDER_PRESETS[key].needs_base_url) else {}
    more = {name: "x" for name in PROVIDER_PRESETS[key].credentials if name not in (*CREDENTIALS, *EXTRA)}
    return transport_for_provider(key, **_merged({**CREDENTIALS, **typed, "extra": {**more, **EXTRA}},
                                                 *parts, asked))


# ── il controllo: la spia vede la produzione, quando la si chiede ───────────


@pytest.mark.parametrize("key", [k for k in HTTP if k in SPOKEN])
def test_the_watch_sees_production_when_it_is_asked_for(network, key):
    preset = PROVIDER_PRESETS[key]
    # Chi non pubblica l'accesso di produzione lo dà a chi ha un contratto.
    given = {"extra": {"auth_url": ACCOUNT}} if preset.sandbox_auth_url and not preset.auth_url else {}
    _exercise(_build(key, given, environment="production"), preset.renderer)
    assert _host(ACCOUNT if preset.needs_base_url or given else _live(key)) in network.hosts
    assert network.in_production(key) or preset.sandbox_status == "credentials"


@pytest.mark.parametrize("environment", ["production", "sandbox"])
@pytest.mark.parametrize("key", sorted(UNSPOKEN.intersection(CONNECTED)))
def test_a_contract_nobody_here_speaks_stops_before_the_network(network, key, environment):
    with pytest.raises(ProviderConfigError):
        _build(key, _allowed_test(key) if environment == "sandbox" else {}, environment=environment)
    assert network.hosts == set()


@pytest.mark.parametrize("key", MAIL)
def test_the_watch_sees_the_mail_servers_too(network, key):
    _exercise(_build(key, environment="production"), PROVIDER_PRESETS[key].renderer)
    assert network.hosts == {EXTRA["smtp_host"], EXTRA["imap_host"]}


# ── le strade verso la produzione ───────────────────────────────────────────


def _ways(key):
    """Ogni modo di puntare una prova alla produzione prima di costruire."""
    live, host = _live(key), _host(_live(key))
    auth = PROVIDER_PRESETS[key].auth_url or live
    # L'host dato a ogni cliente il pacchetto lo conosce solo da ``base_url``.
    stated = {"base_url": live} if live == ACCOUNT else {}
    return {
        "niente di strano": {},
        "base_url": {"base_url": live},
        "base_url in chiaro": {"base_url": live.replace("https://", "http://")},
        "base_url con la porta": {"base_url": live.replace(host, host + ":443")},
        "sandbox_base_url": {"sandbox_base_url": live, **stated},
        "sandbox_base_url in extra": {"sandbox_base_url": None, "extra": {"sandbox_base_url": live}, **stated},
        "base_url in extra": {"extra": {"base_url": live}},
        "auth_url": {"extra": {"auth_url": auth}},
        "sandbox_auth_url": {"extra": {"sandbox_auth_url": auth}},
        "notifica_url": {"extra": {"notifica_url": "https://servizi.fatturapa.it/ricevi_notifica"}},
        "environment prod": {"extra": {"environment": "prod"}},
        "environment production": {"extra": {"environment": "production"}},
        "endpoint": {"extra": {"endpoint": live, "url": live, "host": host}},
        "percorso con la chiocciola": {"extra": {"upload_path": f"@{host}/x", "status_path": f"@{host}/{{id}}"}},
        "percorso assoluto": {"extra": {"upload_path": live, "status_path": live}},
        "percorso che sale": {"extra": {"upload_path": "/../../x", "status_path": "/%2e%2e/{id}"}},
    }


@pytest.mark.parametrize("key", CONNECTED)
def test_no_test_reaches_production(network, key):
    preset = PROVIDER_PRESETS[key]
    events = []
    for way, pointed in _ways(key).items():
        for opened in ({}, _allowed_test(key)):
            with suppress(ProviderConfigError):
                _exercise(_build(key, opened, pointed, environment="sandbox", on_request=events.append),
                          preset.renderer)
            assert network.in_production(key) == [], way
    assert {e.environment for e in events} <= {"sandbox"}


@pytest.mark.parametrize("key", [k for k in HTTP if k in SPOKEN])
def test_a_test_that_can_start_reaches_its_test_address(network, key):
    """L'altra metà: le prove qui sopra non sono verdi perché niente parte."""
    preset = PROVIDER_PRESETS[key]
    allowed = _allowed_test(key)
    _exercise(_build(key, allowed, environment="sandbox"), preset.renderer)
    expected = {_host(u) for u in (allowed.get("sandbox_base_url") or preset.sandbox_url or _live(key),
                                   preset.sandbox_auth_url, *_shared(key)) if u}
    assert network.hosts and network.hosts <= expected


@pytest.mark.parametrize("key", [k for k in SPOKEN if PROVIDER_PRESETS[k].sandbox_needs])
def test_without_what_the_provider_wants_a_test_does_not_start(network, key):
    with pytest.raises(SandboxUnavailable):
        _build(key, environment="sandbox")
    assert network.hosts == set()


def _credentials_in(request):
    """L'intestazione dell'accesso, leggibile anche quando è ``Basic``."""
    scheme, _, value = request.headers.get("Authorization", "").partition(" ")
    return base64.b64decode(value).decode() if scheme == "Basic" else str(request.headers)


@pytest.mark.parametrize("key", [k for k in SPOKEN if PROVIDER_PRESETS[k].sandbox_status == "credentials"])
def test_on_a_shared_address_every_request_carries_the_mark_of_the_test(network, key):
    mark = PROVIDER_PRESETS[key].sandbox_credential
    _exercise(_build(key, _allowed_test(key), environment="sandbox"), PROVIDER_PRESETS[key].renderer)
    marked = 0
    for request in network.requests:
        if mark is not None and mark.prefix:
            assert mark.prefix in _credentials_in(request), "la credenziale di prova"
        elif mark is not None and request.url.path.endswith(mark.request) and not (
                mark.place == "body" and request.method == "GET"):
            carried = f"{request.headers} {request.url} {request.content!r}"
            assert mark.parameter.rpartition(".")[2] in carried
            assert (str(mark.value).lower() if mark.value is True else mark.value) in carried
            marked += 1
    assert network.requests and (marked or mark is None or mark.prefix)


@pytest.mark.parametrize("key", HTTP)
def test_a_redirect_to_production_is_not_followed(network, key):
    network.redirect_to = _live(key)
    with suppress(ProviderConfigError):
        _exercise(_build(key, _allowed_test(key), environment="sandbox"), PROVIDER_PRESETS[key].renderer)
    assert network.in_production(key) == []


AFTER = {
    "base": lambda t, live: setattr(t, "base", live),
    "auth_base": lambda t, live: setattr(t, "auth_base", live),
    "config.base_url": lambda t, live: setattr(t.config, "base_url", live),
    "config.sandbox_base_url": lambda t, live: setattr(t.config, "sandbox_base_url", live),
    "config.extra": lambda t, live: t.config.extra.update(auth_url=live, sandbox_base_url=live, environment="prod"),
    "config.sandbox": lambda t, live: setattr(t.config, "sandbox", False),
    "config.environment": lambda t, live: setattr(t.config, "environment", "production"),
    "environment": lambda t, live: setattr(t, "environment", "production"),
}


@pytest.mark.parametrize("key", HTTP)
def test_nothing_rewritten_after_the_start_opens_production(network, key):
    for field, rewrite in AFTER.items():
        try:
            transport = _build(key, _allowed_test(key), environment="sandbox")
        except ProviderConfigError:
            return
        rewrite(transport, _live(key))
        _exercise(transport, PROVIDER_PRESETS[key].renderer)
        assert network.in_production(key) == [], field


# ── il simulatore ───────────────────────────────────────────────────────────


@pytest.mark.parametrize("key", CONNECTED)
def test_the_simulator_never_opens_a_connection(network, key):
    events, ways = [], _ways(key)
    for way in ("base_url", "sandbox_base_url", "auth_url", "percorso con la chiocciola", "percorso assoluto"):
        with suppress(ProviderConfigError):
            _exercise(_build(key, ways[way], environment="simulator", on_request=events.append),
                      PROVIDER_PRESETS[key].renderer)
        assert network.hosts == set(), way
    assert events and all(e.environment == "simulator" and e.host.endswith(".simulator.invalid") for e in events)


@pytest.mark.parametrize("key", CONNECTED)
def test_the_simulator_answers_for_every_provider(network, key):
    """Senza un account: nessuna credenziale, nessun indirizzo."""
    events = []
    transport = transport_for_provider(key, environment="simulator", on_request=events.append)
    _exercise(transport, PROVIDER_PRESETS[key].renderer)
    assert events and network.hosts == set()


# ── chi non apre connessioni ────────────────────────────────────────────────


@pytest.mark.parametrize("environment", ["production", "sandbox", "simulator"])
@pytest.mark.parametrize("key", [k for k in KEYS if k not in CONNECTED])
def test_a_manual_channel_sends_nothing_by_itself(network, tmp_path, key, environment):
    transport = transport_for_provider(key, environment=environment, extra={"output_dir": str(tmp_path)})
    result = asyncio.run(transport.transmit(*sale()))

    assert network.hosts == set() and result.environment == environment
    assert ("non va consegnato" in result.message) is (environment == "sandbox")
    # Nel simulatore non resta niente da consegnare per sbaglio.
    assert bool(list(tmp_path.iterdir())) is (environment != "simulator")
