"""Named presets for e-invoicing platforms — Fiscozen, Storecove, Chorus Pro, …

A :class:`~einvoice.transport.base.Transport` needs a base URL, an auth scheme
and a set of field names. Working those out for each vendor is the tedious part
of an integration, and getting one wrong fails at the worst moment. A preset
records that knowledge once:

    from einvoice.transport import transport_for_provider

    t = transport_for_provider("fiscozen", api_key="…",
                               base_url="https://…")   # per-account host
    await t.transmit(rendered, invoice)

Each preset states which **renderer** to pair with it, which **credentials** it
needs, and — the field that matters most — whether its endpoints are
:attr:`~ProviderPreset.endpoints_verified`.

**Why that flag exists.** Most of these vendors publish their API contract only
to account holders, and several change paths between plan tiers. Shipping a
confident-looking URL for an endpoint nobody here has called would produce a
library that looks integrated and fails on first use, which is worse than one
that says "supply your base_url and check these two field names". So:

``endpoints_verified=True``
    The flow is implemented against a published contract and exercised by the
    package's own tests.
``endpoints_verified=False``
    The *shape* is right — this is the transport and these are the credentials
    — but confirm the paths against your account's documentation before going
    live. ``base_url`` is usually required from you for exactly this reason.

Adding a platform is a dict entry, not a module, whenever it follows the common
"POST base64 XML, poll a document endpoint" REST shape. Write a dedicated
:class:`Transport` only when the flow genuinely differs.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from ..errors import ProviderConfigError
from .base import Transport, TransportConfig
from .registry import get_transport

__all__ = [
    "ProviderPreset",
    "PROVIDER_PRESETS",
    "PROVIDER_KINDS",
    "available_providers",
    "preset_for",
    "transport_for_provider",
    "providers_for_country",
    "providers_of_kind",
    "SANDBOX_STATUSES",
    "SANDBOX_ACCESS",
]


#: Whether a platform has a test environment, as its own documentation says.
#:
#: The products embedding this package show an «ambiente di prova» switch, and
#: an operator who flips it believes nothing real leaves the building. That is
#: true only where the platform documents a test environment AND the switch
#: actually moves the connection there. These values say which case applies,
#: and every one of them other than ``unknown`` was read on the platform's own
#: documentation on the day in :attr:`ProviderPreset.sandbox_verified_on`:
#:
#: ``public``
#:     a test environment at a published address (:attr:`ProviderPreset.sandbox_url`):
#:     ``sandbox=True`` connects there.
#: ``credentials``
#:     a test environment on the same address, selected by a test credential
#:     (a key prefixed ``ik_test_``, a login with ``environment=sandbox``): the
#:     switch cannot do it, the credential does.
#: ``private``
#:     a test environment that exists, at an address handed over with the
#:     account, the contract or the accreditation: the caller passes it as
#:     ``base_url`` while testing.
#: ``none``
#:     the documentation says there is none: every document sent is real.
#: ``unknown``
#:     nothing published either way. Not "none": ask the vendor.
SANDBOX_STATUSES = {
    "public": "Ambiente di prova a un indirizzo pubblicato",
    "credentials": "Ambiente di prova scelto dalla credenziale, stesso indirizzo",
    "private": "Ambiente di prova a un indirizzo fornito con l'account o l'accreditamento",
    "none": "Nessun ambiente di prova: ogni invio è reale",
    "unknown": "Non documentato pubblicamente",
}

#: How the test environment is obtained, where the documentation says it.
SANDBOX_ACCESS = {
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
    #: What the integration can do here. ``receive`` means the platform can
    #: hand you inbound documents — increasingly the half that is mandatory.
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
    #: Set when the channel accepts ONLY a national syntax this package does
    #: not generate — ``"Facturae 3.2.x"`` for FACe.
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

    @property
    def has_sandbox(self) -> bool:
        """A test environment exists, by the platform's own documentation."""
        return bool(self.sandbox_url) or self.sandbox_status in ("public", "credentials", "private")

    @property
    def sandbox_switches_host(self) -> bool:
        """Whether ``sandbox=True`` alone moves the connection to the test
        environment.

        Only ``public`` does. Everywhere else an «ambiente di prova» switch in a
        settings page is a label: with ``credentials`` the test key does the
        switching, with ``private`` the test address has to be typed in, and
        with ``none`` / ``unknown`` the documents go to production. A product
        should say that next to the switch rather than let the operator find
        out from a real invoice.
        """
        return bool(self.sandbox_url)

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

    def config(self, *, sandbox: bool = True, **credentials) -> TransportConfig:
        """Build a :class:`TransportConfig`, checking the caller supplied what
        this platform actually needs.

        Failing here — with the missing key named — beats failing inside an
        HTTP call with a 401 that could mean anything.
        """
        missing = [c for c in self.credentials if not credentials.get(c)]
        base_url = credentials.pop("base_url", None) or (
            self.sandbox_url if sandbox and self.sandbox_url else self.base_url
        )
        if self.needs_base_url and not base_url:
            missing.append("base_url")
        if missing:
            raise ProviderConfigError(
                f"{self.name}: credenziali mancanti: {', '.join(sorted(set(missing)))}. "
                f"Richieste: {', '.join(self.credentials)}"
                + ("" if not self.needs_base_url else " + base_url del tuo account")
                + (f". Documentazione: {self.docs_url}" if self.docs_url else "")
            )
        merged_extra = {**self.extra, **(credentials.pop("extra", None) or {})}
        if sandbox and self.sandbox_auth_url and base_url == self.sandbox_url:
            # The test API and the test login go together: a demo API host
            # behind a production login is a token the demo host refuses.
            merged_extra.setdefault("auth_url", self.sandbox_auth_url)
        # Credentials that are not one of the config's own fields (the SMTP and
        # IMAP hosts of a PEC mailbox) travel in ``extra``, where the transport
        # that declared them reads them.
        for key in self.credentials:
            if key not in _CONFIG_FIELDS and credentials.get(key) is not None:
                merged_extra.setdefault(key, credentials[key])
        return TransportConfig(
            name=self.key,
            base_url=base_url,
            api_key=credentials.get("api_key"),
            username=credentials.get("username"),
            password=credentials.get("password"),
            company_id=credentials.get("company_id"),
            sandbox=sandbox,
            timeout=float(credentials.get("timeout", 30.0)),
            extra=merged_extra,
        )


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
                   "accreditati SdICoop e SDIFTP. Si prova prima col canale «mock».")


def _hub(key, name, countries, *, kind="access_point", creds=("api_key",), docs="",
         extra=None, renderer="ubl", base_url=None, supports=("send", "status"),
         notes="", setup_flags=(), national_format=None, sandbox=None) -> ProviderPreset:
    """A preset running on the configurable REST hub — the honest default for a
    platform whose exact paths we have not called ourselves.

    ``sandbox`` carries the test-environment facts (see :func:`_sandbox`).
    """
    return ProviderPreset(
        key=key, name=name,
        countries=(countries,) if isinstance(countries, str) else tuple(countries),
        transport="hub", kind=kind, renderer=renderer, credentials=creds,
        supports=tuple(supports), base_url=base_url, docs_url=docs,
        extra=extra or {}, endpoints_verified=False, notes=notes,
        setup_flags=tuple(setup_flags), incompatible_national_format=national_format,
        **(sandbox or {}),
    )


def _sandbox(status: str, *, source: str, url: str | None = None, auth_url: str | None = None,
             access: str | None = None, notes: str = "",
             verified_on: str = SANDBOX_CHECKED_ON) -> dict:
    """The test-environment fields of a preset, read on ``source``.

    Refuses the two combinations that would make a preset lie: a ``public``
    sandbox without its address, and an address for anything else.
    """
    if status not in SANDBOX_STATUSES:
        raise ValueError(f"stato dell'ambiente di prova sconosciuto: {status!r}")
    if access is not None and access not in SANDBOX_ACCESS:
        raise ValueError(f"accesso all'ambiente di prova sconosciuto: {access!r}")
    if (status == "public") != bool(url):
        raise ValueError(f"{status!r}: l'indirizzo di prova c'è solo per 'public'")
    if not source:
        raise ValueError("un ambiente di prova dichiarato vuole la sua fonte")
    return {
        "sandbox_status": status, "sandbox_url": url, "sandbox_auth_url": auth_url,
        "sandbox_access": access, "sandbox_source": source,
        "sandbox_verified_on": verified_on, "sandbox_notes": notes,
    }


def _manual(key, name, countries, *, kind, mode, target=None, docs="",
            renderer="fatturapa", notes="", sandbox=None) -> ProviderPreset:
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
        **(sandbox or {}),
    )


PROVIDER_PRESETS: dict[str, ProviderPreset] = {

    # ══ Italy — SdI intermediaries ═════════════════════════════════════
    "fiscozen": _hub(
        "fiscozen", "Fiscozen", "IT", kind="sdi_intermediary", renderer="fatturapa",
        docs="https://www.fiscozen.it/",
        extra={"upload_path": "/invoices", "content_field": "xml",
               "auth_scheme": "bearer"},
        notes="Piattaforma fiscale per partite IVA individuali: emette verso SdI "
              "per conto del cliente. Il contratto API è riservato ai titolari di "
              "account — chiedere a Fiscozen base_url e nomi dei campi, poi "
              "sovrascriverli in `extra`. Renderizzare FatturaPA, non UBL.",
    ),
    "aruba": ProviderPreset(
        key="aruba", name="Aruba Fatturazione Elettronica", countries=("IT",),
        transport="aruba", kind="sdi_intermediary", renderer="fatturapa",
        credentials=("username", "password"), supports=("send", "status", "notify"),
        base_url="https://ws.fatturazioneelettronica.aruba.it",
        docs_url="https://fatturazioneelettronica.aruba.it/apidoc/docs.html",
        endpoints_verified=True,
        notes="Adapter dedicato: login → upload → stato. Host di autenticazione "
              "separato, override con extra['auth_url']. I servizi web sono per "
              "le utenze Premium (o le utenze base collegate con delega).",
        **_sandbox(
            "public", url="https://demows.fatturazioneelettronica.aruba.it",
            auth_url="https://demoauth.fatturazioneelettronica.aruba.it",
            access="request",
            source="https://fatturazioneelettronica.aruba.it/apidoc/docs.html",
            notes="Ambiente Demo con funzioni equivalenti alla produzione, accessibile "
                  "«solo temporaneamente, tramite uno specifico accreditamento» "
                  "chiesto ad Aruba. Solo in Demo c'è il simulatore SdI: "
                  "POST /services/sdisimulator/notificationOut genera la notifica "
                  "chiesta (NS, MC, AT, RC, NE_EC01, NE_EC02, DT) su una fattura "
                  "caricata, /services/sdisimulator/invoiceIn una fattura passiva "
                  "(ArubaTransport.simulate_sdi_notification).",
        ),
    ),
    "fattureincloud": ProviderPreset(
        key="fattureincloud", name="Fatture in Cloud (TeamSystem)", countries=("IT",),
        transport="fattureincloud_xml", kind="accounting_platform", renderer="fatturapa",
        credentials=("api_key", "company_id"), supports=("send", "status"),
        base_url="https://api-v2.fattureincloud.it",
        docs_url="https://developers.fattureincloud.it/",
        endpoints_verified=True,
        notes="Due integrazioni: 'fattureincloud' costruisce il documento dal "
              "modello, 'fattureincloud_xml' carica la FatturaPA già "
              "renderizzata — preferire la seconda se l'XML è il documento di "
              "riferimento.",
        **_sandbox(
            "none", source="https://developers.fattureincloud.it/docs/developer-account/",
            notes="Nessun ambiente di prova separato e, per ora, nessun account "
                  "sviluppatore: si usa un account standard (il piano Trial, "
                  "estendibile su richiesta durante lo sviluppo) con un'azienda "
                  "finta. L'invio a SdI c'è solo sui piani a pagamento ed è un "
                  "invio vero.",
        ),
    ),
    "zucchetti": ProviderPreset(
        key="zucchetti", name="Zucchetti Digital Hub", countries=("IT",),
        transport="zucchetti", kind="sdi_intermediary", renderer="fatturapa",
        credentials=("api_key",), docs_url="https://www.zucchetti.it/",
        notes="base_url del Digital Hub specifico dell'installazione.",
    ),
    "infocert": _hub(
        "infocert", "InfoCert Legalinvoice HUB", "IT", kind="sdi_intermediary",
        renderer="fatturapa", docs="https://www.infocert.it/",
        extra={"upload_path": "/documents"},
        notes="Hub REST configurabile; confermare i path sul contratto."),
    "notartel": _hub(
        "notartel", "Notartel", "IT", kind="sdi_intermediary", renderer="fatturapa",
        creds=("username", "password"), extra={"auth_scheme": "basic"},
        docs="https://www.notartel.it/",
        notes="Richiede un contratto di intermediazione notarile.",
        setup_flags=("contract",)),
    "wolters_kluwer": _hub(
        "wolters_kluwer", "Wolters Kluwer Fattura SMART", "IT",
        kind="sdi_intermediary", renderer="fatturapa",
        docs="https://www.wolterskluwer.com/it-it",
        notes="Diffuso presso gli studi commercialisti."),
    "agyo": _hub(
        "agyo", "Agyo (TeamSystem)", "IT", kind="sdi_intermediary",
        renderer="fatturapa", docs="https://agyo.io/",
        supports=("send", "status", "receive"),
        notes="Piattaforma TeamSystem; API a contratto.",
        setup_flags=("contract",)),
    "namirial": _hub(
        "namirial", "Namirial", "IT", kind="sdi_intermediary", renderer="fatturapa",
        docs="https://www.namirial.it/",
        notes="Conservazione a norma inclusa nell'offerta."),
    "openapi_it": _hub(
        "openapi_it", "OpenAPI.it Fatturazione", "IT", kind="sdi_intermediary",
        renderer="fatturapa", base_url="https://sdi.openapi.it",
        docs="https://console.openapi.com/apis/sdi/documentation",
        supports=("send", "status", "receive"),
        # Dal contratto OpenAPI pubblicato (sdi.openapi.json, letto l'08/12/2026):
        # POST /invoices vuole l'XML così com'è (application/xml), non un JSON
        # con il base64; GET /invoices/{uuid} dice lo stato in `marking`.
        extra={"upload_path": "/invoices", "status_path": "/invoices/{id}",
               "body_format": "xml", "status_field": "marking"},
        notes="API pubblica a consumo (Openapi SDI). Il vecchio host "
              "ws.fatturazione.openapi.it non risolve più: l'08/12/2026 il "
              "contratto pubblico (https://console.openapi.com/oas/en/sdi.openapi.json) "
              "dichiara sdi.openapi.it e test.sdi.openapi.it. Token bearer dalla "
              "console. Le notifiche SdI arrivano al callback configurato.",
        sandbox=_sandbox(
            "public", url="https://test.sdi.openapi.it", access="signup",
            source="https://console.openapi.com/apis/sdi/documentation",
            notes="Sandbox gratuita («completely free of charge») con un token "
                  "di prova dalla console. La documentazione non dice se la "
                  "sandbox simula le notifiche SdI: c'è POST /simulate per "
                  "provare il callback.",
        )),
    "credemtel": _hub(
        "credemtel", "Credemtel", "IT", kind="sdi_intermediary", renderer="fatturapa",
        docs="https://www.credemtel.it/",
        notes="Intermediario del gruppo Credem; diffuso nel manifatturiero.",
        setup_flags=("contract",)),
    "passepartout": _hub(
        "passepartout", "Passepartout", "IT", kind="accounting_platform",
        renderer="fatturapa", docs="https://www.passepartout.net/",
        supports=("send", "status", "receive"),
        notes="Gestionale con SdI integrato; API disponibile a contratto.",
        setup_flags=("contract",)),
    "danea": _hub(
        "danea", "Danea Easyfatt", "IT", kind="accounting_platform",
        renderer="fatturapa", docs="https://www.danea.it/",
        notes="Molto diffuso fra PMI e artigiani italiani."),
    "register_it": _hub(
        "register_it", "Register.it Fatturazione", "IT", kind="sdi_intermediary",
        renderer="fatturapa", docs="https://www.register.it/",
        notes="Offerta entry-level, spesso abbinata a PEC e domini."),
    "fattura24": _hub(
        "fattura24", "Fattura24", "IT", kind="accounting_platform",
        renderer="fatturapa", docs="https://www.fattura24.com/",
        supports=("send", "status", "receive"),
        notes="Gestionale cloud molto diffuso fra piccole partite IVA, con API "
              "pubblica documentata. L'host pubblicizzato è app.fattura24.com, "
              "ma il path e i nomi dei campi cambiano fra versioni dell'API: "
              "prendi base_url e schema di autenticazione dalla tua "
              "documentazione e sovrascrivi `extra` se serve. Attenzione: "
              "l'08/12/2026 la documentazione (https://www.fattura24.com/api/introduzione/) "
              "descrive https://www.app.fattura24.com/api/v0.3 con parametri "
              "application/x-www-form-urlencoded e una apiKey, cioè un'API a "
              "documento e non l'upload JSON dell'hub: serve un adattatore dedicato.",
        sandbox=_sandbox(
            "none", source="https://www.fattura24.com/api/introduzione/",
            notes="Nessun ambiente di prova separato: la documentazione consiglia "
                  "«una connessione di prova con il nostro end point», cioè "
                  "l'indirizzo reale.",
        )),
    "libero_sifattura": _hub(
        "libero_sifattura", "Libero SiFattura", "IT", kind="sdi_intermediary",
        renderer="fatturapa", creds=("username", "password"),
        docs="https://sifattura.libero.it/",
        notes="Servizio di Italiaonline, venduto insieme alla PEC Libero. "
              "L'accesso applicativo non è pubblico: chiedi al fornitore "
              "base_url, credenziali tecniche e path di upload prima di "
              "configurarlo qui."),
    "fattura_per_tutti": _hub(
        "fattura_per_tutti", "Fattura per tutti", "IT", kind="sdi_intermediary",
        renderer="fatturapa", docs="https://www.fatturapertutti.it/",
        notes="Servizio pensato per forfettari e piccole imprese. Contratto API "
              "da confermare col fornitore: servono base_url, schema di "
              "autenticazione e path di upload.",
        setup_flags=("contract",)),
    "fatturaelettronica_app": _hub(
        "fatturaelettronica_app", "FatturaElettronicaAPP", "IT",
        kind="accounting_platform", renderer="fatturapa",
        docs="https://www.fatturaelettronicaapp.it/",
        supports=("send", "status", "receive"),
        notes="App di fatturazione per partite IVA individuali. Verifica sul "
              "tuo account se l'accesso via API è incluso nel piano: su diversi "
              "piani è un'aggiunta."),
    "sdicoop": ProviderPreset(
        key="sdicoop", name="SdI via SdICoop (canale accreditato)", countries=("IT",),
        transport="sdicoop", kind="national_portal", renderer="fatturapa",
        credentials=("client_cert", "client_key"), supports=("send", "notify", "receive"),
        docs_url="https://www.fatturapa.gov.it/it/norme-e-regole/DocumentazioneSDI/",
        endpoints_verified=False, setup_flags=("certificate",),
        guide_steps=("step.sdicoop_accreditation",),
        notes="Servizi web di SdI (SOAP con MTOM su TLS 1.2 a mutua autenticazione), "
              "aperti solo ai canali accreditati sul Sistema di Accreditamento. Client "
              "e gestori degli endpoint scritti e provati contro i WSDL/XSD ufficiali; "
              "gli indirizzi arrivano con l'accordo di servizio e vanno passati come "
              "base_url (SdIRiceviFile) ed extra['notifica_url'] (SdIRiceviNotifica). "
              "Un file per chiamata, al massimo 5 MB.",
        **_sandbox(
            "private", access="accreditation",
            source="https://www.fatturapa.gov.it/it/sistemainterscambio/sperimentazione/",
            notes="L'ambiente di test è quello dei test di interoperabilità e resta "
                  "disponibile dopo il passaggio in produzione («Gestire il canale»). "
                  "Trasmette e riceve «come se fosse in produzione ma privi di valore "
                  "legale»; i test verificano la comunicazione e «non riguardano il "
                  "contenuto dei file»; c'è un tetto giornaliero di invii. Gli indirizzi "
                  "e i codici destinatario di test stanno nel Sistema di Accreditamento.",
        ),
    ),
    "invoicetronic": _hub(
        "invoicetronic", "Invoicetronic", "IT", kind="sdi_intermediary",
        renderer="fatturapa", base_url="https://api.invoicetronic.com/v1",
        docs="https://invoicetronic.com/en/docs/",
        supports=("send", "status", "receive"),
        extra={"upload_path": "/send"},
        notes="API pubblica per inviare e ricevere FatturaPA, con firma .p7m "
              "automatica. Host dal riferimento API "
              "(https://api.invoicetronic.com/v1/docs); nomi dei campi da "
              "confermare sulla documentazione prima dell'uso.",
        sandbox=_sandbox(
            "credentials", access="signup",
            source="https://invoicetronic.com/en/docs/sandbox/",
            notes="Sandbox gratuita alla registrazione, scelta dalla chiave di "
                  "prova (prefisso ik_test_; in produzione ik_live_). «No test "
                  "invoice is sent or received from the SDI»: gli esiti sono "
                  "simulati a cicli orari (fino a circa due ore), con i codici "
                  "riservati SBXRC00 / SBXMC00 / SBXNS00 per forzarli; uno scarto "
                  "simulato porta sempre 00404; niente controllo dei duplicati.",
        )),
    "fattura_elettronica_api": _hub(
        "fattura_elettronica_api", "Fattura Elettronica API", "IT",
        kind="sdi_intermediary", renderer="fatturapa",
        base_url="https://fattura-elettronica-api.it/ws2.0/prod",
        creds=("username", "password"), docs="https://www.fattura-elettronica-api.it/documentazione2.0/",
        supports=("send", "status", "receive"),
        extra={"upload_path": "/fatture", "auth_scheme": "basic"},
        notes="API REST con autenticazione Basic (client_id e client_secret "
              "come nome utente e password) o Bearer da POST /authentication. "
              "Nomi dei campi del corpo da confermare sulla documentazione.",
        sandbox=_sandbox(
            "public", url="https://fattura-elettronica-api.it/ws2.0/test",
            source="https://www.fattura-elettronica-api.it/documentazione2.0/",
            notes="La documentazione pubblica l'indirizzo di test ma non dice "
                  "cosa simula né se è gratuito: chiedere al fornitore.",
        )),

    # ── Canali senza API: il file lo consegni tu ───────────────────────
    "agenzia_entrate": _manual(
        "agenzia_entrate", "Agenzia delle Entrate — Fatture e Corrispettivi", "IT",
        kind="national_portal", mode="portal",
        docs="https://ivaservizi.agenziaentrate.gov.it/",
        notes="Il canale ufficiale e gratuito. Il portale «Fatture e "
              "Corrispettivi» si usa a mano (accesso SPID/CIE/CNS) e non "
              "espone API a terzi; l'accesso applicativo esiste ma è SdICoop "
              "(web service SOAP su mTLS) o SdIFtp e richiede accreditamento "
              "presso l'Agenzia. Il canale SdICoop è nel trasporto 'sdicoop' "
              "(per chi è accreditato); il portale resta manuale: qui produciamo "
              "il file corretto, l'upload lo fai tu.",
        sandbox=_sandbox(
            "none", source="https://www.fatturapa.gov.it/it/sistemainterscambio/sperimentazione/",
            notes="Il portale non ha un ambiente di prova: ogni file caricato è una "
                  "trasmissione vera. L'ambiente di test di SdI esiste solo per i "
                  "canali accreditati SdICoop e SDIFTP (stesso ambiente dei test di "
                  "interoperabilità, file «privi di valore legale»).",
        )),
    "sdipec": _manual(
        "sdipec", "SdI via PEC", "IT", kind="national_portal", mode="pec",
        target="sdi01@pec.fatturapa.it",
        docs="https://www.fatturapa.gov.it/it/sistemainterscambio/",
        notes="Il canale gratuito senza intermediari: si spedisce la FatturaPA "
              "come allegato dalla propria PEC. La PRIMA trasmissione va a "
              "sdi01@pec.fatturapa.it; SdI comunica col primo messaggio di "
              "risposta l'indirizzo da usare da lì in avanti. Messaggio con "
              "allegati entro 30 MB (specifiche tecniche SdI 1.8.4, §3.1.1). "
              "Per l'invio e la lettura delle ricevute automatici: 'sdi_pec'.",
        sandbox=_sandbox("none", source=_SDI_SPEC_SOURCE, notes=_PEC_NO_SANDBOX)),
    "assoinvoice": _manual(
        "assoinvoice", "AssoInvoice (AssoSoftware)", "IT",
        kind="accounting_platform", mode="app",
        docs="https://www.assosoftware.it/assoinvoice",
        notes="Applicazione desktop gratuita di AssoSoftware per leggere e "
              "trasmettere la FatturaPA. Non è un servizio con API: si apre il "
              "file prodotto qui dentro AssoInvoice e si invia da lì."),
    "sdi_pec": ProviderPreset(
        key="sdi_pec", name="SdI via PEC (automatica)", countries=("IT",),
        transport="pec", kind="national_portal", renderer="fatturapa",
        credentials=("username", "password", "smtp_host", "imap_host"),
        supports=("send", "status", "receive"),
        docs_url="https://www.fatturapa.gov.it/it/sistemainterscambio/",
        endpoints_verified=False,
        delivery_target="sdi01@pec.fatturapa.it",
        guide_steps=("step.pec_mailbox", "step.pec_assigned_address"),
        notes="Il canale ufficiale e gratuito, automatizzato: la FatturaPA parte "
              "dalla casella PEC del cliente (SMTP) e le ricevute di SdI si "
              "leggono dalla stessa casella (IMAP). Il primo invio va a "
              "sdi01@pec.fatturapa.it; l'indirizzo che SdI assegna con la prima "
              "risposta va salvato e usato da lì in avanti "
              "(PecMailboxRead.assigned_address). Molti hosting bloccano la posta "
              "in uscita: la connessione resta muta invece di essere rifiutata.",
        **_sandbox("none", source=_SDI_SPEC_SOURCE, notes=_PEC_NO_SANDBOX),
    ),

    # ══ Peppol access points / reti di interscambio ═════════════════════
    "storecove": _hub(
        "storecove", "Storecove", "EU", base_url="https://api.storecove.com/api/v2",
        docs="https://www.storecove.com/docs",
        supports=("send", "status", "receive"),
        extra={"upload_path": "/document_submissions", "auth_scheme": "bearer"},
        notes="Access Point Peppol con copertura EU/global e API REST "
              "documentata pubblicamente. Renderizzare UBL."),
    "pagero": _hub(
        "pagero", "Pagero", "global", docs="https://www.pagero.com/",
        supports=("send", "status", "receive"),
        notes="Rete globale; onboarding e credenziali a contratto.",
        setup_flags=("contract",)),
    "basware": _hub(
        "basware", "Basware", "global", docs="https://www.basware.com/",
        supports=("send", "status", "receive"),
        notes="Prevalentemente enterprise AP/AR.",
        setup_flags=("contract",)),
    "tradeshift": _hub(
        "tradeshift", "Tradeshift", "global", docs="https://developers.tradeshift.com/",
        supports=("send", "status", "receive"),
        notes="Access Point Peppol + rete propria."),
    "unifiedpost": _hub(
        "unifiedpost", "Unifiedpost / Banqup", ("BE", "NL", "EU"),
        docs="https://www.unifiedpost.com/",
        supports=("send", "status", "receive"),
        notes="Forte in BE/NL; utile per il mandato belga 2026."),
    "ecosio": _hub(
        "ecosio", "ecosio", ("AT", "DE", "EU"), docs="https://ecosio.com/",
        supports=("send", "status", "receive"),
        notes="EDI + Peppol Access Point, radici austriache."),
    "b2brouter": _hub(
        "b2brouter", "B2Brouter", ("ES", "IT", "EU"),
        base_url="https://app.b2brouter.net/api",
        docs="https://www.b2brouter.net/",
        supports=("send", "status", "receive"),
        notes="Peppol AP con buona copertura ES/IT; produce anche Facturae e "
              "FatturaPA, quindi è una via pratica dove il formato nazionale "
              "non è UBL."),
    "tickstar": _hub(
        "tickstar", "Tickstar (Basware)", ("SE", "EU"),
        docs="https://www.tickstar.com/",
        supports=("send", "status", "receive"),
        notes="Infrastruttura Peppol usata da altri provider come base."),
    "galaxygw": _hub(
        "galaxygw", "Galaxy Gateway", "EU", docs="https://galaxygw.com/",
        supports=("send", "status", "receive"),
        notes="Access Point Peppol per volumi medio-piccoli."),
    "qvalia": _hub(
        "qvalia", "Qvalia", ("SE", "EU"), docs="https://qvalia.com/",
        supports=("send", "status", "receive"),
        notes="Peppol AP nordico con servizi di riconciliazione."),
    "opuscapita": _hub(
        "opuscapita", "OpusCapita", ("FI", "SE", "NO", "EU"),
        docs="https://www.opuscapita.com/",
        supports=("send", "status", "receive"),
        notes="Rete di e-invoicing nordica, forte nel B2B enterprise."),
    "billit": _hub(
        "billit", "Billit", ("BE", "NL"), base_url="https://api.billit.be/v1",
        docs="https://docs.billit.be/",
        supports=("send", "status", "receive"),
        notes="Molto usato in Belgio; rilevante per il mandato B2B 2026.",
        sandbox=_sandbox(
            "public", url="https://api.sandbox.billit.be/v1", access="signup",
            source="https://docs.billit.be/docs/sandbox-vs-production-1.md",
            notes="Account di prova separato su https://my.sandbox.billit.be "
                  "(partita IVA ed email validi). Il traffico di prova «reaches "
                  "test government entities or test e-invoice networks»: niente "
                  "arriva alle reti vere. Host da quella pagina; il prefisso /v1 "
                  "è lo stesso del preset di produzione.",
        )),
    "logiq": _hub(
        "logiq", "Logiq", ("NO", "EU"), docs="https://www.logiq.no/",
        supports=("send", "status", "receive"),
        notes="Access Point norvegese (EHF/Peppol)."),
    "inexchange": _hub(
        "inexchange", "InExchange", ("SE",), docs="https://inexchange.se/",
        supports=("send", "status", "receive"),
        notes="Rete svedese di fatturazione elettronica."),
    "maventa": _hub(
        "maventa", "Maventa (Visma)", ("FI", "SE"),
        docs="https://maventa.com/", supports=("send", "status", "receive"),
        notes="Operatore finlandese del gruppo Visma; API REST documentata."),
    "apix": _hub(
        "apix", "Apix Messaging", ("FI",), docs="https://www.apix.fi/",
        supports=("send", "status", "receive"),
        notes="Operatore finlandese; usa Finvoice oltre a Peppol."),

    # ══ Piattaforme di contabilità / ERP ═══════════════════════════════
    "datev": _hub(
        "datev", "DATEV", ("DE",), kind="accounting_platform",
        docs="https://developer.datev.de/",
        supports=("send", "receive"),
        notes="Standard di fatto fra i commercialisti tedeschi: qualunque "
              "integrazione B2B in Germania prima o poi ci passa. API a "
              "contratto, OAuth2.",
        setup_flags=("contract", "oauth2")),
    "sap_business_network": _hub(
        "sap_business_network", "SAP Business Network (Ariba)", "global",
        kind="accounting_platform", docs="https://help.sap.com/",
        supports=("send", "status", "receive"),
        notes="Rete di fornitura enterprise; l'e-invoicing è un modulo.",
        setup_flags=("contract",)),
    "seeburger": _hub(
        "seeburger", "SEEBURGER BIS", ("DE", "EU"), kind="compliance_suite",
        docs="https://www.seeburger.com/", supports=("send", "status", "receive"),
        notes="Piattaforma EDI/integrazione tedesca con modulo e-invoicing.",
        setup_flags=("contract",)),
    "comarch": _hub(
        "comarch", "Comarch e-Invoicing", ("PL", "DE", "EU"),
        kind="compliance_suite", docs="https://www.comarch.com/",
        supports=("send", "status", "receive"),
        notes="Copre KSeF in Polonia oltre a Peppol — utile proprio dove il "
              "formato nazionale non è UBL."),
    "visma": _hub(
        "visma", "Visma", ("NO", "SE", "FI", "DK", "NL"),
        kind="accounting_platform", docs="https://developer.visma.com/",
        supports=("send", "status", "receive"),
        notes="Gruppo nordico di gestionali; l'invio passa spesso da Maventa."),
    "exact": _hub(
        "exact", "Exact Online", ("NL", "BE"), kind="accounting_platform",
        docs="https://support.exactonline.com/",
        supports=("send", "receive"),
        notes="Gestionale olandese diffuso fra PMI."),
    "sage": _hub(
        "sage", "Sage", ("GB", "FR", "ES", "DE"), kind="accounting_platform",
        docs="https://developer.sage.com/",
        supports=("send", "receive"),
        notes="Presente in più mercati con prodotti diversi: verificare quale "
              "API copre il paese che ti serve."),
    "cegid": _hub(
        "cegid", "Cegid", ("FR", "ES"), kind="accounting_platform",
        docs="https://www.cegid.com/", supports=("send", "status", "receive"),
        notes="Editore francese, candidato PDP per la riforma B2B."),
    "pennylane": _hub(
        "pennylane", "Pennylane", ("FR",), kind="accounting_platform",
        docs="https://pennylane.com/", supports=("send", "receive"),
        notes="Piattaforma contabile francese in forte crescita fra le PMI."),
    "bexio": _hub(
        "bexio", "Bexio", ("CH",), kind="accounting_platform",
        base_url="https://api.bexio.com/2.0", docs="https://docs.bexio.com/",
        supports=("send",),
        notes="Gestionale svizzero per PMI; API REST pubblica."),
    "abacus": _hub(
        "abacus", "Abacus", ("CH",), kind="accounting_platform",
        docs="https://www.abacus.ch/",
        supports=("send", "receive"),
        notes="ERP svizzero diffuso nelle medie imprese."),

    # ══ Suite di compliance multi-paese ════════════════════════════════
    "edicom": _hub(
        "edicom", "EDICOM", "global", kind="compliance_suite",
        docs="https://edicomgroup.com/", supports=("send", "status", "receive"),
        notes="Forte in ES/IT/LATAM; gestisce anche i formati nazionali."),
    "sovos": _hub(
        "sovos", "Sovos", "global", kind="compliance_suite",
        docs="https://sovos.com/", supports=("send", "status", "receive"),
        notes="Compliance fiscale globale, inclusi i CTC extra-UE."),
    "avalara": _hub(
        "avalara", "Avalara E-Invoicing", "global", kind="compliance_suite",
        docs="https://www.avalara.com/", supports=("send", "status"),
        notes="Integrato con il calcolo delle imposte Avalara."),
    "vertex": _hub(
        "vertex", "Vertex", "global", kind="compliance_suite",
        docs="https://www.vertexinc.com/", supports=("send", "status"),
        notes="Calcolo imposte + e-invoicing; forte sul mercato US."),
    "fonoa": _hub(
        "fonoa", "Fonoa", "global", kind="compliance_suite",
        docs="https://www.fonoa.com/", supports=("send", "status"),
        notes="Tax compliance API-first, copertura CTC globale."),
    "sni": _hub(
        "sni", "SNI", "global", kind="compliance_suite",
        docs="https://sni.global/", supports=("send", "status", "receive"),
        notes="Specializzata nei mandati CTC (TR, IT, PL, RO, …), integrazione SAP."),
    "tungsten": _hub(
        "tungsten", "Tungsten Automation (ex Kofax)", "global",
        kind="compliance_suite", docs="https://www.tungstenautomation.com/",
        supports=("send", "status", "receive"),
        notes="Rete AP/AR globale con lunga storia nel Regno Unito."),
    "coupa": _hub(
        "coupa", "Coupa", "global", kind="compliance_suite",
        docs="https://compass.coupa.com/", supports=("send", "status", "receive"),
        notes="Business spend management; l'e-invoicing è parte del modulo AP.",
        setup_flags=("contract",)),
    "esker": _hub(
        "esker", "Esker", ("FR", "EU"), kind="compliance_suite",
        docs="https://www.esker.com/", supports=("send", "status", "receive"),
        notes="Automazione documentale francese, candidato PDP."),
    "generix": _hub(
        "generix", "Generix Group", ("FR", "EU"), kind="compliance_suite",
        docs="https://www.generixgroup.com/", supports=("send", "status", "receive"),
        notes="EDI/supply chain francese, candidato PDP."),
    "docaposte": _hub(
        "docaposte", "Docaposte", ("FR",), kind="compliance_suite",
        docs="https://www.docaposte.com/", supports=("send", "status", "receive"),
        notes="Filiale digitale de La Poste, candidato PDP."),
    "iopole": _hub(
        "iopole", "Iopole", ("FR",), kind="access_point",
        docs="https://iopole.com/", supports=("send", "status", "receive"),
        notes="Access Point Peppol francese, candidato PDP."),
    "voxel": _hub(
        "voxel", "Voxel (Amadeus)", ("ES",), kind="compliance_suite",
        docs="https://www.voxelgroup.net/", supports=("send", "status", "receive"),
        notes="Forte nell'hospitality spagnola; produce Facturae."),
    "seres": _hub(
        "seres", "SERES", ("ES", "FR"), kind="compliance_suite",
        docs="https://www.groupseres.com/", supports=("send", "status", "receive"),
        notes="Operatore ES/FR; copre Facturae e Chorus Pro."),
    "saphety": _hub(
        "saphety", "Saphety", ("PT", "ES"), kind="compliance_suite",
        docs="https://www.saphety.com/", supports=("send", "status", "receive"),
        notes="Operatore iberico; copre gli adempimenti portoghesi (ATCUD/SAF-T)."),
    "smartbill": _hub(
        "smartbill", "SmartBill", ("RO",), kind="accounting_platform",
        docs="https://www.smartbill.ro/", supports=("send", "status"),
        notes="Gestionale rumeno con integrazione e-Factura ANAF."),

    # ══ Portali nazionali obbligatori ══════════════════════════════════
    "chorus_pro": _hub(
        "chorus_pro", "Chorus Pro", ("FR",), kind="national_portal", renderer="cii",
        base_url="https://chorus-pro.gouv.fr/cpro/api",
        docs="https://developer.aife.economie.gouv.fr/",
        supports=("send", "status", "receive"),
        notes="Portale B2G francese. Accetta CII/Factur-X e UBL — qui si "
              "renderizza CII di default. Autenticazione OAuth2 + certificato: "
              "usare un connettore dedicato se serve mTLS.",
        setup_flags=("oauth2", "certificate")),
    # Indirizzi dal campo `servers` dell'OpenAPI di ciascun ambiente
    # (api{,-demo,-test}.ksef.mf.gov.pl/docs/v2/openapi.json, 08/12/2026).
    "ksef": ProviderPreset(
        key="ksef", name="KSeF (Krajowy System e-Faktur)", countries=("PL",),
        transport="ksef", kind="national_portal", renderer="ksef",
        credentials=("api_key", "company_id"), supports=("send", "status"),
        base_url="https://api.ksef.mf.gov.pl/v2",
        docs_url="https://github.com/CIRFMF/ksef-docs",
        **_sandbox(
            "public", url="https://api-test.ksef.mf.gov.pl/v2",
            source="https://github.com/CIRFMF/ksef-docs/blob/main/srodowiska.md",
            notes="Ambiente TEST aperto: accetta certificati autofirmati, i dati non "
                  "sono isolati fra integratori (usare NIP casuali, mai dati veri). "
                  "C'è anche l'ambiente DEMO di preproduzione, "
                  "https://api-demo.ksef.mf.gov.pl/v2 (extra['environment']='demo')."),
        endpoints_verified=True,
        notes="Sistema del Ministero delle Finanze polacco. KSeF accetta solo il "
              "formato nazionale FA(3), che questo pacchetto scrive (renderer "
              "'ksef'). Autenticazione con token KSeF; ambienti test, demo e "
              "produzione (extra['environment']). La ricezione delle fatture "
              "passive non è implementata.",
        guide_steps=("step.ksef_token", "step.copy_company_id", "step.ksef_test_environment")),
    "efactura_anaf": _hub(
        "efactura_anaf", "e-Factura (ANAF)", ("RO",), kind="national_portal",
        renderer="ubl", base_url="https://api.anaf.ro/prod/FCTEL/rest",
        docs="https://mfinante.gov.ro/ro/web/efactura",
        supports=("send", "status", "receive"),
        notes="CIUS-RO su UBL. OAuth2 con certificato qualificato.",
        setup_flags=("oauth2", "certificate")),
    # Spagna, settore pubblico. Il pacchetto scrive e firma il file; lo consegna
    # una persona sul portale dei fornitori (o un integratore registrato): le
    # API di FACe per gli integratori non sono implementate qui (docs/SPAIN.md).
    "face": ProviderPreset(
        key="face", name="FACe", countries=("ES",), transport="file",
        kind="national_portal", renderer="facturae", credentials=(),
        supports=("send",), docs_url="https://proveedores.face.gob.es/",
        endpoints_verified=True,
        notes="Punto General de Entrada de Facturas Electrónicas della PA spagnola. "
              "Il file Facturae 3.2.2 lo scrive il renderer 'facturae' (codici DIR3 "
              "con FacturaeDetails.for_face), la firma XAdES-EPES "
              "einvoice.xades.sign_facturae con un certificato qualificato; si carica "
              "su proveedores.face.gob.es o lo invia un integratore registrato. Un "
              "file per fattura (FACe rifiuta i lotti, codici 419/420).",
        guide_steps=("step.face_dir3", "step.face_signature", "step.face_upload"),
        **_sandbox(
            "public", url="https://se-integradores-face.redsara.es/inicio",
            source="https://administracionelectronica.gob.es/ctt/face/descargas",
            notes="Ambiente Servicios Estables (SE) di FACe: portale degli integratori "
                  "https://se-integradores-face.redsara.es e API "
                  "https://se-api-face.redsara.es (FACe, Manual de API de Proveedores "
                  "v2.0.0, 19/11/2025). Le fatture caricate sul portale di produzione "
                  "sono reali.")),
    # Spagna, VERI*FACTU: i registri di fatturazione all'AEAT, non la fattura.
    "verifactu": ProviderPreset(
        key="verifactu", name="VERI*FACTU (AEAT)", countries=("ES",),
        transport="verifactu", kind="national_portal", renderer="verifactu",
        credentials=("password",), supports=("send",),
        base_url="https://www1.agenciatributaria.gob.es/wlpl/TIKE-CONT/ws/SistemaFacturacion/VerifactuSOAP",
        docs_url="https://www.agenciatributaria.es/AEAT.desarrolladores/Desarrolladores/_menu_/"
                 "Documentacion/Sistemas_Informaticos_de_Facturacion_y_Sistemas_VERI_FACTU/"
                 "Sistemas_Informaticos_de_Facturacion_y_Sistemas_VERI_FACTU.html",
        endpoints_verified=True, setup_flags=("certificate",),
        notes="Servizio web SOAP dell'AEAT per i registri di fatturazione (RD "
              "1007/2023, Orden HAC/1177/2024). Indirizzi dal WSDL ufficiale "
              "(tikeV1.0); messaggio validato in prova contro gli XSD ufficiali, non "
              "provato contro il servizio vivo. La credenziale è il certificato "
              "qualificato: il PKCS#12 in extra['p12'] o extra['p12_path'], la sua "
              "password in 'password'; extra['seal']=True per un certificato di sigillo. "
              "Solo modalità VERI*FACTU; adeguamento obbligatorio entro il 6/10/2028 "
              "(RDL 43/2026).",
        guide_steps=("step.verifactu_certificate", "step.verifactu_software",
                     "step.verifactu_chain"),
        **_sandbox(
            "public",
            url="https://prewww1.aeat.es/wlpl/TIKE-CONT/ws/SistemaFacturacion/VerifactuSOAP",
            source="https://www2.agenciatributaria.gob.es/static_files/common/internet/dep/"
                   "aplicaciones/es/aeat/tikeV1.0/cont/ws/SistemaFacturacion.wsdl",
            notes="Entorno de pruebas externas dell'AEAT (porta SistemaVerifactuPruebas "
                  "del WSDL): stesso messaggio, connessione TLS con il certificato "
                  "client come in produzione. Il QR di prova punta a prewww2.aeat.es.")),
    "digipoort": _hub(
        "digipoort", "Digipoort", ("NL",), kind="national_portal", renderer="ubl",
        docs="https://www.logius.nl/diensten/digipoort",
        supports=("send", "status"),
        notes="Canale B2G olandese (Logius). Richiede NLCIUS: renderizzare con "
              "renderer_for_country('NL', b2g=True). Autenticazione con "
              "certificato PKIoverheid.",
        setup_flags=("certificate",)),
    "nemhandel": _hub(
        "nemhandel", "Nemhandel", ("DK",), kind="national_portal", renderer="ubl",
        docs="https://nemhandel.dk/", supports=("send", "status", "receive"),
        notes="Infrastruttura danese, oggi allineata a Peppol/OIOUBL."),
    "ebill_ch": _hub(
        "ebill_ch", "eBill (SIX)", ("CH",), kind="national_portal", renderer="ubl",
        docs="https://www.ebill.ch/", supports=("send",),
        notes="Circuito di fatturazione domestico svizzero (SIX). Per il B2G "
              "federale e il cross-border si usa Peppol."),
    "swisscom_conextrade": _hub(
        "swisscom_conextrade", "Conextrade (Swisscom)", ("CH",),
        kind="access_point", docs="https://www.conextrade.com/",
        supports=("send", "status", "receive"),
        notes="Hub B2B svizzero e Access Point Peppol; via comune per il B2G "
              "federale sopra CHF 5'000."),
}


def available_providers() -> list[str]:
    return sorted(PROVIDER_PRESETS)


def providers_for_country(country_code: str, *, kind: str | None = None) -> list[ProviderPreset]:
    """Presets serving a country, the ones that name it first.

    A platform that lists the country explicitly is almost always the better
    starting point than a global aggregator, so ordering carries information
    here rather than being cosmetic.
    """
    code = (country_code or "").upper()
    chosen = [p for p in PROVIDER_PRESETS.values()
              if p.serves(code) and (kind is None or p.kind == kind)]
    national = sorted((p for p in chosen if code in p.countries), key=lambda p: p.key)
    wide = sorted((p for p in chosen if code not in p.countries), key=lambda p: p.key)
    return national + wide


def providers_of_kind(kind: str) -> list[ProviderPreset]:
    """Presets of one :data:`PROVIDER_KINDS` category."""
    if kind not in PROVIDER_KINDS:
        raise ProviderConfigError(
            f"Categoria sconosciuta: {kind!r}. Disponibili: {', '.join(sorted(PROVIDER_KINDS))}"
        )
    return sorted((p for p in PROVIDER_PRESETS.values() if p.kind == kind),
                  key=lambda p: p.key)


def preset_for(key: str) -> ProviderPreset:
    preset = PROVIDER_PRESETS.get((key or "").lower())
    if preset is None:
        raise ProviderConfigError(
            f"Piattaforma sconosciuta: {key!r}. "
            f"Disponibili: {', '.join(available_providers())}"
        )
    return preset


def transport_for_provider(key: str, *, sandbox: bool = True, **credentials) -> Transport:
    """Ready-to-use transport for a named platform.

    ``credentials`` takes the preset's required keys plus an optional
    ``base_url`` (your account's host) and ``extra`` (overrides for the field
    names, merged over the preset's own).
    """
    preset = preset_for(key)
    return get_transport(preset.transport, preset.config(sandbox=sandbox, **credentials))
