"""Una prova con qualunque fornitore, che non può diventare un documento vero.

    transport = transport_for_provider("aruba", environment="test", username="…", password="…")
    transport.environment          # "sandbox": l'ambiente di prova di Aruba
    transport_for_provider("fiscozen", environment="test").environment      # "simulator"

``environment="test"`` chiede una prova senza dire quale, e la ottiene sempre:

* **nell'ambiente di prova del fornitore**, quando ciò che è stato passato basta a
  garantire che lo sia: l'indirizzo è noto o dichiarato, le credenziali ci sono e
  sono di prova;
* **nel simulatore del pacchetto** in ogni altro caso. È lo stesso adattatore: scrive
  le stesse richieste e legge le stesse risposte, e niente esce dalla macchina.

Ciò che manca non è un errore: lo dice :class:`Trial`, che si legge da
``transport.trial`` o, prima di costruire qualcosa, da :func:`trial_for`. Un errore è
ciò che si contraddice, come l'indirizzo della produzione dichiarato di prova.

``"sandbox"`` e ``"simulator"`` restano per chi vuole proprio quello: il primo, dove
non si può garantire, si rifiuta.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from ._address import Address, is_loopback
from ._refusals import sandbox_refusal
from .environment import TEST, Environment, is_test, process_simulates_only

if TYPE_CHECKING:
    from .base import Transport, TransportConfig
    from .presets.model import ProviderPreset
    from .wire import Wire

__all__ = ["TEST", "TRIAL_REASONS", "Trial", "is_simulated", "trial_for"]

#: Gli identificativi che nessun fornitore vero può aver dato: quello del
#: simulatore e quello dell'ambiente di mock. Gli altri del simulatore hanno la
#: forma di uno vero (:func:`einvoice.simulator.is_simulated_id`).
_SIMULATED_IDS = ("SIM-", "mk1~", "A-SIM")

#: Perché la prova si fa lì. Solo ``documented`` è l'ambiente del fornitore.
TRIAL_REASONS = {
    "documented": "Nell'ambiente di prova del fornitore",
    "none": "Il fornitore non ha un ambiente di prova",
    "unknown": "Il fornitore non documenta un ambiente di prova",
    "address": "L'ambiente di prova ha un indirizzo che il fornitore consegna, e non è stato passato",
    "credentials": "Mancano le credenziali di prova",
    "live_credentials": "Le credenziali passate sono quelle vere",
    "confirmation": "Le credenziali non sono dichiarate di prova",
    "adapter": "Il pacchetto non sa ancora parlare con questo fornitore",
    "by_hand": "Il file lo consegna una persona",
    "scenario": "È stato chiesto uno scenario, e solo il simulatore lo segue",
    "process": "Questo processo usa solo il simulatore",
    "simulated": "Il canale è già simulato",
}

#: I perché che hanno una frase nel catalogo. Degli altri basta sapere dove.
_SAID = frozenset({"none", "unknown", "address", "credentials", "live_credentials", "adapter", "by_hand",
                   "scenario", "process"})


@dataclass(frozen=True)
class Trial:
    """Dove si fa una prova, e perché lì."""

    #: La chiave del preset, o il nome del trasporto.
    provider: str
    #: Il nome da mostrare.
    name: str
    #: ``sandbox`` (quello del fornitore) o ``simulator``.
    environment: Environment
    #: Una di :data:`TRIAL_REASONS`.
    reason: str
    #: Le credenziali che servono per usare l'ambiente del fornitore.
    missing: tuple[str, ...] = ()
    #: Ciò che l'ambiente di prova del fornitore non fa, e la pagina dove è scritto.
    notes: str = ""
    source: str = ""
    #: Dove si chiede l'accesso di prova.
    signup_url: str = ""
    #: Che cosa chiede di dichiarare ``confirm_test_credentials``: che siano di prova le
    #: credenziali, o l'azienda (Fatture in Cloud).
    confirms: str = "confirm_test_credentials"

    @property
    def simulated(self) -> bool:
        """Niente esce dalla macchina."""
        return self.environment is Environment.SIMULATOR

    def sentences(self, locale: str | None = "it") -> list[str]:
        """Dove si fa la prova e perché, in ogni lingua del catalogo. Le credenziali che
        mancano hanno il nome che si legge nel modulo."""
        from ..i18n import translate
        from ..onboarding import credential_label

        where = "check.sending_simulated" if self.simulated else "check.sending_test"
        said = [translate(where, locale, platform=self.name)]
        if self.reason == "confirmation":
            said.append(translate(f"credential.{self.confirms}.hint", locale))
        elif self.reason in _SAID:
            said.append(translate(f"trial.{self.reason}", locale, platform=self.name,
                                  credentials=", ".join(credential_label(name, locale)
                                                        for name in self.missing)))
        return said

    def to_dict(self) -> dict[str, Any]:
        """Per JSON."""
        return {"provider": self.provider, "name": self.name, "environment": self.environment.value,
                "reason": self.reason, "missing": list(self.missing), "notes": self.notes or None,
                "source": self.source or None, "signup_url": self.signup_url or None}


def trial_for(key: str, *, sandbox_base_url: str | None = None, confirm_test_credentials: bool = False,
              scenario: str | None = None, wire: Wire | None = None, **credentials: Any) -> Trial:
    """Dove si farebbe una prova con questo fornitore, senza costruire niente.

    Gli argomenti sono quelli di
    :func:`~einvoice.transport.providers.transport_for_provider`; senza, dice come
    si prova un fornitore di cui non si hanno ancora le credenziali.

    :raises ProviderConfigError: fornitore o argomento sconosciuti.
    """
    from .providers import preset_for
    from .registry import class_for

    preset = preset_for(key)
    preset.refuse_unknown(credentials)
    asked = preset._asked(credentials, environment=TEST, sandbox_base_url=sandbox_base_url, wire=wire,
                          confirm_test_credentials=confirm_test_credentials, scenario=scenario)
    return choose(class_for(preset.transport, asked), preset, asked)


def is_simulated(provider_id: object) -> bool:
    """L'identificativo viene di sicuro da una prova simulata."""
    return str(provider_id or "").startswith(_SIMULATED_IDS)


def settle(cls: type[Transport], preset: ProviderPreset | None,
           config: TransportConfig) -> tuple[TransportConfig, Trial | None]:
    """``config`` con l'ambiente deciso, se chiedeva ``test``; altrimenti com'è."""
    if not is_test(config.environment):
        return config, None
    trial = choose(cls, preset, config)
    changes: dict[str, Any] = {"environment": trial.environment, "sandbox": True}
    if trial.simulated:
        if config.wire is not None and not config.wire.simulated:
            changes["wire"] = None  # niente esce: il filo di chi chiama non serve
    elif preset is not None and preset.sandbox_url and not _declared(cls, config) and not (
            _is_test_address(cls, preset, config.base_url)):
        changes["base_url"] = None  # è l'indirizzo dell'account vero
    return replace(config, **changes), trial


def choose(cls: type[Transport], preset: ProviderPreset | None, config: TransportConfig) -> Trial:
    """La prova che si può garantire con questa configurazione."""
    reason, missing = _reason(cls, preset, config)
    real = reason == "documented"
    mark = preset.sandbox_credential if preset else None
    return Trial(
        provider=preset.key if preset else config.name or cls.name,
        name=preset.name if preset else config.name or cls.name,
        environment=Environment.SANDBOX if real else Environment.SIMULATOR,
        reason=reason, missing=missing,
        notes=preset.sandbox_notes if preset else "", source=preset.sandbox_source if preset else "",
        signup_url=preset.sandbox_signup_url if preset else "",
        confirms="confirm_test_account" if mark is not None and mark.confirm else "confirm_test_credentials")


def _reason(cls: type[Transport], preset: ProviderPreset | None,
            config: TransportConfig) -> tuple[str, tuple[str, ...]]:
    declared, extra = _declared(cls, config), config.extra or {}
    if (cls.only_environment is Environment.SIMULATOR or cls.name == "mock"
            or getattr(config.wire, "simulated", False) or (declared and is_loopback(declared))):
        return "simulated", ()
    if process_simulates_only():
        return "process", ()
    if not cls.opens_connections:
        return "by_hand", ()
    if str(extra.get("scenario") or "auto") != "auto":
        return "scenario", ()
    if preset is not None and preset.contract_gap(extra):
        return "adapter", ()
    if sandbox_refusal("", preset, declared=declared, reachable=cls.can_reach_sandbox) is not None:
        status = preset.sandbox_status if preset else "unknown"
        return {"unknown": "unknown", "private": "address"}.get(status, "none"), ()
    return _credentials(preset, config, declared) if preset is not None else ("documented", ())


def _credentials(preset: ProviderPreset, config: TransportConfig,
                 declared: str | None) -> tuple[str, tuple[str, ...]]:
    """Le credenziali ci sono, e sono di prova per quanto si può dire."""
    extra = config.extra or {}
    given = {"api_key": config.api_key, "username": config.username, "password": config.password,
             "company_id": config.company_id, "extra": extra}
    missing = preset.missing_credentials(
        given, base_url=declared or config.base_url or preset.sandbox_url)
    if missing:
        return "credentials", tuple(missing)
    mark = preset.sandbox_credential
    value = str(given.get(mark.credential) or extra.get(mark.credential) or "") if mark else ""
    if mark is not None and mark.live_prefix and value.startswith(mark.live_prefix):
        return "live_credentials", (mark.credential,)
    if preset.sandbox_status != "credentials" or declared:
        return "documented", ()
    if mark is None or mark.confirm:
        confirmed = config.confirm_test_credentials or extra.get("confirm_test_credentials") is True
        return ("documented" if confirmed else "confirmation"), ()
    if mark.prefix and not value.startswith(mark.prefix):
        return "live_credentials", (mark.credential,)
    return "documented", ()


def _declared(cls: type[Transport], config: TransportConfig) -> str | None:
    return cls.declared_sandbox_url(config)


def _is_test_address(cls: type[Transport], preset: ProviderPreset, url: str | None) -> bool:
    """``url`` è uno degli indirizzi di prova documentati."""
    try:
        typed = Address.parse(url or "")
        known = [Address.parse(test) for test in (preset.sandbox_url, preset.sandbox_auth_url, *cls.sandbox_urls)
                 if test]
    except ValueError:
        return False
    return any(address.contains(typed) for address in known)
