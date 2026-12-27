"""La forma di un preset e i modi di dichiararne l'ambiente di prova."""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field, replace
from typing import Any

from ...errors import ProviderConfigError
from .._legacy import address_and_shape, is_legacy
from ..base import ACCESS_CREDENTIALS, TransportConfig
from ..environment import Environment, is_test, resolve_environment
from ..events import RequestListener
from ..wire import Wire
from .facts import (
    INBOX_PLACEHOLDERS,
    NOTIFICATION_MODES,
    RATE_PERIODS,
    WEBHOOK_ALGORITHMS,
    AccessCheck,
    DocumentLookup,
    EvidenceCalls,
    IdempotencyKey,
    InboxCalls,
    RateLimit,
    ResponseCalls,
    SandboxCredential,
    WebhookSignature,
)

__all__ = [
    "ProviderPreset", "SANDBOX_STATUSES", "SANDBOX_ACCESS", "PROVIDER_KINDS", "SANDBOX_CHECKED_ON",
    "NOTIFICATION_MODES", "WEBHOOK_ALGORITHMS", "RATE_PERIODS",
    "SandboxCredential", "WebhookSignature", "RateLimit", "IdempotencyKey", "AccessCheck",
    "DocumentLookup", "InboxCalls", "EvidenceCalls", "ResponseCalls", "INBOX_PLACEHOLDERS",
]

#: Whether a platform has a test environment, as its own documentation says.
#:
#: The products embedding this package show an «ambiente di prova» switch, and
#: an operator who flips it believes nothing real leaves the building. These
#: values say what makes that true for each platform, and every one of them
#: other than ``unknown`` was read on the platform's own documentation on the
#: day in :attr:`ProviderPreset.sandbox_verified_on`:
#:
#: ``public``
#:     a test environment at a published address (:attr:`ProviderPreset.sandbox_url`):
#:     ``sandbox=True`` connects there.
#: ``credentials``
#:     a test environment on the same address, selected by a test credential
#:     (a key prefixed ``ik_test_``) or by a parameter of the request
#:     (:attr:`ProviderPreset.sandbox_credential`).
#: ``private``
#:     a test environment that exists, at an address handed over with the
#:     account, the contract or the accreditation: the caller passes it as
#:     ``sandbox_base_url``.
#: ``none``
#:     the documentation says there is none: every document sent is real, and a
#:     test does not start.
#: ``unknown``
#:     nothing published either way. Not "none": ask the vendor. A test does not
#:     start until the caller passes the address the vendor gave.
SANDBOX_STATUSES = {
    "public": "Ambiente di prova a un indirizzo pubblicato",
    "credentials": "Ambiente di prova scelto dalla credenziale, stesso indirizzo",
    "private": "Ambiente di prova a un indirizzo fornito con l'account o l'accreditamento",
    "none": "Nessun ambiente di prova: ogni invio è reale",
    "unknown": "Non documentato pubblicamente",
}

#: How the test environment is obtained, where the documentation says it.
SANDBOX_ACCESS = {
    "open": "Aperto a tutti, senza registrazione",
    "signup": "Registrazione libera e gratuita",
    "request": "Su richiesta al fornitore, con l'account o il contratto",
    "accreditation": "Riservato ai canali accreditati presso l'autorità",
    "membership": "Riservato ai membri della rete (certificati di prova)",
}


#: What kind of thing a platform *is*. With sixty-odd entries a flat list stops
#: being navigable, and the kinds differ in ways that change the integration:
#: an access point routes a document you rendered, a national portal imposes its
#: own syntax, an accounting platform owns the invoice's whole life.
PROVIDER_KINDS = {
    "access_point": "Peppol Access Point / rete di interscambio",
    "sdi_intermediary": "Intermediario SdI (Italia)",
    "national_portal": "Portale nazionale obbligatorio",
    "accounting_platform": "Gestionale / piattaforma di contabilità",
    "compliance_suite": "Suite di compliance fiscale multi-paese",
}


@dataclass(frozen=True)
class ProviderPreset:
    """How to talk to one e-invoicing platform."""

    key: str
    name: str
    #: Markets served, most relevant first. ``"EU"`` / ``"global"`` for
    #: aggregators that are not tied to one country.
    countries: tuple[str, ...]
    #: Key in the transport registry (``hub``, ``aruba``, ``peppol``, …).
    transport: str
    #: One of :data:`PROVIDER_KINDS`.
    kind: str = "access_point"
    #: Renderer to pair with it — sending FatturaPA to a Peppol AP is a
    #: rejection, and vice versa.
    renderer: str = "ubl"
    #: Credential keys the caller must supply.
    credentials: tuple[str, ...] = ("api_key",)
    #: What the platform offers. ``receive`` means it can hand you inbound
    #: documents — increasingly the half that is mandatory. What this package does
    #: with it is :attr:`operations`.
    supports: tuple[str, ...] = ("send", "status")
    base_url: str | None = None
    sandbox_url: str | None = None
    docs_url: str = ""
    extra: dict = field(default_factory=dict)
    #: See the module docstring — this is the honest bit.
    endpoints_verified: bool = False
    notes: str = ""
    #: Facts about getting in the door that no credential tuple reveals:
    #: ``contract`` (credentials come with a signature, not a signup form),
    #: ``oauth2`` (register an application, not a static key), ``certificate``
    #: (the connection itself needs a qualified certificate). Read by
    #: :mod:`einvoice.onboarding` to build the setup guide; see
    #: :data:`~einvoice.onboarding.SETUP_FLAGS`.
    setup_flags: tuple[str, ...] = ()
    #: Set when the channel accepts ONLY a syntax this package does not
    #: generate: a national one, or one of its own (``"cXML"``).
    #: Stated as a field rather than left inside ``notes`` because it is the
    #: one fact that decides whether the preset is usable at all, and a warning
    #: only an Italian reader can find is a warning that gets missed.
    incompatible_national_format: str | None = None
    #: How a human delivers the document when there is **no API to call**:
    #: ``"portal"`` (upload it yourself), ``"pec"`` (certified email),
    #: ``"app"`` (open it in a desktop program).
    #:
    #: Some of the most widely used Italian channels are in this category — the
    #: Agenzia delle Entrate portal, the SdI PEC address, AssoInvoice — and
    #: every one of them is a channel a real business actually uses. Dressing
    #: them up as REST presets would have produced three entries that look
    #: integrated and fail on first use; leaving them out would have pretended
    #: the free official channel does not exist. So they run on
    #: :class:`~einvoice.transport.file_export.FileExportTransport`: the package
    #: still produces the correct FatturaPA under the right SdI filename, and
    #: the guide says who carries it the last mile.
    #:
    #: Presets in this mode collect **no credentials at all** and cannot report
    #: status — see :func:`einvoice.onboarding.setup_steps`.
    manual_delivery: str | None = None
    #: Where the document has to be delivered by hand: a PEC address, a portal
    #: URL. Rendered into the manual-delivery step.
    delivery_target: str | None = None
    #: Step keys (:mod:`einvoice.i18n`) that replace the generic «open an
    #: account, ask for API access, copy the key» opening of the guide, for a
    #: channel whose way in is its own. KSeF has no account to open and no key
    #: to copy from a developer area: the token is generated in the Ministry's
    #: taxpayer application after logging in with a trusted profile or a
    #: qualified signature, and a generic sentence there would send an
    #: operator looking for a page that does not exist.
    guide_steps: tuple[str, ...] = ()
    #: One of :data:`SANDBOX_STATUSES`: whether a test environment exists, as
    #: the platform's own documentation says on :attr:`sandbox_verified_on`.
    sandbox_status: str = "unknown"
    #: Authentication host of the test environment, where it differs from the
    #: API host (Aruba signs in on ``demoauth``, not on ``demows``).
    sandbox_auth_url: str | None = None
    #: One of :data:`SANDBOX_ACCESS`, when the documentation says how.
    sandbox_access: str | None = None
    #: The page the sandbox facts were read on.
    sandbox_source: str = ""
    #: ISO date on which :attr:`sandbox_source` was read. ``None`` for
    #: ``unknown``: nothing was found to date.
    sandbox_verified_on: str | None = None
    #: What the test environment does NOT do (no delivery, simulated receipts,
    #: hourly cycles…), in Italian like :attr:`notes`.
    sandbox_notes: str = ""
    #: La pagina ufficiale dove si chiede o si apre l'accesso di prova.
    sandbox_signup_url: str = ""
    #: Come si riconosce una credenziale di prova. ``None`` = la
    #: documentazione non dà un segno.
    sandbox_credential: SandboxCredential | None = None
    #: Host dell'accesso in produzione, quando non è quello dell'API.
    auth_url: str | None = None
    #: Il giorno in cui è stata letta la documentazione del fornitore.
    docs_verified_on: str | None = None
    #: La pagina sullo stato del servizio (interruzioni, manutenzioni).
    service_status_url: str = ""
    #: La pagina che elenca gli stati di un documento.
    document_states_url: str = ""
    #: Una di :data:`NOTIFICATION_MODES`: come si viene a sapere l'esito.
    notifications: str = "unknown"
    #: La pagina delle notifiche.
    webhook_docs_url: str = ""
    #: Come si verifica una notifica. ``None`` = nessuna firma documentata.
    webhook_signature: WebhookSignature | None = None
    #: I limiti di frequenza documentati.
    rate_limits: tuple[RateLimit, ...] = ()
    #: Dove mettere la chiave di idempotenza, se il fornitore la documenta.
    idempotency: IdempotencyKey | None = None
    #: Una chiamata di sola lettura che prova l'accesso.
    access_check: AccessCheck | None = None
    #: Come si cerca un documento già inviato.
    document_lookup: DocumentLookup | None = None
    #: Come si leggono i documenti ricevuti.
    inbox: InboxCalls | None = None
    #: Come si scaricano le prove di un documento inviato.
    evidence: EvidenceCalls | None = None
    #: Come si risponde a una fattura.
    responses: ResponseCalls | None = None
    #: Che cosa manca, in italiano, quando il contratto è pubblico e l'hub non lo
    #: sa parlare: «l'invio è in due chiamate». Come con
    #: :attr:`incompatible_national_format`, il trasporto non parte finché chi
    #: chiama non porta la sua forma (:meth:`require_contract`).
    missing_adapter: str = ""

    def __post_init__(self) -> None:
        if self.sandbox_status not in SANDBOX_STATUSES:
            raise ValueError(f"{self.key}: sandbox_status {self.sandbox_status!r} sconosciuto")
        if self.notifications not in NOTIFICATION_MODES:
            raise ValueError(f"{self.key}: notifications {self.notifications!r} sconosciuto")

    @property
    def has_sandbox(self) -> bool:
        """A test environment exists, by the platform's own documentation."""
        return bool(self.sandbox_url) or self.sandbox_status in ("public", "credentials", "private")

    @property
    def sandbox_switches_host(self) -> bool:
        """Whether a test goes to an address of its own, known in advance.

        Only ``public`` does. Everywhere else the «ambiente di prova» switch
        of a settings page needs something more (:attr:`sandbox_needs`):
        without it ``environment="sandbox"`` sends nothing, and ``sandbox=True``
        alone sends a real document.
        """
        return bool(self.sandbox_url)

    @property
    def sandbox_needs(self) -> str | None:
        """Che cosa serve, oltre all'interruttore, perché una prova parta.

        ``None``
            niente: l'indirizzo di prova è pubblico, la prova la sceglie un
            parametro che aggiunge il trasporto, o il canale non trasmette;
        ``"test_credential"``
            una credenziale di prova, che si riconosce dal prefisso;
        ``"confirmation"``
            credenziali, o un account, dichiarati di prova
            (``confirm_test_credentials=True``);
        ``"address"``
            l'indirizzo di prova avuto dal fornitore (``sandbox_base_url``);
        ``"simulator"``
            il fornitore non ha prove: resta ``environment="simulator"``.
        """
        if self.transport == "file" or self.sandbox_url:
            return None
        if self.sandbox_status == "credentials":
            mark = self.sandbox_credential
            if mark is None or mark.confirm:
                return "confirmation"
            return "test_credential" if mark.prefix else None
        return "simulator" if self.sandbox_status == "none" else "address"

    @property
    def country(self) -> str:
        """Primary market. Kept because it reads better at a call site than
        ``countries[0]`` and most presets serve exactly one."""
        return self.countries[0]

    @property
    def needs_base_url(self) -> bool:
        """True when the account's host is not knowable in advance.

        Always False for a manual channel: there is no host, and asking an
        operator for the API URL of a PEC address is asking a question with no
        answer.
        """
        return (self.base_url is None and self.manual_delivery is None
                and self.transport not in _HOSTLESS_TRANSPORTS)

    @property
    def has_host(self) -> bool:
        """False for a channel that talks to no HTTP host (PEC, files)."""
        return self.transport not in _HOSTLESS_TRANSPORTS

    @property
    def is_manual(self) -> bool:
        """No API to call — the package produces the file, a human delivers it."""
        return self.manual_delivery is not None

    def serves(self, country_code: str) -> bool:
        """Whether this platform covers a country, directly or as an aggregator."""
        code = (country_code or "").upper()
        return code in self.countries or bool({"EU", "global"} & set(self.countries))

    @property
    def operations(self) -> frozenset[str]:
        """Ciò che questo pacchetto sa fare qui, fra le chiavi di
        :data:`~einvoice.transport.inbound.OPERATIONS`. :attr:`supports` dice ciò che
        offre il fornitore, che può essere di più."""
        from ..registry import class_for

        return class_for(self.transport, TransportConfig(name=self.key)).operations_for(self, self.extra)

    def own_upload(self, extra: Mapping[str, Any]) -> bool:
        """``extra`` porta un ``upload_path`` che non è quello del preset: come si manda un
        documento lo dice chi chiama."""
        return extra.get("upload_path") not in (None, "", self.extra.get("upload_path"))

    def contract_gap(self, extra: Mapping[str, Any]) -> str:
        """Perché l'hub non saprebbe consegnare niente a questo fornitore, o
        vuoto. ``extra`` è quello di chi chiama: con un ``upload_path`` suo la
        forma della richiesta la decide lui (:meth:`own_upload`)."""
        if self.transport != "hub" or self.own_upload(extra):
            return ""
        if self.missing_adapter:
            return f"questo pacchetto non sa ancora inviare a questo fornitore: {self.missing_adapter}"
        if self.incompatible_national_format:
            return f"il canale accetta solo {self.incompatible_national_format}, che questo pacchetto non genera"
        return ""

    def require_contract(self, extra: Mapping[str, Any]) -> None:
        """Rifiuta un hub che non saprebbe consegnare niente (:meth:`contract_gap`).

        :raises ProviderConfigError: con ciò che manca e la documentazione.
        """
        why = self.contract_gap(extra)
        if not why:
            return
        raise ProviderConfigError(
            f"{self.name}: {why}." + (f" Documentazione: {self.docs_url}." if self.docs_url else "")
            + " Chi ha un documento e una richiesta suoi dichiara dove vanno con extra['upload_path']; "
            "environment='simulator' prova tutto il resto.")

    def config(self, *, sandbox: bool = True, environment: Environment | str | None = None,
               sandbox_base_url: str | None = None, confirm_test_credentials: bool = False,
               wire: Wire | None = None, on_request: RequestListener | None = None,
               **credentials: Any) -> TransportConfig:
        """Build a :class:`TransportConfig`, checking the caller supplied what
        this platform actually needs.

        Failing here — with the missing key named — beats failing inside an
        HTTP call with a 401 that could mean anything.

        ``environment`` è ``production``, ``sandbox`` o ``simulator``, e se si può
        usare davvero lo decide il trasporto; ``test`` diventa qui uno degli ultimi due
        (:mod:`einvoice.transport.trial`). Con il solo ``sandbox`` tutto va come nella
        0.12 (:mod:`einvoice.transport._legacy`).
        """
        if environment is None and sandbox is not False and wire is not None and wire.simulated:
            environment = Environment.SIMULATOR
        if is_test(environment):
            from ..registry import class_for
            from ..trial import settle

            wanted = self._asked(credentials, environment=environment, wire=wire,
                                 sandbox_base_url=sandbox_base_url,
                                 confirm_test_credentials=confirm_test_credentials)
            asked, _ = settle(class_for(self.transport, wanted), self, wanted)
            environment, wire, credentials["base_url"] = asked.environment, asked.wire, asked.base_url
        given = TransportConfig(
            name=self.key, sandbox=sandbox, extra=credentials.get("extra") or {},
            environment=environment, wire=wire, sandbox_base_url=sandbox_base_url,  # type: ignore[arg-type]
            confirm_test_credentials=confirm_test_credentials, on_request=on_request)
        if is_legacy(given):
            base_url, extra = address_and_shape(self, credentials, sandbox=bool(sandbox))
        else:
            base_url, extra = self._for_environment(given, credentials)
        return self._filled(given, base_url, extra, credentials)

    def _asked(self, credentials: Mapping[str, Any], *, environment: Environment | str | None = None,
               sandbox: bool = True, sandbox_base_url: str | None = None, wire: Wire | None = None,
               confirm_test_credentials: bool = False, scenario: str | None = None) -> TransportConfig:
        """Ciò che è stato chiesto, com'è scritto: senza controlli né valori di serie."""
        extra = dict(credentials.get("extra") or {})
        for name in self.credentials:
            if name not in _CONFIG_FIELDS and credentials.get(name):
                extra.setdefault(name, credentials[name])
        if scenario is not None:
            extra["scenario"] = scenario
        return TransportConfig(
            name=self.key, base_url=credentials.get("base_url"), api_key=credentials.get("api_key"),
            username=credentials.get("username"), password=credentials.get("password"),
            company_id=credentials.get("company_id"), extra=extra, sandbox=sandbox, wire=wire,
            environment=environment, sandbox_base_url=sandbox_base_url,  # type: ignore[arg-type]
            confirm_test_credentials=confirm_test_credentials)

    def _for_environment(self, config: TransportConfig,
                         credentials: dict[str, Any]) -> tuple[str | None, dict[str, Any]]:
        """L'indirizzo e l'``extra`` per un ambiente chiesto per nome, che qui
        finisce scritto in ``config``."""
        self.refuse_unknown(credentials)
        named = config.environment is not None
        chosen = resolve_environment(config.environment, None if named and config.sandbox else config.sandbox)
        if chosen is not Environment.SIMULATOR:
            self.require_contract(credentials.get("extra") or {})
        testing = chosen is Environment.SANDBOX
        base_url = credentials.pop("base_url", None) or (
            self.sandbox_url if testing and self.sandbox_url else self.base_url
        )
        missing = [] if chosen is Environment.SIMULATOR else self.missing_credentials(
            credentials, base_url=base_url or (config.sandbox_base_url if testing else None))
        if missing:
            raise self.missing_error(missing)
        extra = {**self.extra, **(credentials.pop("extra", None) or {})}
        if testing and self.sandbox_auth_url and base_url == self.sandbox_url:
            # The test API and the test login go together: a demo API host
            # behind a production login is a token the demo host refuses.
            extra.setdefault("auth_url", self.sandbox_auth_url)
        # Il nome resta com'è stato chiesto: ``None`` vuol dire che l'ha deciso
        # ``sandbox``, e il trasporto rifà lo stesso ragionamento.
        config.environment, config.sandbox = (chosen if named else None), chosen is not Environment.PRODUCTION
        return base_url, extra

    def _filled(self, config: TransportConfig, base_url: str | None, extra: dict[str, Any],
                credentials: Mapping[str, Any]) -> TransportConfig:
        """``config`` con l'indirizzo e le credenziali. Those that are not one of
        the config's own fields (the SMTP and IMAP hosts of a PEC mailbox)
        travel in ``extra``, where the transport that declared them reads them."""
        for key in self.credentials:
            if key not in _CONFIG_FIELDS and credentials.get(key) is not None:
                extra.setdefault(key, credentials[key])
        return replace(
            config, base_url=base_url, extra=extra, api_key=credentials.get("api_key"),
            username=credentials.get("username"), password=credentials.get("password"),
            company_id=credentials.get("company_id"), timeout=float(credentials.get("timeout", 30.0)))

    def to_dict(self) -> dict[str, Any]:
        """La scheda del fornitore, per JSON: che cosa si sa e dove è scritto."""
        def fact(value: Any) -> dict[str, Any] | None:
            return asdict(value) if value is not None else None

        return {
            "key": self.key, "name": self.name, "countries": list(self.countries), "kind": self.kind,
            "transport": self.transport, "renderer": self.renderer, "supports": list(self.supports),
            "operations": sorted(self.operations),
            "credentials": list(self.credentials), "needs_base_url": self.needs_base_url,
            "base_url": self.base_url, "auth_url": self.auth_url, "sandbox_url": self.sandbox_url,
            "endpoints_verified": self.endpoints_verified,
            "docs": self.docs_url, "docs_verified_on": self.docs_verified_on,
            "extra_defaults": self.extra, "setup_flags": list(self.setup_flags),
            "incompatible_national_format": self.incompatible_national_format,
            "missing_adapter": self.missing_adapter or None, "notes": self.notes,
            "sandbox": {
                "status": self.sandbox_status, "url": self.sandbox_url, "auth_url": self.sandbox_auth_url,
                "access": self.sandbox_access, "signup_url": self.sandbox_signup_url or None,
                "needs": self.sandbox_needs, "credential": fact(self.sandbox_credential),
                "source": self.sandbox_source or None, "verified_on": self.sandbox_verified_on,
                "notes": self.sandbox_notes or None,
            },
            "notifications": self.notifications, "webhook_docs_url": self.webhook_docs_url or None,
            "webhook_signature": fact(self.webhook_signature),
            "rate_limits": [asdict(limit) for limit in self.rate_limits],
            "idempotency": fact(self.idempotency), "access_check": fact(self.access_check),
            "document_lookup": fact(self.document_lookup), "inbox": fact(self.inbox),
            "evidence": fact(self.evidence), "responses": fact(self.responses),
            "service_status_url": self.service_status_url or None,
            "document_states_url": self.document_states_url or None,
        }

    def refuse_unknown(self, given: Mapping[str, Any]) -> None:
        """Ferma un argomento che nessuno leggerebbe.

        Ignorarlo è pericoloso: con ``sandbox=False, enviroment="simulator"`` il
        documento sarebbe vero, e chi ha scritto la riga lo crederebbe una prova.
        Una credenziale di un altro fornitore si ignora: la pagina delle
        impostazioni di un prodotto le passa tutte.
        """
        unknown = self.unread(given)
        if unknown:
            raise ProviderConfigError(
                f"{self.name}: argomento sconosciuto: {', '.join(unknown)}. L'ambiente si sceglie con "
                f"environment, un'opzione dell'adattatore si passa dentro extra e le credenziali di questo "
                f"fornitore sono: {', '.join(self.credentials) or 'nessuna'}.")

    def unread(self, given: Mapping[str, Any]) -> list[str]:
        """Gli argomenti che nessun fornitore legge."""
        from . import PROVIDER_PRESETS  # i preset importano questo modulo

        known = _CONFIG_FIELDS.union({"extra"}, self.credentials,
                                     *(preset.credentials for preset in PROVIDER_PRESETS.values()))
        return [name for name, value in given.items() if value is not None and name not in known]

    def missing_error(self, missing: Iterable[str]) -> ProviderConfigError:
        """L'errore che nomina ciò che manca e dove è documentato."""
        return ProviderConfigError(
            f"{self.name}: credenziali mancanti: {', '.join(sorted(set(missing)))}. "
            f"Richieste: {', '.join(self.credentials)}"
            + ("" if not self.needs_base_url else " + base_url del tuo account")
            + (f". Documentazione: {self.docs_url}" if self.docs_url else ""))

    def missing_credentials(self, credentials: Mapping[str, Any], *, base_url: str | None = None) -> list[str]:
        """Ciò che questa piattaforma vuole e ``credentials`` non ha.

        Quelle che non sono campi della configurazione valgono anche dentro
        ``extra``. Un token già emesso (``api_key``) vale per l'accesso di chi lo
        rilascia con OAuth 2.0.
        """
        extra = credentials.get("extra") or {}
        has_token = credentials.get("api_key") and {**self.extra, **extra}.get("auth_scheme") == "oauth2"
        missing = [c for c in self.credentials
                   if not (credentials.get(c) or (c not in _CONFIG_FIELDS and extra.get(c)))
                   and not (has_token and c in ACCESS_CREDENTIALS)]
        if self.needs_base_url and not base_url:
            missing.append("base_url")
        return missing


#: Transports that talk to no HTTP host: asking for a base URL there is asking
#: a question with no answer (a PEC mailbox has an SMTP and an IMAP server).
_HOSTLESS_TRANSPORTS = frozenset({"pec", "file"})

#: :class:`TransportConfig` fields a credential can fill directly.
_CONFIG_FIELDS = frozenset({"api_key", "username", "password", "company_id", "base_url", "timeout"})

#: The day the test-environment facts below were read on the vendors' pages.
SANDBOX_CHECKED_ON = "2026-12-08"

#: Specifiche tecniche relative al Sistema di Interscambio, versione 1.8.4 (in
#: vigore dal 15/05/2026), §3.1.1: la fonte delle regole della PEC.
_SDI_SPEC_SOURCE = ("https://www.fatturapa.gov.it/export/documenti/"
                    "Specifiche-tecniche-relative-al-Sistema-di-Interscambio-versione-1.8.4.pdf")
_PEC_NO_SANDBOX = ("SdI non ha un ambiente di prova per la PEC: ogni messaggio a "
                   "sdi01@pec.fatturapa.it o all'indirizzo assegnato è una "
                   "trasmissione vera. L'ambiente di test esiste solo per i canali "
                   "accreditati SdICoop e SDIFTP. Si prova col simulatore del pacchetto.")


def _hub(key, name, countries, *, kind="access_point", creds=("api_key",), docs="",
         extra=None, renderer="ubl", base_url=None, supports=("send", "status"),
         notes="", setup_flags=(), national_format=None, sandbox=None,
         endpoints_verified: bool = False, **facts: Any) -> ProviderPreset:
    """A preset running on the configurable REST hub — the honest default for a
    platform whose exact paths we have not called ourselves.

    ``sandbox`` carries the test-environment facts (see :func:`_sandbox`);
    ``facts`` sono gli altri campi di :class:`ProviderPreset`, per nome
    (``rate_limits=``, ``webhook_signature=``, ``docs_verified_on=``…).
    ``endpoints_verified=True`` solo per un contratto pubblico seguito per
    intero, con la prova che ne ricostruisce le richieste.
    """
    return ProviderPreset(
        key=key, name=name,
        countries=(countries,) if isinstance(countries, str) else tuple(countries),
        transport="hub", kind=kind, renderer=renderer, credentials=creds,
        supports=tuple(supports), base_url=base_url, docs_url=docs,
        extra=extra or {}, endpoints_verified=endpoints_verified, notes=notes,
        setup_flags=tuple(setup_flags), incompatible_national_format=national_format,
        **(sandbox or {}), **facts,
    )


def _sandbox(status: str, *, source: str, url: str | None = None, auth_url: str | None = None,
             access: str | None = None, notes: str = "",
             verified_on: str = SANDBOX_CHECKED_ON, signup_url: str = "",
             credential: SandboxCredential | None = None) -> dict:
    """The test-environment fields of a preset, read on ``source``.

    Refuses the combinations that would make a preset lie: a ``public``
    sandbox without its address, an address for anything else, and the mark of
    a test credential where the credential decides nothing.
    """
    if status not in SANDBOX_STATUSES:
        raise ValueError(f"stato dell'ambiente di prova sconosciuto: {status!r}")
    if access is not None and access not in SANDBOX_ACCESS:
        raise ValueError(f"accesso all'ambiente di prova sconosciuto: {access!r}")
    if (status == "public") != bool(url):
        raise ValueError(f"{status!r}: l'indirizzo di prova c'è solo per 'public'")
    if not source:
        raise ValueError("un ambiente di prova dichiarato vuole la sua fonte")
    if credential is not None and status == "none":
        raise ValueError("'none' non ha credenziali di prova")
    return {
        "sandbox_status": status, "sandbox_url": url, "sandbox_auth_url": auth_url,
        "sandbox_access": access, "sandbox_source": source,
        "sandbox_verified_on": verified_on, "sandbox_notes": notes,
        "sandbox_signup_url": signup_url, "sandbox_credential": credential,
    }


def _manual(key, name, countries, *, kind, mode, target=None, docs="",
            renderer="fatturapa", notes="", sandbox=None, **facts: Any) -> ProviderPreset:
    """A channel with **no API**, run on the file-export transport.

    The three biggest ones in Italy are in this shape — the Agenzia delle
    Entrate portal, the SdI PEC address, AssoInvoice — and pretending any of
    them speaks REST would have shipped presets that fail on first use. Here
    the package does the part it can do correctly (a valid FatturaPA under the
    filename SdI expects) and the guide names who carries it the rest of the
    way.
    """
    return ProviderPreset(
        key=key, name=name,
        countries=(countries,) if isinstance(countries, str) else tuple(countries),
        transport="file", kind=kind, renderer=renderer,
        credentials=(), supports=("send",), docs_url=docs,
        endpoints_verified=False, notes=notes,
        manual_delivery=mode, delivery_target=target,
        **(sandbox or {}), **facts,
    )
