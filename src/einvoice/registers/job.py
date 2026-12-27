"""Un'operazione dall'inizio alla fine, un passo alla volta.

Fra il server di un gestionale e il registratore c'è sempre qualcuno che porta, e chi porta
può sparire a metà: la pagina si chiude, il telefono perde la rete, il server riparte. Un
:class:`RegisterJob` sa sempre qual è la prossima richiesta da portare, si salva in JSON a
ogni passo e si riprende da dov'era::

    job = RegisterJob(settings, Operation.sell(sale))
    while job.pending is not None:
        job.sent()                       # prima di portarla: da qui in poi può essere uscita
        save(job.to_dict())
        job.answer(await bring(job.pending))
        save(job.to_dict())
    job.outcome                          # fatto, non fatto, o non si sa

Quando a portare è lo stesso processo basta ``await job.run(carrier)``.

Per riprendere non serve ricordare a che punto era: le risposte già arrivate si ripassano
una per una al protocollo, che a parità di risposte fa sempre le stesse domande.
"""
from __future__ import annotations

import asyncio
import hashlib
import inspect
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from .._clock import european_clock
from .._fields import Fields
from ..errors import ValidationError
from .custom import CustomDriver
from .driver import RegisterDriver
from .epson import EpsonDriver
from .exchange import Failure, RegisterAnswer, RegisterRequest
from .model import Maker, RegisterSettings
from .operations import Operation
from .outcome import Outcome, OutcomeState
from .problems import Problem
from .rch import RchDriver

__all__ = ["DRIVERS", "Carrier", "RegisterJob", "factory_settings", "hello_to", "identify", "recognises",
           "supported"]

#: Chi parla con ogni marca, nell'ordine in cui conviene chiedere «chi sei» a un indirizzo.
DRIVERS: dict[Maker, type[RegisterDriver]] = {
    Maker.EPSON: EpsonDriver, Maker.RCH: RchDriver, Maker.CUSTOM: CustomDriver}

#: Porta una richiesta e torna con la risposta. Non solleva: una consegna fallita è una
#: :class:`RegisterAnswer` senza stato, e :func:`~.exchange.carry` è già fatta così.
Carrier = Callable[[RegisterRequest], Awaitable[RegisterAnswer]]


def supported(maker: Maker | str) -> frozenset[str]:
    """I nomi delle operazioni che una marca permette a distanza."""
    return frozenset(one.value for one in DRIVERS[Maker(maker)].supports) | {"settle"}


def factory_settings(maker: Maker | str) -> RegisterSettings:
    """Reparti e pagamenti come escono dalla fabbrica, da mostrare come punto di partenza.

    Per RCH e Custom i reparti sono vuoti: di fabbrica non ce ne sono, li programma il tecnico.
    """
    driver = DRIVERS[Maker(maker)]
    return RegisterSettings(Maker(maker), departments=driver.factory_departments, payments=driver.factory_payments)


@dataclass
class _Step:
    """Una richiesta partita, e la risposta se è tornata. Il corpo non si conserva."""

    name: str
    digest: str
    acts: bool
    answer: RegisterAnswer | None = None


def _digest(request: RegisterRequest) -> str:
    # Di una richiesta con una password non resta nemmeno l'impronta: si indovinerebbe.
    body = request.step if request.secret else request.body
    return hashlib.sha256(f"{request.method} {request.path}\n{body}".encode()).hexdigest()[:32]


class RegisterJob:
    """Un'operazione in corso su un registratore.

    ``at`` è l'ora d'inizio: con un fuso diventa ora italiana, senza si prende com'è. Serve
    a confrontare l'orologio dell'apparecchio e resta la stessa quando si riprende.

    ``resends`` se chi porta può rimandare da solo una richiesta già eseguita. Lo fa un
    browser: se il registratore chiude la connessione senza rispondere, Chrome ripete la
    richiesta su una connessione nuova e non lo dice a nessuno. Non si può impedire, si può
    vedere: dopo ogni documento si legge il totale della giornata, e se si è mosso due volte
    l'esito porta le copie in più (:attr:`~.outcome.Outcome.copies`).
    """

    def __init__(self, settings: RegisterSettings, operation: Operation, *, at: datetime | None = None,
                 resends: bool = False):
        self._begin(settings, operation, _shop_time(at or datetime.now(UTC)), resends)

    def _begin(self, settings: RegisterSettings, operation: Operation, at: datetime, resends: bool) -> None:
        self.settings, self.operation, self.at, self.resends = settings, operation, at, resends
        #: La richiesta da portare adesso, o ``None`` quando l'operazione è finita.
        self.pending: RegisterRequest | None = None
        #: Com'è andata, quando ``pending`` è ``None``.
        self.outcome: Outcome | None = None
        self._log: list[_Step] = []
        self._driver = DRIVERS[settings.maker](settings, at)
        self._driver.resends = resends
        self._steps = self._driver.perform(operation)
        self._advance(None)

    def _advance(self, answer: RegisterAnswer | None) -> None:
        try:
            asked = next(self._steps) if answer is None else self._steps.send(answer)
        except StopIteration as finished:
            self.pending, self.outcome = None, finished.value
        else:
            self.pending = self._driver.signed(asked)

    # ── portare avanti ─────────────────────────────────────────────────

    @property
    def turn(self) -> int:
        """Quante risposte sono arrivate. Chi porta la ripete, così una risposta rimandata non conta due volte."""
        return sum(step.answer is not None for step in self._log)

    @property
    def in_flight(self) -> bool:
        """La richiesta è partita e la risposta non è ancora tornata."""
        return bool(self._log) and self._log[-1].answer is None

    @property
    def acted(self) -> bool:
        """È partita almeno una richiesta che può aver cambiato qualcosa."""
        return any(step.acts for step in self._log)

    def sent(self) -> None:
        """Segna che la richiesta sta per partire. Va salvato **prima** di portarla."""
        if self.pending is None:
            raise ValidationError("Operazione già conclusa")
        if not self.in_flight:
            self._log.append(_Step(self.pending.step, _digest(self.pending), self.pending.acts))

    def answer(self, answer: RegisterAnswer, *, turn: int | None = None) -> bool:
        """Consegna una risposta e passa alla richiesta successiva.

        ``turn`` è il numero di richiesta a cui risponde: se quella risposta era già
        arrivata non succede niente, e torna ``False``.
        """
        if turn is not None and turn != self.turn:
            if turn < self.turn:
                return False
            raise ValidationError("Risposta a una richiesta che non è ancora stata fatta")
        self.sent()
        self._log[-1].answer = answer
        self._advance(answer)
        return True

    def abandon(self, detail: str = "") -> None:
        """Chi portava è sparito: se la richiesta era partita la risposta è persa, altrimenti non è mai partita."""
        self.answer(RegisterAnswer.lost(detail) if self.in_flight else RegisterAnswer.not_sent(detail))

    # ── portare da qui ─────────────────────────────────────────────────

    async def run(self, carrier: Carrier, *, keep: Callable[[RegisterJob], Any] | None = None,
                  sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep) -> Outcome:
        """Porta ogni richiesta con ``carrier`` fino all'esito.

        ``keep`` viene chiamata prima e dopo ogni consegna, per salvare: può essere una
        funzione o una coroutine. Un'operazione ripresa con una richiesta già partita la
        considera persa: a portarla era un altro.
        """
        if self.in_flight:
            self.abandon("resumed")
        while (request := self.pending) is not None:
            if request.pause:
                await sleep(request.pause)
            self.sent()
            await _kept(keep, self)
            self.answer(await carrier(request))
            await _kept(keep, self)
        assert self.outcome is not None
        return self.outcome

    def run_sync(self, carrier: Callable[[RegisterRequest], RegisterAnswer], *,
                 sleep: Callable[[float], Any] = time.sleep) -> Outcome:
        """Come :meth:`run`, per chi non ha un ciclo di eventi."""
        if self.in_flight:
            self.abandon("resumed")
        while (request := self.pending) is not None:
            if request.pause:
                sleep(request.pause)
            self.sent()
            self.answer(carrier(request))
        assert self.outcome is not None
        return self.outcome

    # ── salvare e riprendere ───────────────────────────────────────────

    def to_dict(self) -> dict[str, Any]:
        """Tutto ciò che serve a riprendere, tranne le impostazioni dell'apparecchio: le ha già chi salva."""
        return {
            "operation": self.operation.to_dict(), "at": self.at.isoformat(), "resends": self.resends,
            "steps": [{"name": one.name, "digest": one.digest, "acts": one.acts,
                       "answer": one.answer.to_dict() if one.answer else None} for one in self._log],
            "outcome": self.outcome.to_dict() if self.outcome else None,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], settings: RegisterSettings) -> RegisterJob:
        """Riprende un'operazione da ciò che si era salvato.

        Se nel frattempo le impostazioni sono cambiate, o il pacchetto è stato aggiornato,
        le domande possono non essere più le stesse: allora non si inventa come continuare.
        L'esito è incerto se un comando era partito, altrimenti non è successo niente.
        """
        read = Fields(data, "operazione in corso", root=True)
        at = read.instant("at")
        if at is None:
            raise ValidationError("Operazione in corso: manca l'ora d'inizio")
        steps = [_Step(one.required_text("name"), one.required_text("digest"), one.flag("acts"),
                       None if raw.get("answer") is None else RegisterAnswer.from_dict(raw["answer"]))
                 for one, raw in zip(read.objects("steps"), data.get("steps") or (), strict=True)]
        job = cls.__new__(cls)
        job._begin(settings, Operation.from_dict(data["operation"]), _shop_time(at), read.flag("resends"))
        job._replay(steps)
        return job

    def _replay(self, steps: Iterable[_Step]) -> None:
        log = list(steps)
        for step in log:
            if self.pending is None or _digest(self.pending) != step.digest:
                return self._lose_the_thread(log)
            self._log.append(step)
            if step.answer is None:
                return None
            self._advance(step.answer)
        return None

    def _lose_the_thread(self, log: list[_Step]) -> None:
        self._log, self.pending = log, None
        state = OutcomeState.UNKNOWN if self.acted else OutcomeState.NOT_DONE
        problem = Problem.ANSWER_LOST if self.acted else Problem.INTERRUPTED
        self.outcome = Outcome((self.operation.settles or self.operation.kind).value, state, problem)


def _shop_time(when: datetime) -> datetime:
    """L'ora che segna un orologio in negozio, senza fuso come quella dei registratori."""
    return when if when.tzinfo is None else european_clock(when, 1).replace(tzinfo=None)


async def _kept(keep: Callable[[RegisterJob], Any] | None, job: RegisterJob) -> None:
    if keep is not None:
        done = keep(job)
        if inspect.isawaitable(done):
            await done


# ── che apparecchio c'è a un indirizzo ─────────────────────────────────


def hello_to(maker: Maker | str) -> RegisterRequest:
    """Una lettura innocua, che solo quella marca capisce."""
    return DRIVERS[Maker(maker)].hello()


def recognises(maker: Maker | str, answer: RegisterAnswer) -> bool:
    """Se la risposta a :func:`hello_to` è di quella marca."""
    return DRIVERS[Maker(maker)].recognises(answer)


async def identify(carrier: Carrier) -> tuple[Maker | None, Problem | None]:
    """La marca del registratore a cui porta ``carrier``, o perché non si è trovata.

    Prova una lettura per marca e si ferma alla prima che risponde. Non stampa niente.
    """
    problem = Problem.NOT_REACHABLE
    for maker in DRIVERS:
        answer = await carrier(hello_to(maker))
        if recognises(maker, answer):
            return maker, None
        if answer.failure is Failure.NOT_SENT:
            break                               # non c'è nessuno: le altre domande farebbero la stessa fine
        if answer.arrived and problem is not Problem.CREDENTIALS:
            problem = Problem.CREDENTIALS if answer.status in (401, 403) else Problem.WRONG_SERVICE
    return None, problem
