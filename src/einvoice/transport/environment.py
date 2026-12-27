"""I tre ambienti di un trasporto e la regola che ne sceglie uno.

=============  ==============================================================
``production``  il documento è vero: solo se lo si chiede per nome
``sandbox``     l'ambiente di prova del fornitore, se ne ha uno
``simulator``   il simulatore di questo pacchetto: niente esce dalla macchina
=============  ==============================================================

La produzione si chiede con ``environment="production"`` o, come prima, con
``sandbox=False``. Tutto il resto è una prova: nessun valore predefinito, nessun
campo vuoto e nessuna variabile d'ambiente la accende.

**Chi vuole una prova e non gli importa quale** chiede :data:`TEST`
(``environment="test"``): è l'ambiente di prova del fornitore quando si può garantire,
altrimenti il simulatore. Non è un quarto ambiente: il trasporto dice quale ha
ottenuto (:mod:`einvoice.transport.trial`).

**L'interruttore del processo**, per staging, CI e portatili:

``EINVOICE_ENVIRONMENT``
    L'ambiente più vicino al vero che il processo può usare. ``sandbox`` ferma
    la produzione; ``simulator`` ferma anche gli ambienti di prova dei
    fornitori, e chi chiede solo ``sandbox=True`` o ``environment="test"`` riceve il
    simulatore. ``test`` vale ``sandbox``. Con ``production`` non cambia niente. Un
    valore sconosciuto ferma tutto.
``EINVOICE_BLOCK_PRODUCTION``
    Qualunque valore diverso da ``0``, ``false``, ``no`` e ``off`` ferma la
    produzione.
"""
from __future__ import annotations

import os
from enum import Enum

from ..errors import ProductionBlocked, ProviderConfigError, SandboxUnavailable

__all__ = [
    "Environment", "TEST", "is_real", "is_test", "resolve_environment", "production_block_reason",
    "process_simulates_only", "ENVIRONMENT_VARIABLE", "BLOCK_PRODUCTION_VARIABLE",
]

#: L'ambiente più vicino al vero ammesso in questo processo.
ENVIRONMENT_VARIABLE = "EINVOICE_ENVIRONMENT"
#: Ferma la produzione in questo processo.
BLOCK_PRODUCTION_VARIABLE = "EINVOICE_BLOCK_PRODUCTION"
#: Una prova, la più vicina al vero che si può garantire: si passa come
#: ``environment`` e diventa ``sandbox`` o ``simulator``.
TEST = "test"

_OFF = frozenset({"", "0", "false", "no", "off"})


class Environment(str, Enum):
    """Dove finisce un documento trasmesso."""

    PRODUCTION = "production"
    SANDBOX = "sandbox"
    SIMULATOR = "simulator"

    def __str__(self) -> str:
        return self.value


_NAMES = ", ".join([*(e.value for e in Environment), TEST])


def _named(value: Environment | str, where: str) -> Environment:
    try:
        return Environment(str(value).strip().lower())
    except ValueError:
        raise ProviderConfigError(
            f"Ambiente sconosciuto in {where}: {str(value)!r}. Ambienti: {_NAMES}.") from None


def is_test(environment: object) -> bool:
    """È stata chiesta una prova senza dire quale (:data:`TEST`)."""
    return (isinstance(environment, str) and not isinstance(environment, Environment)
            and environment.strip().lower() == TEST)


def is_real(environment: str | None) -> bool | None:
    """Ciò che viene da questo ambiente è vero. ``None`` = l'ambiente non si sa."""
    return None if environment is None else environment == Environment.PRODUCTION.value


def _process_ceiling() -> Environment | None:
    raw = os.environ.get(ENVIRONMENT_VARIABLE, "").strip()
    if is_test(raw):
        return Environment.SANDBOX
    return _named(raw, ENVIRONMENT_VARIABLE) if raw else None


def process_simulates_only() -> bool:
    """Questo processo non può usare nemmeno gli ambienti di prova dei fornitori.

    :raises ProviderConfigError: come :func:`production_block_reason`.
    """
    return _process_ceiling() is Environment.SIMULATOR


def production_block_reason() -> str | None:
    """Perché questo processo non può andare in produzione, o ``None``.

    :raises ProviderConfigError: ``EINVOICE_ENVIRONMENT`` ha un valore che non
        è un ambiente. Un refuso non deve riaprire la produzione.
    """
    ceiling = _process_ceiling()
    if ceiling is not None and ceiling is not Environment.PRODUCTION:
        return f"{ENVIRONMENT_VARIABLE}={ceiling.value}"
    raw = os.environ.get(BLOCK_PRODUCTION_VARIABLE, "").strip()
    return None if raw.lower() in _OFF else f"{BLOCK_PRODUCTION_VARIABLE}={raw}"


def _asks_production(sandbox: object) -> bool:
    # Solo un ``False`` (o lo ``0`` di una colonna booleana). Una stringa vuota
    # o un ``None`` di un campo non compilato non sono una richiesta.
    return isinstance(sandbox, int) and not sandbox


def resolve_environment(environment: Environment | str | None = None,
                        sandbox: bool | None = None) -> Environment:
    """L'ambiente da usare, dai due modi di chiederlo.

    ``environment`` è il nome; ``sandbox`` è l'interruttore delle versioni
    precedenti: ``False`` chiede la produzione, ``True`` una prova. Senza
    nessuno dei due è una prova.

    :raises ProviderConfigError: nome sconosciuto, ``environment`` e ``sandbox`` che
        si contraddicono, o :data:`TEST`, che si decide insieme al fornitore.
    :raises ProductionBlocked: la produzione è chiesta e l'interruttore del
        processo la ferma.
    :raises SandboxUnavailable: ``environment="sandbox"`` in un processo che
        ammette solo il simulatore.
    """
    ceiling = _process_ceiling()
    if environment is None:
        chosen = Environment.PRODUCTION if _asks_production(sandbox) else (
            Environment.SIMULATOR if ceiling is Environment.SIMULATOR else Environment.SANDBOX)
    elif is_test(environment):
        raise ProviderConfigError(
            "environment='test' si decide insieme al fornitore: passarlo a transport_for_provider o a "
            "get_transport, o chiedere prima con trial_for.")
    else:
        chosen = _named(environment, "environment")
        if sandbox is not None and _asks_production(sandbox) != (chosen is Environment.PRODUCTION):
            raise ProviderConfigError(
                f"environment={chosen.value!r} e sandbox={sandbox!r} si contraddicono: "
                "basta environment.")
    if chosen is Environment.PRODUCTION:
        reason = production_block_reason()
        if reason:
            raise ProductionBlocked(
                f"Produzione chiesta, ma questo processo non può usarla ({reason}). "
                "Usare environment='sandbox' o 'simulator', oppure togliere la variabile "
                "dove i documenti sono veri.")
    if chosen is Environment.SANDBOX and ceiling is Environment.SIMULATOR:
        raise SandboxUnavailable(
            f"{ENVIRONMENT_VARIABLE}=simulator: questo processo usa solo il simulatore. "
            "Usare environment='simulator'.")
    return chosen
