"""Gli scenari: cosa deve succedere a un invio, scelto per nome.

    simulated_wire("aruba", scenario="timeout_after")
    simulated_wire("aruba", scenario="rate_limited:2@status+rejected:00404")
    simulated_wire("aruba", scenario=["server_error", "auto"])     # uno per invio

Uno scenario è fatto di uno o più pezzi uniti da ``+``:

* un **guasto del canale** (:data:`FAULTS`): credenziali rifiutate, limite di
  frequenza, risposta persa. Vale per ogni fornitore, che risponde nella sua forma;
* un **esito fiscale** (:data:`OUTCOMES`): sono gli scenari di
  :mod:`einvoice.mock`, con gli stessi nomi e gli stessi codici;
* un **modificatore** (:data:`MODIFIERS`): l'accettazione che tarda, le
  notifiche fuori ordine o ripetute.

La forma di un guasto è ``nome[:argomento][*volte][@operazione]``:

``server_error``            il primo invio riceve un 503, il secondo passa
``server_error:500*2``      due 500, poi passa
``server_error*always``     sempre
``rate_limited:3@status``   un 429 con ``Retry-After: 3`` alla prima lettura dello stato

Le operazioni di tutti sono ``auth`` (l'accesso), ``send``, ``status``,
``access`` (la prova delle credenziali), ``lookup`` (la ricerca di un documento) e
``any``; un servizio può averne di sue (``close`` per KSeF, ``confirm`` per
Fatture in Cloud).

**Per quanto valgono.** Un guasto accade una volta, o le volte scritte: poi il
canale torna sano, come un disservizio che finisce. L'esito fiscale vale per
ogni invio. In una sequenza ogni scenario dura dal suo invio al successivo;
finita la sequenza la rete torna a decidere da sola (``auto``).
"""
from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import timedelta

from ..errors import ProviderConfigError
from ..mock.workflows import SCENARIOS as MOCK_SCENARIOS

__all__ = [
    "FAULTS", "OUTCOMES", "MODIFIERS", "SCENARIOS", "COMMON_OPERATIONS",
    "FaultKind", "Fault", "Plan", "Script", "parse_scenario", "pace", "scenarios_for_operations",
]

#: Le operazioni che ogni servizio riconosce.
COMMON_OPERATIONS = ("any", "auth", "send", "status", "access", "lookup")
#: Un guasto con questo valore colpisce ogni richiesta.
ALWAYS = "always"
#: I guasti che nascono dal guardare le credenziali: una chiamata pubblica non
#: li può dare.
CREDENTIAL_FAULTS = frozenset({"bad_credentials", "expired_token", "forbidden"})


@dataclass(frozen=True)
class FaultKind:
    """Un guasto del canale, uguale per tutti i fornitori."""

    name: str
    description: str
    #: ``connect``: niente parte. ``refuse``: il fornitore risponde con un errore
    #: e non elabora. ``lost``: la risposta non arriva. ``after``: elabora e poi
    #: risponde male.
    phase: str
    #: L'operazione colpita quando lo scenario non la dice.
    operation: str = "send"
    #: Quante richieste colpisce; ``None`` = tutte.
    times: int | None = 1
    #: L'argomento quando lo scenario non lo scrive.
    argument: str = ""


FAULTS: dict[str, FaultKind] = {kind.name: kind for kind in (
    FaultKind("bad_credentials", "Le credenziali sono rifiutate", "refuse", "any", None),
    FaultKind("expired_token", "Il token scade prima del previsto: un 401 su una chiamata",
              "refuse"),
    FaultKind("forbidden", "Le credenziali sono giuste, il permesso manca", "refuse", "send", None),
    FaultKind("rate_limited", "Troppe richieste: 429 con Retry-After (l'argomento, in secondi)",
              "refuse", argument="1"),
    FaultKind("server_error", "Errore 5xx passeggero (l'argomento è il codice): niente è elaborato",
              "refuse", argument="503"),
    FaultKind("outage", "Errore 5xx persistente (l'argomento è il codice) su ogni chiamata",
              "refuse", "any", None, "503"),
    FaultKind("unreachable", "Collegamento rifiutato: niente è partito", "connect", "any"),
    FaultKind("timeout_before", "Tempo scaduto: la richiesta è partita e non è mai stata elaborata",
              "lost"),
    FaultKind("timeout_after", "Tempo scaduto dopo la consegna: elaborata, risposta persa", "lost"),
    FaultKind("gateway_timeout", "Elaborata, ma il gateway risponde 504 (o il codice scritto)",
              "after", argument="504"),
    FaultKind("unreadable", "Elaborata, ma la risposta è una pagina che non si legge", "after"),
)}

#: Gli esiti fiscali: li decide :mod:`einvoice.mock`.
OUTCOMES: dict[str, str] = {
    name: text for name, text in MOCK_SCENARIOS.items() if name not in ("error", "timeout")}

MODIFIERS: dict[str, str] = {
    "late_acceptance": "L'esito finale arriva dopo alcune letture dello stato (l'argomento, 2)",
    "out_of_order": "Le notifiche arrivano dalla più recente alla più vecchia",
    "repeated": "Ogni notifica arriva più volte (l'argomento, 2)",
}

#: Tutti i nomi, per chi sceglie.
SCENARIOS: dict[str, str] = {
    **OUTCOMES, **{name: kind.description for name, kind in FAULTS.items()}, **MODIFIERS}

#: I nomi dello scenario ``mock`` che qui sono guasti del canale.
_ALIASES = {"timeout": "timeout_before", "error": "server_error"}

_PART = re.compile(
    r"^(?P<name>[a-z_]+)(?::(?P<argument>[0-9A-Za-z.,\-]+))?"
    r"(?:\*(?P<times>[0-9]+|always))?(?:@(?P<operation>[a-z_]+))?$")


@dataclass
class Fault:
    """Un guasto armato: quante richieste gli restano da colpire."""

    kind: FaultKind
    argument: str
    operation: str
    #: ``None`` = non si esaurisce.
    remaining: int | None

    @property
    def name(self) -> str:
        return self.kind.name

    @property
    def number(self) -> int:
        """L'argomento come numero (un codice HTTP, dei secondi)."""
        return int(self.argument)

    def hits(self, operation: str) -> bool:
        return self.remaining != 0 and self.operation in ("any", operation)

    def spend(self) -> None:
        if self.remaining is not None:
            self.remaining -= 1


@dataclass
class Plan:
    """Uno scenario letto."""

    text: str = "auto"
    outcome: str = "auto"
    faults: list[Fault] = field(default_factory=list)
    #: Quante letture dello stato precedono l'esito finale.
    pending_reads: int = 0
    out_of_order: bool = False
    repeat: int = 1
    #: La distanza fra un passo e l'altro della rete; ``None`` = i tempi nominali.
    step: timedelta | None = timedelta(0)
    #: Un invio l'ha già usato.
    used: bool = False
    #: L'operazione che un guasto ha fermato prima ancora dell'invio.
    stopped_at: str = ""

    def waits_for(self, operation: str) -> bool:
        """Resta un guasto a numero chiuso per questa operazione."""
        return any(f.remaining is not None and f.hits(operation) for f in self.faults)


def scenarios_for_operations(operations: Iterable[str]) -> dict[str, str]:
    """Gli scenari che un servizio può recitare: senza operazioni non ha un canale, e
    restano gli esiti fiscali."""
    return dict(SCENARIOS if tuple(operations) else OUTCOMES)


def _bad(text: str, why: str) -> ProviderConfigError:
    return ProviderConfigError(f"Scenario {text!r}: {why}.")


def _count(argument: str | None, default: int, text: str) -> int:
    if argument is None:
        return default
    if not argument.isdigit() or int(argument) < 1:
        raise _bad(text, f"{argument!r} deve essere un numero da 1 in su")
    return int(argument)


def _fault(name: str, argument: str | None, times: str | None, operation: str | None,
           text: str) -> Fault:
    kind = FAULTS[name]
    value = argument if argument is not None else kind.argument
    if kind.argument and not value.isdigit():
        raise _bad(text, f"l'argomento di {name} è un numero")
    if argument is not None and not kind.argument:
        raise _bad(text, f"{name} non ha argomenti")
    if name in ("server_error", "outage", "gateway_timeout") and not 500 <= int(value) <= 599:
        raise _bad(text, f"{name} vuole un codice da 500 a 599")
    if times is not None and times != ALWAYS and int(times) < 1:
        raise _bad(text, "un guasto accade almeno una volta")
    remaining = kind.times if times is None else None if times == ALWAYS else int(times)
    return Fault(kind, value, operation or kind.operation, remaining)


def pace(step: timedelta | float | str | None) -> timedelta | None:
    """Il passo dei tempi: secondi, un ``timedelta`` o ``"nominal"`` (quelli della
    rete, che qui si scrivono ``None``). Senza valore, tutto subito."""
    if step is None or step == "":
        return timedelta(0)
    if isinstance(step, timedelta):
        return step
    if step in ("nominal", "real"):
        return None
    try:
        seconds = float(step)
    except ValueError:
        seconds = -1.0
    if seconds < 0:
        raise ProviderConfigError(
            f"Passo dei tempi {step!r}: secondi, da 0 in su, oppure 'nominal'.")
    return timedelta(seconds=seconds)


def parse_scenario(text: str | None, operations: Iterable[str] = COMMON_OPERATIONS) -> Plan:
    """Legge uno scenario.

    ``operations`` sono quelle del servizio a cui è destinato.

    :raises ProviderConfigError: un nome, un argomento o un'operazione che non
        esistono. Un refuso che diventasse ``auto`` farebbe passare una prova
        che non prova niente.
    """
    written = (text or "auto").strip() or "auto"
    plan = Plan(text=written)
    allowed = tuple(operations)
    for piece in written.split("+"):
        found = _PART.match(piece.strip())
        if found is None:
            raise _bad(written, f"{piece!r} non si legge (nome[:argomento][*volte][@operazione])")
        name = _ALIASES.get(found["name"], found["name"])
        argument, times, operation = found["argument"], found["times"], found["operation"]
        if operation is not None and operation not in allowed:
            raise _bad(written, f"operazione {operation!r} sconosciuta per questo fornitore. "
                       f"Disponibili: {', '.join(allowed)}")
        if not allowed and name in (*FAULTS, *MODIFIERS):
            raise _bad(written, f"{name} riguarda il canale, e qui il file lo consegna una persona")
        if name in FAULTS:
            plan.faults.append(_fault(name, argument, times, operation, written))
            continue
        if times is not None or operation is not None:
            raise _bad(written, f"{name} non è un guasto: «*» e «@» non si applicano")
        if name == "late_acceptance":
            plan.pending_reads = _count(argument, 2, written)
        elif name == "repeated":
            plan.repeat = _count(argument, 2, written)
        elif name == "out_of_order":
            plan.out_of_order = True
        elif name in OUTCOMES:
            if plan.outcome != "auto":
                raise _bad(written, "due esiti fiscali per lo stesso invio")
            plan.outcome = f"{name}:{argument}" if argument else name
        else:
            raise _bad(written, f"nome sconosciuto {name!r}. Disponibili: {', '.join(SCENARIOS)}")
    return plan


class Script:
    """Cosa succede a ogni invio, uno dopo l'altro."""

    def __init__(self, scenario: str | Sequence[str] | None = "auto", *,
                 operations: Iterable[str] = COMMON_OPERATIONS,
                 step: timedelta | float | str | None = 0) -> None:
        self.operations = tuple(operations)
        self.step = pace(step)
        self._queue: list[Plan] = []
        if scenario is None or isinstance(scenario, str):
            self._default = self.current = self._read(scenario)
        else:
            self._default = self._read("auto")
            self._queue = [self._read(text) for text in scenario]
            # Il primo vale da subito: l'accesso che precede il primo invio ne fa parte.
            self.current = self._queue.pop(0) if self._queue else self._default

    def _read(self, text: str | None) -> Plan:
        plan = parse_scenario(text, self.operations)
        plan.step = self.step
        return plan

    def next_scenario(self, *scenarios: str) -> None:
        """Gli scenari dei prossimi invii, uno per invio, in coda a quelli già chiesti."""
        self._queue += [self._read(text) for text in scenarios]

    @property
    def waiting(self) -> list[str]:
        """Gli scenari che aspettano il loro invio."""
        return [plan.text for plan in self._queue]

    def arrive(self, operation: str, *, begins: bool) -> Plan:
        """Una richiesta arriva: dice quale scenario la riguarda.

        ``begins`` dice che con questa comincia un invio.
        """
        if begins:
            return self._begin_send(operation)
        current = self.current
        if current.stopped_at == operation and not current.used and not current.waits_for(operation):
            # L'accesso rifiutato ha già chiuso quell'invio: chi bussa di nuovo
            # ne comincia un altro.
            self._advance()
        return self.current

    def _advance(self) -> None:
        self.current = self._queue.pop(0) if self._queue else self._default

    def _begin_send(self, operation: str) -> Plan:
        current = self.current
        unfinished = current.waits_for("send") or current.waits_for(operation)
        if current is self._default or (current.used and not unfinished):
            self._advance()
        self.current.used = True
        return self.current

    def fault_for(self, operation: str, *, public: bool = False) -> Fault | None:
        """Il guasto che colpisce questa richiesta, se c'è.

        ``public``: l'operazione non guarda le credenziali.
        """
        for fault in self.current.faults:
            if fault.hits(operation) and not (public and fault.name in CREDENTIAL_FAULTS):
                fault.spend()
                if not self.current.used:
                    self.current.stopped_at = operation
                return fault
        return None
