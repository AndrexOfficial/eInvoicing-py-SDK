"""Il passaggio obbligato fra un trasporto e la rete.

Una prova non deve poter arrivare in produzione. Due controlli, perché uno solo
non basta:

* **alla costruzione** l'adattatore chiede qui ogni suo indirizzo
  (:meth:`Gate.route`). Se quello di prova non c'è, o non si può garantire che
  lo sia, il trasporto non nasce e l'errore dice perché e cosa fare;
* **alla connessione** ogni richiesta è confrontata con gli indirizzi ammessi
  (:meth:`Gate.check`). Copre ciò che cambia dopo: un campo riscritto, un
  ``extra``, un client passato da fuori.

Un adattatore scritto fuori dal pacchetto che apre le connessioni da
``self.wire`` ha lo stesso secondo controllo.

**Chi non sceglie l'ambiente per nome** e scrive solo ``sandbox=``, come nella
0.12, non incontra rifiuti (:attr:`Gate.legacy`, :mod:`._legacy`): gli indirizzi
sono quelli di allora, e un avviso dice quando il documento è vero.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from .._notice import notice
from ..errors import ProviderConfigError, SandboxNotApplied, SandboxUnavailable
from ._address import SIMULATOR_DOMAIN, Address, is_loopback, shown_address, simulator_address
from ._credentials import CredentialRules
from ._guard import GuardedClient, GuardedWire
from ._http import require_tls
from ._legacy import is_legacy, switch_moves
from ._refusals import cited, sandbox_refusal, unavailable
from .environment import Environment, resolve_environment
from .events import RequestEvent, deliver
from .trial import settle
from .wire import NETWORK, Wire

if TYPE_CHECKING:
    from .base import Transport, TransportConfig
    from .presets.model import ProviderPreset

__all__ = ["Gate"]

#: Il canale ``mock`` non esce mai dalla macchina, qualunque cosa si chieda.
_MOCK = "mock"


def _presets() -> dict[str, ProviderPreset]:
    from .presets import PROVIDER_PRESETS

    return PROVIDER_PRESETS


def _preset_of(cls: type[Transport], name: str | None) -> ProviderPreset | None:
    """Il preset che descrive questo canale: quello col suo nome, se è servito
    da questo adattatore, altrimenti quello di riferimento dell'adattatore."""
    presets = _presets()
    named = presets.get((name or "").lower())
    if named is not None and named.transport in cls.preset_transports:
        return named
    return presets.get(cls.default_preset) if cls.default_preset else None


def _parse(url: str | None) -> Address | None:
    if not url:
        return None
    try:
        return Address.parse(url)
    except ValueError:
        return None


def _text(value: object) -> str:
    """Un pezzo di intestazione: ``httpx`` accetta anche i byte."""
    return value.decode("latin-1") if isinstance(value, bytes) else str(value)


def _twins(address: Address) -> list[Address]:
    """Lo stesso host in chiaro è lo stesso posto: lo schema non conta."""
    return [address, replace(address, scheme="https", port=443)] if address.scheme == "http" else [address]


def _account_url(cls: type[Transport], config: TransportConfig) -> str | None:
    """``base_url`` quando accanto c'è ``sandbox_base_url``: allora è l'indirizzo
    della produzione. ``None`` se l'adattatore lo legge come quello di prova
    (SdICoop con ``extra["environment"] = "test"``)."""
    extra = dict(config.extra or {})
    if not (extra.pop("sandbox_base_url", None) or config.sandbox_base_url):
        return None
    alone = replace(config, sandbox_base_url=None, extra=extra)
    return None if cls.declared_sandbox_url(alone) else config.base_url


class Gate(CredentialRules):
    """L'ambiente di un trasporto e gli indirizzi che può raggiungere."""

    def __init__(self, cls: type[Transport], config: TransportConfig):
        self._cls = cls
        self.preset = _preset_of(cls, config.name)
        #: La prova ottenuta, per chi l'ha chiesta senza dire quale (``"test"``).
        config, self.trial = settle(cls, self.preset, config)
        self.name = config.name or cls.name
        #: L'ambiente è stato chiesto per nome, non dedotto da ``sandbox``.
        self.by_name = config.environment is not None
        #: Scritto come nella 0.12: nessun controllo, gli indirizzi di allora.
        self.legacy = is_legacy(config) and self._sole_environment() is None
        #: L'ambiente è un fatto. Falso solo per :attr:`legacy`, quando
        #: l'indirizzo è di chi chiama e non si sa che cosa c'è dietro, o il
        #: documento è un file che consegna una persona.
        self.known = True
        self.environment = self._environment_of(config)
        self._declared = None if self.legacy else cls.declared_sandbox_url(config)
        self._account_url = _account_url(cls, config)
        self.config = self._prepared(config)
        self._allowed: list[Address] = []
        #: Gli indirizzi dati all'adattatore, per la diagnosi.
        self.addresses: list[str] = []
        self._inner: Wire | None = None
        self._opened = False
        if cls.preset_transports:
            self._admit(config.extra)
        elif self.environment is Environment.SANDBOX and self._declared:
            # Un adattatore scritto fuori dal pacchetto può non chiamare route.
            self._refuse_declared(self._declared, "l'indirizzo dichiarato di prova")
            self._allow(self._declared)

    # ── l'ambiente e la configurazione ─────────────────────────────────

    @property
    def named(self) -> Environment | str:
        """L'ambiente, o ``"unknown"`` quando non si sa."""
        return self.environment if self.known else "unknown"

    def _sole_environment(self) -> Environment | None:
        """L'unico ambiente del canale, per chi ne ha uno solo."""
        return self._cls.only_environment or (Environment.SIMULATOR if self._cls.name == _MOCK else None)

    def _environment_of(self, config: TransportConfig) -> Environment:
        if self.legacy:
            return Environment.SANDBOX if config.sandbox else Environment.PRODUCTION
        only, asked = self._sole_environment(), config.environment
        if only is not None:
            if asked is not None and resolve_environment(asked) is not only:
                raise ProviderConfigError(
                    f"{self.name}: questo canale ha solo l'ambiente {only.value!r}.")
            return resolve_environment(only)
        # ``sandbox=True`` accanto a un nome è il valore predefinito del campo,
        # non una richiesta che lo contraddice.
        chosen = resolve_environment(asked, None if asked is not None and config.sandbox
                                     else config.sandbox)
        if chosen is Environment.SIMULATOR or not getattr(config.wire, "simulated", False):
            return chosen
        if asked is None and chosen is Environment.SANDBOX:
            return Environment.SIMULATOR
        raise ProviderConfigError(
            f"{self.name}: il filo passato è simulato e l'ambiente chiesto è {chosen.value!r}. "
            "Con un filo simulato l'ambiente è 'simulator'.")

    def _prepared(self, config: TransportConfig) -> TransportConfig:
        """Una copia della configurazione, coerente con l'ambiente."""
        extra = dict(config.extra or {})
        known = [self.preset.base_url, self.preset.sandbox_url] if self.preset else []
        if self._cls.merges_preset_extra and self.preset is not None and (
                not config.base_url or config.base_url.rstrip("/") in
                [u.rstrip("/") for u in known if u]):
            # L'host e la forma delle chiamate vanno insieme: chi porta il suo
            # host tiene i valori di serie dell'hub.
            extra = {**self.preset.extra, **extra}
        if self.legacy:
            return replace(config, extra=extra)
        confirmed = config.confirm_test_credentials or extra.get("confirm_test_credentials") is True
        prepared = replace(config, extra=extra, environment=self.environment,
                           sandbox=self.environment is not Environment.PRODUCTION,
                           sandbox_base_url=self._declared, confirm_test_credentials=confirmed)
        if self.environment is Environment.SIMULATOR:
            self._fill(prepared)
        return prepared

    def _fill(self, config: TransportConfig) -> None:
        """Le credenziali che mancano, con valori di comodo: provare non chiede
        un account."""
        for key, value in self._cls.simulator_credentials(config, self.preset).items():
            if hasattr(config, key):
                if not getattr(config, key):
                    setattr(config, key, value)
            elif not config.extra.get(key):
                config.extra[key] = value

    def _admit(self, extra: Mapping[str, Any] | None) -> None:
        """I rifiuti che si possono dire subito, prima delle credenziali."""
        if not self._cls.opens_connections:
            # Il file lo consegna una persona: ``sandbox=`` da solo non dice dove.
            self.known = not (self.legacy and self.config.sandbox)
            if self.environment is Environment.SIMULATOR:
                self._inner = self._open_inner()
            return
        if self.legacy:
            if not self._cls.can_reach_sandbox:
                self.settle(Environment.PRODUCTION)
            return
        if self.environment is Environment.SIMULATOR:
            self._inner = self._open_inner()
            return
        if self.environment is Environment.SANDBOX:
            refusal = sandbox_refusal(self._label(), self.preset, declared=self._declared,
                                      reachable=self._cls.can_reach_sandbox, extra=extra)
            if refusal is not None:
                raise refusal
            if self._declared:
                self._refuse_declared(self._declared, "l'indirizzo dichiarato di prova")
                self._refuse_same()
        self.check_credentials()

    @property
    def vouched(self) -> bool:
        """L'ambiente scritto sui risultati è un fatto: l'adattatore è del
        pacchetto, o le sue connessioni sono passate da qui. Chi ne apre di sue
        va dove vuole, e dire che era una prova sarebbe un'invenzione."""
        known = self._cls.preset_transports or self._cls.only_environment or self._cls.name == _MOCK
        return bool(known) or self._opened

    # ── gli indirizzi ──────────────────────────────────────────────────

    def route(self, typed: str | None, *, live: str | None = None, test: str | None = None,
              field: str = "base_url", declared: bool = False,
              simulated: str | None = None) -> str | None:
        """L'indirizzo da usare in questo ambiente, o un rifiuto che dice perché.

        ``typed`` è quello della configurazione, ``live`` e ``test`` quelli
        documentati. ``declared`` dice che chi chiama ha dichiarato ``typed``
        come indirizzo di prova. ``simulated`` è la base del simulatore quando
        non ce n'è una pubblica. ``None`` = manca, e lo dice l'adattatore.
        """
        chosen = self._routed(typed or None, live, test, field, declared, simulated)
        if chosen and chosen.rstrip("/") not in self.addresses:
            self.addresses.append(chosen.rstrip("/"))
        return chosen

    def _as_before(self, typed: str | None, live: str | None, test: str | None, field: str) -> str | None:
        """Come nella 0.12: ciò che è scritto; altrimenti la prova, se è chiesta
        e il fornitore ne pubblica una; altrimenti la produzione."""
        chosen = typed or (test if self.config.sandbox and switch_moves(self.preset) else None) or live
        if chosen and field == "base_url":
            self.settle(self._environment_at(chosen, test))
        return chosen

    def _environment_at(self, url: str, test: str | None) -> Environment | None:
        """Che cosa c'è a un indirizzo, per quanto si sa. ``None`` = non si sa."""
        address = _parse(url)
        if address is None:
            return None
        if any(known.contains(address) for known in self._test_addresses(test)):
            return Environment.SANDBOX
        if self.preset is not None and self.preset.sandbox_status == "credentials" and self._is_own(url):
            return self.credential_environment()
        if any(live.overlaps(twin) for live in self._live_addresses() for twin in _twins(address)):
            return Environment.PRODUCTION
        return None

    def settle(self, found: Environment | None) -> None:
        """L'ambiente in cui finisce davvero un trasporto :attr:`legacy`, con un
        avviso se non è quello che ``sandbox`` faceva pensare. Chi lo ha scritto in
        ``extra["environment"]`` (SdICoop, KSeF) lo sa già."""
        self.known = found is not None
        self.environment = found or self.environment
        if self.config.extra.get("environment"):
            return
        if found is Environment.PRODUCTION and self.config.sandbox:
            notice(f"{self._label()}: sandbox=True non cambia dove vanno i documenti, e questo è vero. Dire "
                   "l'ambiente per nome: environment='production', oppure 'simulator' o 'sandbox' per una "
                   f"prova{cited(self.preset)}.", SandboxNotApplied)
        elif found is Environment.SANDBOX and not self.config.sandbox:
            notice(f"{self._label()}: sandbox=False con un indirizzo o una credenziale di prova. Il "
                   "documento non è vero.", SandboxNotApplied)

    def _routed(self, typed: str | None, live: str | None, test: str | None, field: str,
                declared: bool, simulated: str | None) -> str | None:
        if self.legacy:
            return self._as_before(typed, live, test, field)
        if self.environment is Environment.SIMULATOR:
            if self._declared and is_loopback(self._declared):
                return self._allow(self._declared)
            return simulator_address(typed or live or simulated or f"https://{self.name or 'hub'}")
        if self.environment is Environment.PRODUCTION:
            chosen = typed or live
            if typed:
                self._refuse_unreadable(typed, field)
                self._refuse_test(typed, field, test)
            return chosen
        chosen = self._sandbox_address(typed, live, test, field, declared)
        return self._allow(chosen) if chosen else None

    def _sandbox_address(self, typed: str | None, live: str | None, test: str | None,
                         field: str, declared: bool) -> str | None:
        if field == "base_url" and self._declared:
            return self._declared
        if self._by_credential:
            if typed is not None and not self._is_own(typed):
                self._refuse_live(typed, field)
            return typed or live
        if typed is None:
            if test is None and live is not None:
                raise sandbox_refusal(self._label(), self.preset) or unavailable(
                    self._label(), self.preset, "non ha un indirizzo di prova.")
            return test
        if declared:
            self._refuse_declared(typed, field)
            return typed
        address = _parse(typed)
        if address is not None and any(known.contains(address)
                                       for known in self._test_addresses(test)):
            return typed
        self._refuse_live(typed, field)
        if field != "base_url" and address is not None and (
                any(allowed.origin == address.origin for allowed in self._allowed)):
            return typed  # un secondo servizio sullo stesso host di prova
        raise unavailable(
            self._label(), self.preset,
            f"{field} {shown_address(typed)!r} non è un indirizzo di prova documentato{cited(self.preset)}. "
            "In prova si va solo a un indirizzo di prova.")

    def _allow(self, url: str) -> str:
        try:
            address = Address.parse(url)
        except ValueError as exc:
            raise SandboxUnavailable(f"{self._label()}: l'indirizzo di prova {shown_address(url)!r} non si legge "
                                     f"in un modo solo ({exc}).") from None
        if address not in self._allowed:
            self._allowed.append(address)
        return url

    def _test_addresses(self, *more: str | None) -> list[Address]:
        urls = [*more, *self._cls.sandbox_urls]
        if self.preset is not None:
            urls += [self.preset.sandbox_url, self.preset.sandbox_auth_url]
        return [a for a in map(_parse, urls) if a is not None]

    def _live_addresses(self) -> list[Address]:
        """Gli indirizzi di produzione di ogni fornitore conosciuto, non solo di
        questo: dichiarare come prova la produzione di un altro è lo stesso
        errore."""
        urls: list[str | None] = list(self._cls.production_urls)
        for preset in _presets().values():
            urls += [preset.base_url, preset.auth_url]
        return [a for a in map(_parse, urls) if a is not None]

    def _refuse_live(self, url: str, field: str) -> None:
        address = _parse(url)
        if address is None:
            self._allow(url)  # solleva, col motivo
            return
        if any(known.contains(address) for known in self._test_addresses()):
            return
        if any(live.overlaps(twin) for live in self._live_addresses() for twin in _twins(address)):
            raise unavailable(self._label(), self.preset,
                              f"{field} {shown_address(url)!r} è un indirizzo di produzione: una prova lì è un "
                              "documento vero.")

    def _refuse_declared(self, url: str, field: str) -> None:
        """L'indirizzo che chi chiama dichiara di prova. Sull'host della
        produzione un altro percorso può essere la prova (``/test`` accanto a
        ``/prod``) o un'altra versione dell'API vera: serve una parola in più."""
        self._refuse_live(url, field)
        address = _parse(url)
        if address is None or self.config.confirm_test_credentials or any(
                known.contains(address) for known in self._test_addresses()):
            return
        if any(live.host == address.host for live in self._live_addresses()):
            raise unavailable(
                self._label(), self.preset,
                f"{field} {shown_address(url)!r} è sull'host della produzione, a un altro percorso o a un'altra "
                "porta. Se lì c'è davvero la prova, dichiararlo con confirm_test_credentials=True.", declare=False)

    def _is_own(self, url: str) -> bool:
        """L'indirizzo è quello, unico, di questo fornitore."""
        address, preset = _parse(url), self.preset
        own = [_parse(preset.base_url), _parse(preset.auth_url)] if preset is not None else []
        return address is not None and any(known is not None and known.overlaps(address) for known in own)

    def _refuse_same(self) -> None:
        """L'indirizzo di prova e quello dell'account sono lo stesso: uno dei due
        campi è sbagliato, e non si sa quale. Di molti fornitori il pacchetto non
        conosce la produzione: la dice solo ``base_url``."""
        typed, declared = _parse(self._account_url), _parse(self._declared)
        if typed is None or declared is None or any(
                known.contains(typed) for known in self._test_addresses()):
            return
        if any(typed.overlaps(twin) for twin in _twins(declared)):
            raise unavailable(
                self._label(), self.preset,
                f"sandbox_base_url {shown_address(self._declared)!r} è lo stesso indirizzo di base_url, che è "
                "quello della produzione. Se è davvero quello di prova, togliere base_url.", declare=False)

    def _refuse_unreadable(self, url: str, field: str) -> None:
        """Un indirizzo scritto a metà, o in chiaro accanto a una credenziale, farebbe fallire
        ogni invio: lo si dice adesso, a chi lo sta scrivendo."""
        try:
            Address.parse(url)
        except ValueError as exc:
            raise ProviderConfigError(
                f"{self._label()}: {field} {shown_address(url)!r} non è un indirizzo da usare così com'è "
                f"({exc}). Scriverlo per intero, con https:// e senza nome utente né password.") from None
        if self.config.api_key or self.config.password or self.config.extra.get("client_secret"):
            require_tls(url)

    def _refuse_test(self, url: str, field: str, test: str | None) -> None:
        address = _parse(url)
        if address is None:
            return
        known = self._test_addresses(test)
        if field == "base_url" and self._declared:
            known += [a for a in [_parse(self._declared)] if a is not None]
        if any(a.contains(address) for a in known):
            raise ProviderConfigError(
                f"{self._label()}: environment='production' con un indirizzo di prova ({field} "
                f"{shown_address(url)!r}). Il documento non sarebbe vero: togliere {field} o usare "
                "environment='sandbox'.")

    # ── la connessione ─────────────────────────────────────────────────

    @property
    def inner(self) -> Wire:
        """Il filo sotto i controlli: la rete, quello passato o il simulatore."""
        if self._inner is None:
            self._inner = self._open_inner()
        return self._inner

    def _open_inner(self) -> Wire:
        given = self.config.wire
        if self.environment is not Environment.SIMULATOR:
            return given or NETWORK
        if given is not None:
            if not getattr(given, "simulated", False):
                raise ProviderConfigError(
                    f"{self.name}: environment='simulator' con un filo che apre connessioni vere. "
                    "Togliere wire, o passarne uno simulato.")
            return given
        if self._declared and is_loopback(self._declared):
            return NETWORK  # un simulatore su questa macchina, e solo quello
        # Le fatture d'esempio che arrivano sono intestate all'azienda di chi prova.
        whose = {"company_id": self.config.company_id} if self.config.company_id else {}
        return _simulator_wire(self._described(), str(self.config.extra.get("scenario") or "auto"), **whose)

    def _described(self) -> ProviderPreset:
        """Il fornitore da simulare, con l'``extra`` usato davvero."""
        from .presets.model import ProviderPreset

        served = self._cls.preset_transports
        transport = self._cls.name if self._cls.name in served or not served else served[0]
        if self.preset is not None:
            return replace(self.preset, transport=transport, extra=dict(self.config.extra))
        return ProviderPreset(key=self.name.lower(), name=self.name, countries=("EU",),
                              transport=transport, extra=dict(self.config.extra))

    @property
    def wire(self) -> Wire:
        """Il filo dell'adattatore: ogni connessione passa dai controlli."""
        return GuardedWire(self)

    def guard(self, client: Any) -> GuardedClient:
        """Un client passato da fuori, sotto gli stessi controlli."""
        if self.environment is Environment.SIMULATOR:
            raise ProviderConfigError(
                f"{self.name}: un client HTTP proprio e environment='simulator' non vanno insieme: "
                "il simulatore apre lui le connessioni.")
        return GuardedClient(client, self)

    def emit(self, event: RequestEvent) -> None:
        """L'evento di una richiesta, a chi tiene i log."""
        deliver(event, self.config.on_request)

    def private_values(self) -> tuple[str, ...]:
        """I dati della configurazione che possono comparire in un percorso."""
        return tuple(v for v in (self.config.company_id, self.config.username) if v)

    def check(self, url: str) -> None:
        """L'indirizzo di una richiesta che sta per partire è ammesso."""
        self._ask_process()
        self._opened = True
        if self.environment is Environment.PRODUCTION or self.legacy:
            return
        try:
            address = Address.parse(url)
        except ValueError as exc:
            raise SandboxUnavailable(f"{self._label()}: l'indirizzo {shown_address(url)!r} non si legge in un modo "
                                     f"solo ({exc}): la richiesta non è partita.") from None
        if self.environment is Environment.SIMULATOR and address.host.endswith("." + SIMULATOR_DOMAIN):
            return
        if self.environment is Environment.SANDBOX:
            self.check_credentials()
        if not any(allowed.contains(address) for allowed in self._allowed):
            raise unavailable(
                self._label(), self.preset,
                f"la richiesta andava a {address}, che non è un indirizzo di prova: non è partita.")

    def check_host(self, url: str, headers: Any) -> None:
        """In prova l'intestazione ``Host`` è quella dell'indirizzo: dietro lo
        stesso ingresso è lei a dire se una richiesta va alla prova o alla
        produzione."""
        if self.environment is not Environment.SANDBOX or self.legacy or not headers:
            return
        going = Address.parse(url)
        for name, value in headers.items() if hasattr(headers, "items") else headers:
            if _text(name).strip().lower() != "host":
                continue
            named = _parse(f"{going.scheme}://{_text(value).strip()}")
            if named is None or (named.host, named.port) != (going.host, going.port):
                raise unavailable(
                    self._label(), self.preset,
                    f"la richiesta va a {going.host} con l'intestazione Host {_text(value)!r}, che può "
                    "portarla altrove: non è partita.", declare=False)

    def _ask_process(self) -> None:
        """L'interruttore del processo può essere arrivato dopo la costruzione.
        Un indirizzo di cui non si sa niente vale come la produzione."""
        resolve_environment(self.environment if self.known else Environment.PRODUCTION)

    def mail_host(self, host: str) -> str:
        """Il server di posta da chiamare: nel simulatore, un nome che non esiste."""
        if self.environment is not Environment.SIMULATOR or host.endswith("." + SIMULATOR_DOMAIN):
            return host
        return f"{host}.{SIMULATOR_DOMAIN}"

    def check_mail(self, host: str) -> None:
        """Il server di posta di una connessione che sta per aprirsi."""
        self._ask_process()
        self._opened = True
        if self.environment is Environment.PRODUCTION:
            return
        if self.environment is Environment.SIMULATOR and self.inner.simulated:
            return
        raise unavailable(self._label(), self.preset,
                          f"la posta non ha un ambiente di prova: {host} non è stato chiamato.",
                          declare=False)


def _simulator_wire(preset: ProviderPreset, scenario: str, **options: str) -> Wire:
    """Il simulatore di questo pacchetto, caricato solo quando serve."""
    from importlib import import_module

    try:
        factory = getattr(import_module("einvoice.simulator"), "simulated_wire", None)
    except ModuleNotFoundError as exc:
        if exc.name != "einvoice.simulator":
            raise  # una dipendenza sua che manca: il nome giusto è il suo
        factory = None
    if factory is None:
        raise ProviderConfigError(
            "environment='simulator': il modulo einvoice.simulator non c'è in questa "
            "installazione. Reinstallare einvoice, oppure passare un filo simulato con wire=.")
    wire: Wire = factory(preset, scenario=scenario, **options)
    if not wire.simulated:
        raise ProviderConfigError("einvoice.simulator ha restituito un filo che apre connessioni vere.")
    return wire
