"""Che cosa farebbe un invio con questa configurazione. Nessun documento parte.

    report = await transport.check()
    report.ready          # si può mandare
    report.environment    # "sandbox"
    report.addresses      # ("https://demows…", "https://demoauth…")
    report.sentences()    # le stesse cose in parole, in ogni lingua del catalogo

:func:`check_provider` serve prima di avere un trasporto, per la pagina delle
impostazioni e per la riga di comando: dice anche perché non si potrebbe
costruirlo.

L'accesso si prova solo con una chiamata di sola lettura che il fornitore
documenta (:meth:`~einvoice.transport.base.Transport.check_access`). Dove non ce
n'è una, la diagnosi lo dice.
"""
from __future__ import annotations

import inspect
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any

from ..errors import CredentialsRejected, ProductionBlocked, ProviderConfigError, ProviderError, SandboxUnavailable
from .base import ACCESS_CREDENTIALS
from .environment import Environment, is_test, resolve_environment
from .trial import Trial, trial_for

if TYPE_CHECKING:
    from .base import Transport
    from .presets.model import ProviderPreset

__all__ = ["Diagnosis", "SENDING", "ACCESS", "check_provider"]

#: Che cosa farebbe un invio.
SENDING = {
    "real": "Il documento è vero",
    "test": "Il documento resta nell'ambiente di prova del fornitore",
    "simulated": "Il documento resta su questa macchina",
    "file": "Il pacchetto scrive il file, una persona lo consegna",
    "nothing": "Il trasporto non parte",
}

#: Com'è andata la prova dell'accesso.
ACCESS = {
    "accepted": "Le credenziali sono state accettate",
    "refused": "Le credenziali sono state rifiutate",
    "failed": "Il fornitore non ha dato una risposta utile",
    "not_documented": "Il fornitore non documenta una chiamata di sola lettura",
    "not_tried": "Non provato",
}

_SENDING_IN = {Environment.PRODUCTION: "real", Environment.SANDBOX: "test", Environment.SIMULATOR: "simulated"}


@dataclass(frozen=True)
class Diagnosis:
    """Il risultato di una diagnosi."""

    #: La chiave del preset, o il nome del trasporto.
    provider: str
    #: Il nome da mostrare.
    name: str
    #: ``production``, ``sandbox`` o ``simulator``: quello chiesto. ``unknown``
    #: quando si è scritto solo ``sandbox=`` e l'indirizzo è di chi chiama: allora
    #: :attr:`sending` lo tratta come vero.
    environment: str
    #: Una di :data:`SENDING`.
    sending: str
    #: Dove andrebbero le richieste.
    addresses: tuple[str, ...] = ()
    #: Le credenziali che mancano.
    missing: tuple[str, ...] = ()
    #: Una di :data:`ACCESS`.
    access: str = "not_tried"
    #: Che cosa ha risposto il fornitore, quando l'accesso non è riuscito.
    access_error: str = ""
    #: Perché il trasporto non parte.
    problem: str = ""
    #: Ciò che l'ambiente di prova non fa, e la pagina dove è scritto.
    sandbox_notes: str = ""
    sandbox_source: str = ""
    #: Dove si fa la prova e perché lì, per chi l'ha chiesta con ``environment="test"``.
    trial: Trial | None = None

    @property
    def ready(self) -> bool:
        """Niente di noto impedisce un invio."""
        return (self.sending != "nothing" and not self.missing and not self.problem
                and self.access not in ("refused", "failed"))

    def to_dict(self) -> dict[str, Any]:
        """Per JSON. Non contiene credenziali."""
        return {**asdict(self), "addresses": list(self.addresses), "missing": list(self.missing),
                "trial": self.trial.to_dict() if self.trial is not None else None, "ready": self.ready}

    def sentences(self, locale: str | None = "it") -> list[str]:
        """Le stesse cose in parole. :attr:`problem` e :attr:`access_error` sono
        messaggi d'errore e restano com'erano."""
        from ..i18n import translate

        if self.trial is not None and self.sending != "nothing":
            said = self.trial.sentences(locale)
        else:
            said = [] if self.sending == "nothing" else [
                translate(f"check.sending_{self.sending}", locale, platform=self.name)]
        if self.missing:
            said.append(translate("check.missing", locale, credentials=", ".join(self.missing)))
        if self.problem:
            said.append(self.problem)
        if self.access != "not_tried":
            said.append(translate(f"check.access_{self.access}", locale, platform=self.name))
        if self.access_error:
            said.append(self.access_error)
        return said


async def diagnose(transport: Transport, *, access: bool = True) -> Diagnosis:
    """La diagnosi di un trasporto costruito (:meth:`.Transport.check`)."""
    # Quello del cancello: ``transport.environment`` si può riscrivere, e nel mock
    # è il servizio simulato.
    preset, gate = transport.preset, transport._gate
    environment = gate.environment if gate.known else Environment.PRODUCTION
    named = preset if preset is not None and preset.key == (transport.config.name or "").lower() else None
    # Nel simulatore anche un file che di norma consegna una persona resta qui.
    by_hand = not transport.opens_connections and environment is not Environment.SIMULATOR
    sending = "file" if by_hand else _SENDING_IN[environment]
    outcome, error = "not_tried", ""
    if access and transport.opens_connections:
        outcome, error = await _tried(transport)
    return Diagnosis(
        provider=transport.config.name or transport.name,
        name=preset.name if preset is not None else transport.config.name or transport.name,
        environment=str(gate.named), sending=sending, addresses=transport.addresses(),
        missing=_still_missing(transport, named) if named and environment is not Environment.SIMULATOR else (),
        access=outcome, access_error=error, trial=transport.trial, **_sandbox_facts(preset, environment))


async def _tried(transport: Transport) -> tuple[str, str]:
    try:
        return ("accepted" if await transport.check_access() else "not_documented"), ""
    except CredentialsRejected as exc:
        return "refused", str(exc)
    except (ProviderError, ProviderConfigError) as exc:
        return "failed", str(exc)


def _still_missing(transport: Transport, preset: ProviderPreset) -> tuple[str, ...]:
    """Ciò che il preset vuole e la configurazione non ha: un hub costruito a
    mano parte lo stesso, e senza l'azienda scrive a un indirizzo sbagliato.

    Quelle dell'accesso un trasporto costruito le ha, magari in un'altra forma
    (un token già emesso al posto di ``client_id`` e ``client_secret``).
    """
    config = transport.config
    return tuple(name for name in preset.credentials if name not in ACCESS_CREDENTIALS
                 and not (getattr(config, name, None) or config.extra.get(name)))


def _sandbox_facts(preset: ProviderPreset | None, environment: Environment) -> dict[str, str]:
    if preset is None or environment is not Environment.SANDBOX:
        return {}
    return {"sandbox_notes": preset.sandbox_notes, "sandbox_source": preset.sandbox_source}


async def check_provider(key: str, *, environment: Environment | str | None = None,
                         sandbox: bool | None = None, access: bool = True, **options: Any) -> Diagnosis:
    """La diagnosi di un fornitore, con gli stessi argomenti di
    :func:`~einvoice.transport.providers.transport_for_provider`.

    Una configurazione che non basta non solleva: la diagnosi dice cosa manca e
    perché. ``access=False`` non apre nessuna connessione.

    :raises ProviderConfigError: fornitore, ambiente o argomento sconosciuti.
    """
    from .providers import preset_for, transport_for_provider

    preset = preset_for(key)
    named = inspect.signature(transport_for_provider).parameters
    preset.refuse_unknown({name: value for name, value in options.items() if name not in named})
    if is_test(environment):
        return await _check_trial(preset, options, access=access)
    try:
        chosen = resolve_environment(environment, sandbox)
    except (ProductionBlocked, SandboxUnavailable) as exc:
        asked = Environment.PRODUCTION if isinstance(exc, ProductionBlocked) else Environment.SANDBOX
        return _stopped(preset, asked, options, str(exc))
    missing = () if chosen is Environment.SIMULATOR else tuple(preset.missing_credentials(
        options, base_url=options.get("base_url") or (
            options.get("sandbox_base_url") if chosen is Environment.SANDBOX else None)))
    try:
        transport = transport_for_provider(key, environment=chosen, **options)
    except ProviderConfigError as exc:
        # Se mancano solo credenziali lo dice già ``missing``.
        only_missing = missing and not isinstance(exc, ProductionBlocked | SandboxUnavailable)
        return _stopped(preset, chosen, options, "" if only_missing else str(exc), missing)
    return await transport.check(access=access)


async def _check_trial(preset: ProviderPreset, options: dict[str, Any], *, access: bool) -> Diagnosis:
    """Una prova parte sempre, salvo ciò che si contraddice."""
    from .providers import transport_for_provider

    try:
        transport = transport_for_provider(preset.key, environment="test", **options)
    except ProviderConfigError as exc:
        found = trial_for(preset.key, **{name: value for name, value in options.items() if name != "on_request"})
        return _stopped(preset, found.environment, options, str(exc), trial=found)
    return await transport.check(access=access)


def _stopped(preset: ProviderPreset, environment: Environment, options: dict[str, Any], problem: str,
             missing: tuple[str, ...] = (), trial: Trial | None = None) -> Diagnosis:
    """La diagnosi di una configurazione con cui il trasporto non parte."""
    live = (options.get("base_url") or preset.base_url, preset.auth_url)
    test = (options.get("sandbox_base_url") or preset.sandbox_url, preset.sandbox_auth_url)
    known = {Environment.PRODUCTION: live, Environment.SANDBOX: test}.get(environment, ())
    return Diagnosis(
        provider=preset.key, name=preset.name, environment=str(environment), sending="nothing",
        addresses=tuple(str(url) for url in known if url), missing=missing, problem=problem, trial=trial,
        **_sandbox_facts(preset, environment))
