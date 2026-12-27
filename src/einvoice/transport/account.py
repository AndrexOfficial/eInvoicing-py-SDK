"""Il collegamento di un cliente con il suo fornitore, con le prove tenute a parte.

Un prodotto conserva, per ogni cliente, il fornitore, le credenziali e dove vanno i
documenti. Le credenziali vere e quelle di prova sono due cose: con un campo solo chi
prova usa quelle vere, e chi va in produzione dimentica quelle di prova.

    account = ProviderAccount("aruba", environment="test",
                              credentials={"username": "…", "password": "…"},
                              test_credentials={"username": "…", "password": "…"})
    transport = account.transport()             # l'ambiente di prova di Aruba
    account.environment = "production"
    transport = account.transport()             # documenti veri, credenziali vere

Senza credenziali di prova la prova si fa nel simulatore: quelle vere non si usano mai
per provare. Lo stato di un documento si chiede all'ambiente in cui è partito
(``SubmissionResult.environment``, da salvare accanto al documento)::

    account.transport(document.environment).fetch_status(document.provider_id)

:meth:`ProviderAccount.to_dict` contiene le credenziali: va cifrato prima di salvarlo.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from .._notice import silent
from ..errors import ProviderConfigError, SandboxUnavailable
from ._address import Address
from .diagnosis import Diagnosis, check_provider
from .environment import TEST, Environment, is_test
from .providers import preset_for, transport_for_provider
from .trial import Trial, trial_for

if TYPE_CHECKING:
    from .base import Transport
    from .events import RequestListener
    from .presets.model import ProviderPreset
    from .wire import Wire

__all__ = ["ProviderAccount"]

#: Ciò che accompagna le credenziali di prova, e con quelle vere non ha senso.
_TRIAL_ONLY = ("sandbox_base_url", "confirm_test_credentials")
_YES = frozenset({"true", "1", "yes", "on"})
#: Scelte dell'account e del processo, non credenziali: fra quelle si perderebbero.
_NOT_CREDENTIALS = frozenset({"environment", "sandbox", "scenario", "wire", "on_request", "access", "key", "provider"})


def _only_credentials(provider: str, given: Mapping[str, Any]) -> dict[str, Any]:
    """Una copia. Un nome che non è una credenziale prenderebbe il posto di una scelta dell'account."""
    if odd := sorted(_NOT_CREDENTIALS.intersection(given)):
        raise ProviderConfigError(f"{preset_for(provider).name}: {', '.join(odd)}: non fra le credenziali.")
    return dict(given)


def _confirmed(value: object) -> bool:
    """Una dichiarazione, anche quando arriva dal testo di un modulo."""
    return str(value).strip().lower() in _YES


def _named(environment: Environment | str) -> str:
    if is_test(environment):
        return TEST
    try:
        return Environment(str(environment).strip().lower()).value
    except ValueError:
        names = ", ".join([TEST, *(e.value for e in Environment)])
        raise ProviderConfigError(f"Ambiente sconosciuto: {str(environment)!r}. Ambienti: {names}.") from None


@dataclass
class ProviderAccount:
    """Un fornitore, le sue credenziali e dove vanno i documenti."""

    #: La chiave del preset.
    provider: str
    #: ``test`` (una prova) o ``production`` (documenti veri). Valgono anche
    #: ``sandbox`` e ``simulator``, per chi vuole proprio quelli.
    environment: str = TEST
    #: Quelle vere, coi nomi di ``ProviderPreset.credentials``, più ``base_url`` ed
    #: ``extra`` dove servono.
    credentials: dict[str, Any] = field(default_factory=dict, repr=False)
    #: Quelle di prova. ``base_url`` qui è l'indirizzo di prova.
    test_credentials: dict[str, Any] = field(default_factory=dict, repr=False)
    #: Che cosa succede alle prove (:data:`einvoice.simulator.SCENARIOS`). Diverso da
    #: ``auto``, la prova si fa nel simulatore: è l'unico che lo segue.
    scenario: str = "auto"

    def __post_init__(self) -> None:
        self.provider = preset_for(self.provider).key
        self.environment = _named(self.environment)

    @classmethod
    def from_switch(cls, provider: str, credentials: Mapping[str, Any], *,
                    sandbox: bool) -> ProviderAccount | None:
        """L'account di chi aveva un gruppo solo di credenziali e l'interruttore
        ``sandbox``, senza cambiare dove vanno i suoi documenti.

        Con ``sandbox=True`` l'account è in prova solo dove l'interruttore portava
        davvero a una prova. Altrove i documenti erano veri, e resta in produzione.
        ``None`` = non si sa, perché l'indirizzo è di chi l'ha scritto: lo deve dire una
        persona.
        """
        given = _only_credentials(provider, credentials)
        where = _where_the_switch_led(provider, given, sandbox=sandbox)
        if where is None:
            return None
        live = {name: value for name, value in given.items() if name not in _TRIAL_ONLY}
        if where == Environment.PRODUCTION.value:
            return cls(provider, where, credentials=live)
        # Accanto a ``sandbox_base_url``, ``base_url`` è l'indirizzo dell'account vero.
        address = given.pop("base_url", None) if given.get("sandbox_base_url") else None
        return cls(provider, TEST, credentials={"base_url": address} if address else {}, test_credentials=given)

    @property
    def preset(self) -> ProviderPreset:
        """La scheda del fornitore."""
        return preset_for(self.provider)

    @property
    def is_live(self) -> bool:
        """I documenti sono veri."""
        return _named(self.environment) == Environment.PRODUCTION.value

    def trial(self) -> Trial:
        """Dove si fanno le prove di questo account, e perché lì."""
        return trial_for(self.provider, scenario=self.scenario, **self._given(TEST))

    def transport(self, environment: Environment | str | None = None, *, wire: Wire | None = None,
                  on_request: RequestListener | None = None, extra: Mapping[str, Any] | None = None,
                  timeout: float | None = None) -> Transport:
        """Il trasporto, nell'ambiente scelto o in quello dato.

        ``extra`` si unisce a quello delle credenziali (la cartella dei file, i dati di
        chi trasmette).

        :raises ProviderConfigError: mancano credenziali vere, o quelle di prova sono
            le stesse della produzione.
        :raises SandboxUnavailable: l'indirizzo di prova è quello della produzione; con
            ``sandbox``, anche quando la prova del fornitore non si può garantire.
        :raises ProductionBlocked: il processo non può andare in produzione.
        """
        named = _named(environment or self.environment)
        given = self._given(named)
        if extra:
            given["extra"] = {**(given.get("extra") or {}), **extra}
        if timeout is not None:
            given["timeout"] = timeout
        if named in (TEST, Environment.SIMULATOR.value) and self.scenario != "auto":
            given["scenario"] = self.scenario
        return transport_for_provider(self.provider, environment=named, wire=wire, on_request=on_request, **given)

    async def check(self, environment: Environment | str | None = None, *, access: bool = True) -> Diagnosis:
        """Che cosa farebbe un invio, senza mandare niente (:func:`.check_provider`)."""
        named = _named(environment or self.environment)
        return await check_provider(self.provider, environment=named, access=access, **self._given(named))

    def to_dict(self) -> dict[str, Any]:
        """Per salvarlo, cifrato: **contiene le credenziali**."""
        return {"provider": self.provider, "environment": self.environment, "scenario": self.scenario,
                "credentials": dict(self.credentials), "test_credentials": dict(self.test_credentials)}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ProviderAccount:
        """L'inverso di :meth:`to_dict`."""
        return cls(provider=str(data["provider"]), environment=str(data.get("environment") or TEST),
                   credentials=dict(data.get("credentials") or {}),
                   test_credentials=dict(data.get("test_credentials") or {}),
                   scenario=str(data.get("scenario") or "auto"))

    # ── le credenziali di un ambiente ──────────────────────────────────

    def _given(self, environment: str) -> dict[str, Any]:
        """Gli argomenti di ``transport_for_provider`` per questo ambiente."""
        live = environment == Environment.PRODUCTION.value
        given = _only_credentials(self.provider, self.credentials if live else self.test_credentials)
        if live:
            return {name: value for name, value in given.items() if name not in _TRIAL_ONLY}
        address, preset = given.pop("base_url", None), self.preset
        if _own_address(address, preset):
            given.setdefault("sandbox_base_url", address)
        given["confirm_test_credentials"] = _confirmed(given.get("confirm_test_credentials"))
        if not given.get("sandbox_base_url"):
            given.pop("sandbox_base_url", None)
            self._refuse_the_live_ones(preset, given)
        elif _same_place(self.credentials.get("base_url"), given["sandbox_base_url"], preset):
            raise SandboxUnavailable(
                f"{preset.name}: l'indirizzo di prova è quello della produzione, e lì il documento sarebbe vero.")
        return given

    def _refuse_the_live_ones(self, preset: ProviderPreset, given: Mapping[str, Any]) -> None:
        """Dove prova e produzione hanno lo stesso indirizzo decide la credenziale: con
        quelle vere copiate fra quelle di prova il documento sarebbe vero.

        Dove di prova è l'azienda, basta che sia la stessa: una seconda chiave apre lo
        stesso account, e la prova ci lascerebbe un documento col suo numero."""
        if preset.sandbox_status != "credentials":
            return
        mark = preset.sandbox_credential
        by_company = mark is not None and mark.confirm
        live = {name: _as_text(self.credentials.get(name))
                for name in (("company_id",) if by_company else preset.credentials)}
        live = {name: value for name, value in live.items() if value}
        if not live or any(_as_text(given.get(name)) != value for name, value in live.items()):
            return
        raise ProviderConfigError(
            f"{preset.name}: l'azienda di prova è quella della produzione, e la prova ci lascerebbe un "
            "documento col suo numero. Serve un'azienda di prova." if by_company else
            f"{preset.name}: le credenziali di prova sono le stesse della produzione, e qui l'indirizzo è "
            "uno solo: il documento sarebbe vero.")


def _own_address(url: object, preset: ProviderPreset) -> bool:
    """L'indirizzo è di chi l'ha scritto, non uno dei due della scheda."""
    return bool(url) and str(url).rstrip("/") not in {
        known.rstrip("/") for known in (preset.base_url, preset.sandbox_url) if known}


def _same_place(live: object, declared: object, preset: ProviderPreset) -> bool:
    """L'indirizzo dichiarato di prova porta dove porta quello vero. Di molti fornitori il pacchetto
    non conosce la produzione: la dice solo chi ha scritto le credenziali."""
    real, trial = _address(live), _address(declared)
    if real is None or trial is None or not real.overlaps(trial):
        return False
    # Un indirizzo di prova documentato resta di prova, anche scritto al posto sbagliato.
    documented = _address(preset.sandbox_url)
    return documented is None or not documented.contains(real)


def _address(url: object) -> Address | None:
    """``None`` se manca o non si legge: in chiaro o cifrato, lo stesso host è lo stesso posto."""
    try:
        address = Address.parse(str(url or "").strip())
    except ValueError:
        return None
    return replace(address, scheme="https", port=443) if (address.scheme, address.port) == ("http", 80) else address


def _as_text(value: object) -> str:
    """Come si confronta: ``123`` da un modulo e ``"123"`` da un altro sono la stessa azienda."""
    return "" if value is None else str(value).strip()


def _where_the_switch_led(provider: str, credentials: Mapping[str, Any], *, sandbox: bool) -> str | None:
    """Dove andavano i documenti con ``sandbox`` da solo: ``production``, ``sandbox`` o,
    se non si sa, ``None``."""
    if not sandbox:
        return Environment.PRODUCTION.value
    if credentials.get("sandbox_base_url") or _confirmed(credentials.get("confirm_test_credentials")):
        return Environment.SANDBOX.value  # lo ha dichiarato chi le ha scritte
    given = {name: value for name, value in credentials.items() if name not in _TRIAL_ONLY}
    try:
        with silent():
            transport = transport_for_provider(provider, sandbox=True, **given)
    except ProviderConfigError:
        # Così com'era non è mai partito niente. Un indirizzo scritto a mano però resterebbe
        # fra quelli di prova, e di chi sia non lo sa nessuno.
        return None if _own_address(credentials.get("base_url"), preset_for(provider)) else Environment.SANDBOX.value
    if not transport.opens_connections:
        return Environment.PRODUCTION.value  # il file lo consegna una persona, ed è vero
    gate = transport._gate  # ``transport.environment`` di KSeF e SdICoop ha parole sue
    return gate.environment.value if gate.known else None
