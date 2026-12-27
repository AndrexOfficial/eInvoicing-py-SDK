"""La forma della 0.12, che continua a funzionare com'era.

Fino alla 0.12 c'era solo ``sandbox=``: porta alla prova dove il fornitore ne
pubblica l'indirizzo, e altrove non cambia niente. Chi costruisce un trasporto
così ritrova gli stessi indirizzi, le stesse credenziali e le stesse parole, e
nessun rifiuto in più. Di nuovo c'è un avviso, :class:`~einvoice.errors.SandboxNotApplied`,
quando ``sandbox=True`` non basta e il documento è vero.

I controlli della 0.13 (:mod:`._gate`) valgono per chi:

* sceglie l'ambiente per nome, con ``environment=``;
* dichiara un indirizzo o delle credenziali di prova (``sandbox_base_url``,
  ``confirm_test_credentials``);
* gira in un processo con ``EINVOICE_ENVIRONMENT`` o ``EINVOICE_BLOCK_PRODUCTION``.
"""
from __future__ import annotations

from collections.abc import Mapping
from difflib import get_close_matches
from typing import TYPE_CHECKING, Any

from .._notice import notice
from ..errors import ProviderConfigError, ProviderError
from .environment import production_block_reason

if TYPE_CHECKING:
    from .base import TransportConfig
    from .presets.model import ProviderPreset

__all__ = ["FormerHub", "Late", "address_and_shape", "calls_a_gateway", "is_elsewhere", "is_legacy",
           "switch_moves", "vocabulary"]

#: Gli argomenti nuovi di ``transport_for_provider``: un nome che ci somiglia è
#: un refuso, e ignorarlo lascerebbe credere scelto un ambiente che non lo è.
_NEW_ARGUMENTS = ("environment", "sandbox_base_url", "confirm_test_credentials", "scenario")

#: Schede che nella 0.12 avevano l'indirizzo vero e non quello di prova, trovato
#: dopo: con loro ``sandbox=True`` non spostava niente, e chi le usa così sta
#: emettendo documenti veri.
_SWITCH_WAS_INERT = frozenset({"chorus_pro", "efactura_anaf"})

#: Schede che nella 0.12 giravano sull'hub e adesso scrivono un file, perché il
#: fornitore non ha un'API.
_WERE_HUBS = frozenset({"danea", "register_it"})

#: Schede a cui bastavano una chiave e un indirizzo, e che adesso chiedono le
#: credenziali che il fornitore dà davvero. Valgono tutte e due le forme.
_ASKED_A_KEY = frozenset({
    "apix", "avalara", "b2brouter", "basware", "billit", "chorus_pro", "coupa", "danea", "datev", "digipoort",
    "docaposte", "ebill_ch", "ecosio", "efactura_anaf", "exact", "fattura_per_tutti",
    "galaxygw", "inexchange", "iopole",
    "maventa", "nemhandel", "opuscapita", "pagero", "qvalia", "register_it", "sage",
    "sap_business_network", "saphety", "smartbill", "sovos", "storecove", "tickstar", "unifiedpost", "vertex", "visma",
})

#: La forma delle richieste nella 0.12. Vale per chi porta un indirizzo suo: lì
#: risponde un servizio che la parla già. Le altre schede non ne avevano una.
_SHAPE_BEFORE: dict[str, dict[str, Any]] = {
    "fattura_elettronica_api": {"auth_scheme": "basic", "upload_path": "/fatture"},
    "fiscozen": {"auth_scheme": "bearer", "content_field": "xml", "upload_path": "/invoices"},
    "infocert": {"upload_path": "/documents"},
    "invoicetronic": {"upload_path": "/send"},
    "notartel": {"auth_scheme": "basic"},
    "openapi_it": {"body_format": "xml", "status_field": "marking", "status_path": "/invoices/{id}",
                   "upload_path": "/invoices"},
    "storecove": {"auth_scheme": "bearer", "upload_path": "/document_submissions"},
}

#: Le parole di una consegna: nella 0.12 un hub le leggeva come la fine della
#: storia, ``accepted``. Con ``environment=`` sono ``delivered``: una PA ha
#: ancora quindici giorni per rifiutare.
_DELIVERY_WORDS = ("delivered", "consegnato", "rc")


def is_legacy(config: TransportConfig) -> bool:
    """La configurazione è scritta come nella 0.12, in un processo senza limiti."""
    extra = config.extra or {}
    named = (config.environment is not None or config.sandbox_base_url or extra.get("sandbox_base_url")
             or config.confirm_test_credentials or extra.get("confirm_test_credentials") is True
             or getattr(config.wire, "simulated", False))
    return not named and production_block_reason() is None


def vocabulary(legacy: bool, now: Mapping[str, str], before: Mapping[str, str]) -> Mapping[str, str]:
    """Le parole di un fornitore e che cosa vogliono dire. Con la forma della 0.12
    quelle che allora volevano dire altro tengono quel significato: chi chiude
    una fattura quando legge ``accepted`` non deve vederla restare aperta."""
    return {**now, **before} if legacy else now


def switch_moves(preset: ProviderPreset | None) -> bool:
    """``sandbox=True`` da solo porta all'indirizzo di prova, dove ce n'è uno."""
    return preset is None or preset.key not in _SWITCH_WAS_INERT


def calls_a_gateway(config: TransportConfig) -> bool:
    """Una scheda che era dell'hub, con l'indirizzo e la credenziale di un
    servizio suo: continua a chiamarlo, invece di scrivere un file."""
    return ((config.name or "").lower() in _WERE_HUBS and bool(config.base_url)
            and bool(config.api_key or config.username) and is_legacy(config))


class Late:
    """Gli errori che la 0.12 non dava alla costruzione.

    Un prodotto costruisce il trasporto anche per mostrare una pagina o leggere
    una notifica, e lì un'eccezione nuova lo fermerebbe. Con la forma della 0.12
    il motivo si tiene, e lo dice la prima chiamata come
    :class:`~einvoice.errors.ProviderError`. Con ``environment=`` passa subito.
    """

    def __init__(self, legacy: bool):
        self._legacy, self._why = legacy, ""

    def __enter__(self) -> Late:
        return self

    def __exit__(self, kind: object, exc: BaseException | None, trace: object) -> bool:
        if not (self._legacy and isinstance(exc, ProviderConfigError)):
            return False
        self._why = self._why or str(exc)
        return True

    def tell(self) -> None:
        """:raises ProviderError: una richiesta non può partire."""
        if self._why:
            raise ProviderError(self._why)


class FormerHub:
    """Che cosa cambia per un hub scritto come nella 0.12."""

    def __init__(self, preset: ProviderPreset | None, base: str, given: Mapping[str, Any]):
        own = {key: value for key, value in given.items() if preset is None or preset.extra.get(key) != value}
        #: L'indirizzo è di chi chiama: la scheda del fornitore lì non dice niente.
        self.elsewhere = preset is not None and is_elsewhere(preset, base)
        #: Il documento da consegnare non è fra quelli che l'hub sa mandare.
        self.gap = "" if preset is None or self.elsewhere else preset.contract_gap(own)
        chosen = own.get("status_map")
        named = {str(word).strip().lower() for word in chosen} if isinstance(chosen, Mapping) else set()
        self.words = {word: "accepted" for word in _DELIVERY_WORDS if word not in named}


def is_elsewhere(preset: ProviderPreset, typed: str | None) -> bool:
    """L'indirizzo scritto non è uno di quelli della scheda: è di chi chiama."""
    known = [url.rstrip("/") for url in (preset.base_url, preset.sandbox_url) if url]
    return bool(typed) and str(typed).rstrip("/") not in known


def _check_names(preset: ProviderPreset, given: Mapping[str, Any]) -> None:
    """Un argomento che nessuno legge si segnala; se somiglia a uno di quelli
    che scelgono l'ambiente si ferma."""
    for name in preset.unread(given):
        meant = (get_close_matches(name, _NEW_ARGUMENTS, n=1, cutoff=0.8)
                 or [asked for asked in _NEW_ARGUMENTS if len(name) > 2 and asked.startswith(name)])
        if meant:
            raise ProviderConfigError(f"{preset.name}: argomento sconosciuto: {name}. Forse {meant[0]}?")
        notice(f"{preset.name}: l'argomento {name} non è letto da nessuno. Un'opzione dell'adattatore si "
               "passa dentro extra.")


def address_and_shape(preset: ProviderPreset, credentials: dict[str, Any], *,
                      sandbox: bool) -> tuple[str | None, dict[str, Any]]:
    """L'indirizzo e l'``extra`` della configurazione, come li sceglieva la 0.12.

    :raises ProviderConfigError: manca ciò che mancava anche allora.
    """
    _check_names(preset, credentials)
    typed, own = credentials.pop("base_url", None), credentials.pop("extra", None) or {}
    base_url = typed or (preset.sandbox_url if sandbox and preset.sandbox_url and switch_moves(preset)
                         else preset.base_url)
    missing = preset.missing_credentials({**credentials, "extra": own}, base_url=base_url)
    if missing and not (preset.key in _ASKED_A_KEY and credentials.get("api_key") and base_url):
        raise preset.missing_error(missing)
    hub = preset.transport == "hub" or preset.key in _WERE_HUBS
    shape = _SHAPE_BEFORE.get(preset.key, {}) if hub and is_elsewhere(preset, typed) else preset.extra
    extra = {**shape, **own}
    if sandbox and preset.sandbox_auth_url and base_url == preset.sandbox_url:
        # The test API and the test login go together: a demo API host
        # behind a production login is a token the demo host refuses.
        extra.setdefault("auth_url", preset.sandbox_auth_url)
    return base_url, extra
