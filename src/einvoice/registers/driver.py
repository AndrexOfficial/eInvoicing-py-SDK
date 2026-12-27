"""Il giro di ogni comando, uguale per tutte le marche.

Prima di emettere si guarda il registratore e si prende un segno (:class:`~.outcome.Mark`);
poi si manda il documento; se la risposta non basta a dire com'è finita si guarda di nuovo,
e si confronta. Così uno scontrino non esce due volte, e uno mai uscito non risulta emesso.

Un protocollo è una sottoclasse di :class:`RegisterDriver`: sa scrivere le richieste del
suo costruttore e leggerne le risposte. **Non apre connessioni.** I suoi metodi sono
generatori: danno una :class:`~.exchange.RegisterRequest`, ricevono la
:class:`~.exchange.RegisterAnswer`, e alla fine restituiscono un esito. A portare avanti e
indietro pensa chi usa :class:`~.job.RegisterJob`.
"""
from __future__ import annotations

import xml.etree.ElementTree as ET
from abc import ABC, abstractmethod
from collections.abc import Callable, Generator, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, ClassVar, TypeVar

from ..pos import PosPaymentMethod
from .exchange import Failure, RegisterAnswer, RegisterRequest
from .model import Maker, OriginalReceipt, RegisterSale, RegisterSettings, SaleLine, Tender
from .operations import Operation, OperationKind
from .outcome import (
    ROUNDING,
    ClosureResult,
    IssuedDocument,
    Mark,
    Outcome,
    OutcomeState,
    Paper,
    RegisterDepartment,
    RegisterPayment,
    RegisterStatus,
    Verdict,
)
from .problems import Problem
from .text import printable

_T = TypeVar("_T")
Steps = Generator[RegisterRequest, RegisterAnswer, _T]

#: Quante volte si aspetta un registratore impegnato, e quanti secondi ogni volta.
BUSY_TRIES, BUSY_PAUSE = 6, 2.0
#: Dopo una risposta persa il documento può essere ancora in stampa: quando guardare.
LOOKS_AFTER_SILENCE = (3.0, 4.0, 6.0, 8.0)
#: Dopo un «riuscito» che non dice il numero: ha già finito, basta poco.
LOOKS_AFTER_A_YES = (1.0, 2.0, 4.0)
#: Il totale della giornata che ogni documento muove.
COUNTERS = {OperationKind.SALE: "takings", OperationKind.REFUND: "refunds",
            OperationKind.VOID: "voids"}
#: Operazioni che fatte due volte contano due volte.
COUNTED = frozenset({*COUNTERS, OperationKind.Z_REPORT, OperationKind.CASH_IN, OperationKind.CASH_OUT})
#: Come si chiama ogni pagamento sul documento, se chi vende non dà un nome suo.
PAYMENT_WORDS = {
    PosPaymentMethod.CASH: "Contanti", PosPaymentMethod.CARD: "Carta",
    PosPaymentMethod.MEAL_VOUCHER: "Buono pasto", PosPaymentMethod.BANK_TRANSFER: "Bonifico",
    PosPaymentMethod.CHEQUE: "Assegno", PosPaymentMethod.BANKERS_DRAFT: "Assegno circolare",
    PosPaymentMethod.DIRECT_DEBIT: "Addebito", PosPaymentMethod.PAGOPA: "PagoPA",
    PosPaymentMethod.NOT_COLLECTED: "Non riscosso",
    PosPaymentMethod.NOT_COLLECTED_SERVICES: "Non riscosso servizi",
    PosPaymentMethod.NOT_COLLECTED_INVOICED: "Segue fattura",
    PosPaymentMethod.DISCOUNT_AT_PAYMENT: "Sconto a pagare",
    PosPaymentMethod.MULTI_PURPOSE_VOUCHER: "Buono multiuso",
}
#: Impedimenti di una chiusura: gli altri, a cominciare da «serve una chiusura», li toglie lei.
_PHYSICAL = frozenset({Problem.PAPER_OUT, Problem.COVER_OPEN, Problem.PRINTER_FAULT,
                       Problem.WRONG_REGISTER, Problem.TECHNICIAN_NEEDED,
                       Problem.CONFIRM_ON_DEVICE})


@dataclass(frozen=True)
class Reply:
    """Una risposta già letta nella lingua del suo costruttore."""

    ok: bool
    problem: Problem | None = None
    #: Le parole del costruttore, con il suo codice.
    detail: str = ""
    root: ET.Element | None = None
    #: Non ha eseguito niente perché sta facendo altro: si può rimandare.
    busy: bool = False
    #: Non ha eseguito niente, ed è certo: non serve andare a guardare.
    untouched: bool = False
    #: Non dice se ha eseguito.
    uncertain: bool = False
    #: L'ha tenuto in memoria, e uscirà quando si chiude ciò che è aperto dalla tastiera.
    queued: bool = False
    #: Il numero dell'errore, per chi deve leggerlo insieme a ciò che si stava facendo.
    code: int | None = None

    def text(self, name: str) -> str:
        """Il testo del primo elemento con questo nome, ovunque stia."""
        if self.root is None:
            return ""
        for element in self.root.iter():
            if element.tag.rpartition("}")[2] == name:
                return (element.text or "").strip()
        return ""

    def number(self, name: str) -> int | None:
        return whole(self.text(name))


class Stop(Exception):
    """L'operazione finisce qui. Non esce mai da :meth:`RegisterDriver.perform`."""

    def __init__(self, problem: Problem, detail: str = "", *, status: RegisterStatus | None = None):
        super().__init__(problem.value)
        self.problem, self.detail, self.status = problem, detail, status


def whole(text: str | None) -> int | None:
    """Un numero intero, anche con gli zeri davanti, o ``None``."""
    cleaned = (text or "").strip()
    return int(cleaned) if cleaned.isascii() and cleaned.isdigit() else None


def cents(text: str | None) -> Decimal | None:
    """Un importo scritto in centesimi interi, con un eventuale segno davanti."""
    cleaned = (text or "").strip()
    sign = -1 if cleaned.startswith("-") else 1
    number = whole(cleaned.lstrip("+-"))
    return None if number is None else Decimal(sign * number) / 100


def in_cents(amount: Decimal) -> str:
    return str(int(amount * 100))


def silent(answer: RegisterAnswer) -> Reply | None:
    """La lettura di una risposta che non è del registratore: nessuna, o un errore HTTP."""
    if not answer.arrived:
        if answer.failure is Failure.NOT_SENT:
            return Reply(False, Problem.NOT_REACHABLE, answer.detail, untouched=True)
        return Reply(False, Problem.ANSWER_LOST, answer.detail, uncertain=True)
    if answer.status in (401, 403):
        return Reply(False, Problem.CREDENTIALS, f"HTTP {answer.status}", untouched=True)
    if answer.status in (404, 405):
        return Reply(False, Problem.WRONG_SERVICE, f"HTTP {answer.status}", untouched=True)
    if answer.status != 200:
        return Reply(False, Problem.UNREADABLE_ANSWER, f"HTTP {answer.status}", uncertain=True)
    return None


class RegisterDriver(ABC):
    """La lingua di un costruttore."""

    maker: ClassVar[Maker]
    supports: ClassVar[frozenset[OperationKind]]
    #: Ciò che vale se le impostazioni non dicono altro: la programmazione di fabbrica.
    factory_departments: ClassVar[Sequence[RegisterDepartment]] = ()
    factory_payments: ClassVar[Mapping[PosPaymentMethod, str]] = {}
    #: Caratteri di una descrizione, e quelli non ASCII che l'apparecchio stampa.
    description_length: ClassVar[int] = 38
    letters: ClassVar[str] = ""
    forbidden: ClassVar[str] = ""

    def __init__(self, settings: RegisterSettings, at: datetime) -> None:
        if not settings.departments and self.factory_departments:
            settings = replace(settings, departments=self.factory_departments)
        self.settings, self.at = settings, at
        self.departments = tuple(settings.departments)
        self.payments = {**self.factory_payments, **settings.payments}
        #: Che cosa si sta facendo, per i protocolli in cui lo stesso codice cambia significato.
        self.doing = OperationKind.CHECK
        #: Chi porta può rimandare da sé una richiesta già eseguita (vedi :class:`~.job.RegisterJob`).
        self.resends = False

    def signed(self, request: RegisterRequest) -> RegisterRequest:
        """La richiesta con l'accesso alle pagine web dell'apparecchio, dove basta un'intestazione."""
        return request

    # ── ciò che ogni protocollo deve saper fare ────────────────────────

    @classmethod
    @abstractmethod
    def hello(cls) -> RegisterRequest:
        """Una lettura innocua, per capire se all'indirizzo c'è questa marca."""

    @classmethod
    @abstractmethod
    def recognises(cls, answer: RegisterAnswer) -> bool:
        """Se la risposta a :meth:`hello` è di questa marca."""

    @abstractmethod
    def _read(self, request: RegisterRequest, answer: RegisterAnswer) -> Reply:
        """Legge la risposta a una richiesta: riuscita, rifiutata, o non si capisce."""

    @abstractmethod
    def _look(self, pause: float = 0.0) -> Steps[RegisterStatus]:
        """Lo stato che serve prima di un documento, con meno letture possibile."""

    @abstractmethod
    def _full_look(self) -> Steps[RegisterStatus]:
        """Tutto ciò che il registratore sa dire di sé."""

    @abstractmethod
    def _mark(self, counter: str) -> Steps[Mark]:
        """Dove è arrivato: chiusure, ultimo documento e il totale indicato."""

    @abstractmethod
    def _total(self, counter: str) -> Steps[Decimal | None]:
        """Un totale della giornata, con una lettura sola."""

    @abstractmethod
    def _clear(self) -> Steps[None]:
        """Annulla un documento rimasto aperto."""

    @abstractmethod
    def _write_sale(self, sale: RegisterSale) -> list[RegisterRequest]:
        """La vendita intera, da aprire a chiudere."""

    @abstractmethod
    def _write_void(self, original: OriginalReceipt,
                    sale: RegisterSale | None) -> Steps[list[RegisterRequest]]:
        """L'annullo, dopo aver chiesto al registratore se si può."""

    @abstractmethod
    def _write_refund(self, original: OriginalReceipt,
                      returned: RegisterSale) -> Steps[list[RegisterRequest]]:
        """Il reso, dopo aver chiesto al registratore se si può."""

    @abstractmethod
    def _document(self, reply: Reply, before: Mark) -> Steps[IssuedDocument | None]:
        """Il documento appena uscito, o ``None`` se la risposta non basta a dirlo."""

    @abstractmethod
    def _last_document(self, after: Mark) -> Steps[IssuedDocument]:
        """L'ultimo documento, quando si è scoperto guardando che è uscito."""

    @abstractmethod
    def _write_z(self) -> list[RegisterRequest]:
        """La chiusura giornaliera."""

    @abstractmethod
    def _closure(self, reply: Reply | None, before: Mark) -> Steps[ClosureResult]:
        """La chiusura appena fatta."""

    @abstractmethod
    def _write_plain(self, operation: Operation) -> Steps[list[RegisterRequest]]:
        """Un'operazione che non emette documenti: lettura, cassetto, ristampa, contanti."""

    def _finish(self, reply: Reply) -> Steps[Reply]:
        """Controlla che un documento accettato sia anche chiuso, dove la risposta non lo dice."""
        return reply
        yield                                   # pragma: no cover - lo rende un generatore

    def _after_z(self) -> Steps[None]:
        """Ciò che resta da fare dopo una chiusura o una lettura, riuscita o no."""
        return
        yield                                   # pragma: no cover

    def _reason(self, kind: OperationKind, reply: Reply) -> Problem:
        """Il motivo di un documento non uscito: un codice può dire cose diverse secondo il documento."""
        return self._why(reply)

    def _programmed(self) -> Steps[tuple[tuple[RegisterDepartment, ...], tuple[RegisterPayment, ...]]]:
        raise Stop(Problem.UNSUPPORTED)
        yield                                   # pragma: no cover

    def _transmission(self, closure: int) -> Steps[ClosureResult]:
        raise Stop(Problem.UNSUPPORTED)
        yield                                   # pragma: no cover

    # ── eseguire ───────────────────────────────────────────────────────

    def perform(self, operation: Operation) -> Steps[Outcome]:
        """Esegue un'operazione. Non solleva: ogni strada finisce in un :class:`Outcome`."""
        kind = self.doing = operation.kind
        if kind is not OperationKind.SETTLE and kind not in self.supports:
            return Outcome(kind.value, OutcomeState.NOT_DONE, Problem.UNSUPPORTED)
        steps: Callable[[Operation], Steps[Outcome]] = {
            OperationKind.CHECK: self._do_check,
            OperationKind.PROGRAMMING: self._do_programming,
            OperationKind.SALE: self._do_sale,
            OperationKind.VOID: self._do_void,
            OperationKind.REFUND: self._do_refund,
            OperationKind.Z_REPORT: self._do_z,
            OperationKind.TRANSMISSION: self._do_transmission,
            OperationKind.CANCEL_OPEN: self._do_cancel_open,
            OperationKind.SETTLE: self._do_settle,
        }.get(kind, self._do_plain)
        try:
            return (yield from steps(operation))
        except Stop as stop:
            return Outcome(kind.value, OutcomeState.NOT_DONE, stop.problem, stop.detail,
                           status=stop.status)

    def _do_check(self, operation: Operation) -> Steps[Outcome]:
        status = yield from self._full_look()
        return Outcome(operation.kind.value, OutcomeState.DONE, status=status)

    def _do_programming(self, operation: Operation) -> Steps[Outcome]:
        departments, payments = yield from self._programmed()
        return Outcome(operation.kind.value, OutcomeState.DONE, departments=departments,
                       payments=payments)

    def _do_transmission(self, operation: Operation) -> Steps[Outcome]:
        closure = yield from self._transmission(operation.closure or 0)
        return Outcome(operation.kind.value, OutcomeState.DONE, closure=closure)

    def _do_cancel_open(self, operation: Operation) -> Steps[Outcome]:
        status = yield from self._look()
        if status.document_open:
            yield from self._clear()
            status = yield from self._look(1.0)
        if status.document_open:
            raise Stop(self._obstacle(status) or Problem.DOCUMENT_OPEN, status=status)
        return Outcome(operation.kind.value, OutcomeState.DONE, status=status)

    def _do_sale(self, operation: Operation) -> Steps[Outcome]:
        sale = operation.sale
        assert sale is not None
        self._accept(sale)
        requests = self._write_sale(sale)       # prima di toccare l'apparecchio: può mancare un reparto

        def ready() -> Steps[list[RegisterRequest]]:
            return requests
            yield                               # pragma: no cover

        return (yield from self._issue(operation.kind, ready, sale.total))

    def _do_void(self, operation: Operation) -> Steps[Outcome]:
        original, sale = operation.original, operation.sale
        assert original is not None
        return (yield from self._issue(
            operation.kind,
            lambda: self._write_void(original, sale.netted() if sale else None),
            sale.total if sale else None))

    def _do_refund(self, operation: Operation) -> Steps[Outcome]:
        original, returned = operation.original, operation.sale
        assert original is not None and returned is not None
        self._accept(returned)
        return (yield from self._issue(
            operation.kind, lambda: self._write_refund(original, returned.netted()),
            returned.total))

    def _do_plain(self, operation: Operation) -> Steps[Outcome]:
        kind = operation.kind
        if kind is not OperationKind.DRAWER:    # il cassetto si apre subito, anche senza carta
            status = yield from self._at_rest((yield from self._look()))
            if (obstacle := self._obstacle(status)) is not None:
                raise Stop(obstacle, status=status)
        reply = yield from self._deliver((yield from self._write_plain(operation)))
        yield from self._try(self._after_z(), None)
        if reply.ok:
            return Outcome(kind.value, OutcomeState.DONE)
        cash = kind in (OperationKind.CASH_IN, OperationKind.CASH_OUT)
        unknown = reply.uncertain and cash      # una copia in più non sposta denaro
        return Outcome(kind.value, OutcomeState.UNKNOWN if unknown else OutcomeState.NOT_DONE,
                       self._reason(kind, reply), reply.detail)

    # ── un documento ───────────────────────────────────────────────────

    def _issue(self, kind: OperationKind, write: Callable[[], Steps[list[RegisterRequest]]],
               amount: Decimal | None) -> Steps[Outcome]:
        status = yield from self._usable()
        requests = yield from write()
        before = yield from self._mark(COUNTERS[kind])
        reply = yield from self._deliver(requests)
        if reply.untouched:
            raise Stop(self._reason(kind, reply), reply.detail)
        if reply.ok:
            lost = replace(reply, ok=False, problem=Problem.ANSWER_LOST, uncertain=True)
            reply = yield from self._try(self._finish(reply), lost)
        document = (yield from self._try(self._document(reply, before), None)) if reply.ok else None
        if reply.queued:                        # guardare adesso direbbe «non uscito», e uscirà
            return Outcome(kind.value, OutcomeState.UNKNOWN, reply.problem, reply.detail,
                           mark=before, amount=amount)
        if document is None:
            looks = LOOKS_AFTER_A_YES if reply.ok else LOOKS_AFTER_SILENCE
            outcome = yield from self._find_out(kind, before, amount, reply, looks)
        else:
            outcome = Outcome(kind.value, OutcomeState.DONE, document=document, amount=amount)
            if self.resends:
                total = yield from self._try(self._total(COUNTERS[kind]), None)
                outcome = _with_copies(outcome, _how_many(getattr(before, COUNTERS[kind]), total, amount))
        return self._remarks(outcome, status, reply)

    def _usable(self) -> Steps[RegisterStatus]:
        """Il registratore pronto per un documento, o la ragione per cui non lo è."""
        status = yield from self._at_rest((yield from self._look()))
        for problem in status.problems:
            # Un apparecchio mai messo in servizio stampa documenti senza valore: per una prova va bene.
            if not (self.settings.training and problem is Problem.NOT_IN_SERVICE):
                raise Stop(problem, status=status)
        if status.document_open:
            raise Stop(Problem.DOCUMENT_OPEN, status=status)
        self._check_training(status)
        return status

    def _check_training(self, status: RegisterStatus) -> None:
        """Un documento di prova non passa per vero, e una prova non tocca un registratore in servizio."""
        if status.training and not self.settings.training:
            raise Stop(Problem.TRAINING_MODE, status=status)
        if self.settings.training and not status.training and status.in_service is not False:
            raise Stop(Problem.LIVE_REGISTER, status=status)

    def _at_rest(self, status: RegisterStatus) -> Steps[RegisterStatus]:
        """Se c'è un documento aperto aspetta che finisca, e se resta aperto lo annulla.

        È quello che i costruttori stessi fanno prima di ogni scontrino: uno rimasto a
        metà per un guasto bloccherebbe la cassa.
        """
        if not status.document_open:
            return status
        status = yield from self._look(2.0)
        if status.document_open and self._obstacle(status) is None:
            yield from self._clear()
            status = yield from self._look(1.0)
        return status

    def _deliver(self, requests: Iterable[RegisterRequest]) -> Steps[Reply]:
        """Manda i pezzi di un comando uno dopo l'altro, e si ferma al primo che non va."""
        reply, started = Reply(True), False
        for request in requests:
            # «Sono impegnato» può essere la risposta alla seconda copia, mentre stampa la prima.
            doubtful = self.resends and request.acts and self.doing in COUNTED
            for attempt in range(BUSY_TRIES):
                asked = request.after(BUSY_PAUSE) if attempt else request
                reply = self._read(asked, (yield asked))
                if not reply.busy or doubtful:
                    break
            if not reply.ok:
                idle = reply.untouched or reply.busy
                if idle and (started or (doubtful and reply.problem is not Problem.NOT_REACHABLE)):
                    # I pezzi di prima hanno aperto il documento: com'è finita si va a guardare.
                    return replace(reply, untouched=False, uncertain=True)
                return replace(reply, untouched=idle)
            started = True
        return reply

    def _try(self, steps: Steps[_T], otherwise: _T) -> Steps[_T]:
        """Una lettura fatta *dopo* il comando: se non riesce, ciò che è uscito resta uscito."""
        try:
            return (yield from steps)
        except Stop:
            return otherwise

    def _find_out(self, kind: OperationKind, before: Mark, amount: Decimal | None,
                  reply: Reply, looks: Sequence[float]) -> Steps[Outcome]:
        """La risposta non basta: si guarda dove è arrivato il registratore.

        Se ha detto di no, il documento è rimasto aperto a metà: si annulla e si controlla
        una volta. Se non ha detto niente può essere ancora in stampa: si guarda più
        volte, e che non sia uscito si dice solo dopo averlo visto fermo due volte.

        Un documento in coda dietro a uno aperto dalla tastiera non si tocca: annullare
        quello aperto annullerebbe la vendita di qualcun altro.
        """
        counter = COUNTERS[kind]
        refused = not reply.ok and not reply.uncertain
        waits = [1.0] if refused else list(looks)
        seen_still, cleared, left_open = 0, False, False
        while waits:
            wait = waits.pop(0)
            try:
                status = yield from self._look(wait)
                left_open = bool(status.document_open)
                if left_open:
                    seen_still = 0
                    last_chance = (refused or not waits) and not cleared and not reply.queued
                    if last_chance and self._obstacle(status) is None:
                        yield from self._clear()
                        cleared = True
                        waits.append(1.0)
                    continue
                after = yield from self._mark(counter)
            except Stop:
                continue                        # non risponde: si riprova al giro dopo
            verdict = before.compare(after, counter=counter, amount=amount)
            came = _how_many(getattr(before, counter), getattr(after, counter), amount) if self.resends else 1
            if verdict is Verdict.ISSUED or came > 1:
                document = yield from self._try(self._last_document(after), IssuedDocument())
                done = Outcome(kind.value, OutcomeState.DONE, document=document, amount=amount)
                return _with_copies(done, came)
            if verdict is Verdict.UNCLEAR:
                break
            seen_still += 1
            if refused or cleared or seen_still == 2:
                return Outcome(kind.value, OutcomeState.NOT_DONE, self._nothing_came(kind, reply),
                               reply.detail, amount=amount)
        # Un documento rifiutato e ancora aperto non è uscito, di sicuro. Per il resto, non si sa.
        state = OutcomeState.NOT_DONE if refused and left_open else OutcomeState.UNKNOWN
        return Outcome(kind.value, state, self._reason(kind, reply), reply.detail,
                       mark=before if state is OutcomeState.UNKNOWN else None, amount=amount)

    @staticmethod
    def _why(reply: Reply) -> Problem:
        return reply.problem or Problem.ANSWER_LOST

    def _nothing_came(self, kind: OperationKind, reply: Reply) -> Problem:
        """Il motivo quando si è visto che non è uscito niente: «guarda se è uscito» non serve più."""
        if reply.ok:
            return Problem.NOTHING_PRINTED
        found = self._reason(kind, reply)
        silent_ones = (Problem.ANSWER_LOST, Problem.NOT_REACHABLE, Problem.UNREADABLE_ANSWER)
        return Problem.INTERRUPTED if found in silent_ones else found

    def _remarks(self, outcome: Outcome, status: RegisterStatus, reply: Reply) -> Outcome:
        """Gli avvisi di un documento uscito."""
        if not outcome.done:
            return outcome
        found = outcome.document
        for notable, problem in (
            (bool(status.training), Problem.TRAINING_MODE),
            (_differs(found.amount if found else None, outcome.amount), Problem.AMOUNT_DIFFERS),
            (bool(found and found.serial and self.settings.serial
                  and found.serial != self.settings.serial), Problem.WRONG_REGISTER),
            (status.paper is Paper.LOW, Problem.PAPER_LOW),
        ):
            if notable:
                outcome = outcome.with_warning(problem)
        # Un comando riuscito può portare una nota: la carta è finita proprio sull'ultima riga.
        return outcome.with_warning(reply.problem) if reply.ok and reply.problem else outcome

    # ── la chiusura ────────────────────────────────────────────────────

    def _do_z(self, operation: Operation) -> Steps[Outcome]:
        kind = operation.kind.value
        status = yield from self._at_rest((yield from self._look()))
        if (obstacle := self._obstacle(status)) is not None:
            raise Stop(obstacle, status=status)
        if status.document_open:
            raise Stop(Problem.DOCUMENT_OPEN, status=status)
        self._check_training(status)
        if status.day_open is False and not status.closure_needed and not operation.even_if_empty:
            raise Stop(Problem.NOTHING_TO_CLOSE, status=status)
        before = yield from self._mark("takings")
        reply = yield from self._deliver(self._write_z())
        if reply.ok:
            closure = yield from self._try(self._closure(reply, before), self._next_closure(before))
            outcome = Outcome(kind, OutcomeState.DONE, closure=self._first_closure(closure, before))
        elif reply.untouched:
            outcome = Outcome(kind, OutcomeState.NOT_DONE, self._why(reply), reply.detail)
        else:
            outcome = yield from self._find_closure(before, reply, LOOKS_AFTER_SILENCE)
        yield from self._try(self._after_z(), None)
        return outcome

    @staticmethod
    def _next_closure(before: Mark) -> ClosureResult:
        """La chiusura che segue un segno, con ciò che il segno già diceva."""
        return ClosureResult(None if before.closures is None else before.closures + 1, before.takings)

    def _first_closure(self, closure: ClosureResult, before: Mark) -> ClosureResult:
        """Di due chiusure di fila quella della giornata è la prima: la seconda è vuota."""
        first = self._next_closure(before)
        if not self.resends or None in (closure.number, first.number) or closure.number == first.number:
            return closure
        return replace(closure, number=first.number, amount=first.amount)

    def _find_closure(self, before: Mark, reply: Reply, looks: Sequence[float]) -> Steps[Outcome]:
        """Se la chiusura è stata fatta lo dice il loro numero, che cresce di uno.

        Dopo un rifiuto chiaro basta guardare una volta; dopo un silenzio può essere ancora
        in stampa, e che non sia uscita si dice solo dopo averla vista ferma due volte.
        """
        kind, seen_still = OperationKind.Z_REPORT.value, 0
        refused = not reply.ok and not reply.uncertain
        for wait in looks:
            try:
                yield from self._look(wait)
                after = yield from self._mark("takings")
            except Stop:
                continue
            if after.closures is None or before.closures is None:
                break
            if after.closures == before.closures + 1 or (self.resends and after.closures == before.closures + 2):
                closure = yield from self._try(self._closure(None, before), self._next_closure(before))
                return Outcome(kind, OutcomeState.DONE, closure=closure)
            if after.closures != before.closures:
                break
            seen_still += 1
            if refused or seen_still == 2:
                return Outcome(kind, OutcomeState.NOT_DONE,
                               self._nothing_came(OperationKind.Z_REPORT, reply), reply.detail)
        return Outcome(kind, OutcomeState.UNKNOWN, self._why(reply), reply.detail, mark=before)

    def _do_settle(self, operation: Operation) -> Steps[Outcome]:
        kind, mark = operation.settles, operation.mark
        assert kind is not None
        self.doing = kind
        silence = Reply(False, Problem.DOCUMENT_OPEN if operation.queued else Problem.ANSWER_LOST,
                        uncertain=True, queued=operation.queued)
        looks = (0.0, 2.0, 2.0)
        if mark is None or (kind not in COUNTERS and kind is not OperationKind.Z_REPORT):
            return Outcome(kind.value, OutcomeState.UNKNOWN, Problem.ANSWER_LOST,
                           mark=mark, amount=operation.amount)
        if kind is OperationKind.Z_REPORT:
            return (yield from self._find_closure(mark, silence, looks))
        return (yield from self._find_out(kind, mark, operation.amount, silence, looks))

    # ── strumenti per i protocolli ─────────────────────────────────────

    def _ask(self, request: RegisterRequest, *, optional: bool = False) -> Steps[Reply]:
        """Una lettura. Senza risposta si ripete una volta; se è impegnato, si aspetta.

        ``optional`` per ciò che un firmware più vecchio può non conoscere: un rifiuto, o
        una risposta che non si capisce, torna indietro invece di fermare l'operazione.
        """
        silences = 0
        for _ in range(BUSY_TRIES):
            reply = self._read(request, (yield request))
            lost = reply.problem in (Problem.NOT_REACHABLE, Problem.ANSWER_LOST)
            if reply.ok or (optional and not (reply.busy or reply.untouched or lost)):
                return reply
            if reply.busy:
                request = request.after(BUSY_PAUSE)
                continue
            if not lost or silences:
                raise Stop(Problem.NOT_REACHABLE if lost else self._why(reply), reply.detail)
            silences += 1
            request = request.after(1.5)
        raise Stop(Problem.BUSY)

    def _named(self, status: RegisterStatus) -> RegisterStatus:
        """Lo stesso stato, con la marca e il controllo sulla matricola attesa."""
        status = replace(status, maker=self.maker.value)
        wanted = self.settings.serial
        if wanted and status.serial and status.serial != wanted:
            status = replace(status, faults=(Problem.WRONG_REGISTER, *status.faults))
        return status

    @staticmethod
    def _obstacle(status: RegisterStatus) -> Problem | None:
        """Ciò che ferma anche una chiusura o una stampa: carta, coperchio, guasti."""
        return next((one for one in status.problems if one in _PHYSICAL), None)

    @staticmethod
    def _accept(sale: RegisterSale) -> None:
        if (problem := sale.problem()) is not None:
            raise Stop(problem)

    def _department(self, line: SaleLine) -> int:
        """Il reparto che batte una riga: quello indicato, o quello della sua aliquota."""
        if line.department is not None:
            return line.department
        if line.vat_rate is None:
            raise Stop(Problem.DEPARTMENT_MISSING)
        found = self.settings.department_for(line.vat_rate, line.nature)
        if found is None:
            label = f"IVA {line.vat_rate.normalize():f}%" + (f" {line.nature}" if line.nature else "")
            raise Stop(Problem.DEPARTMENT_MISSING, label)
        return found.index

    def _payment(self, tender: Tender) -> str:
        found = self.payments.get(tender.method)
        if not found:
            raise Stop(Problem.PAYMENT_NOT_MAPPED, tender.method.value)
        return found

    @staticmethod
    def _tender_name(tender: Tender) -> str:
        return tender.label.strip() or PAYMENT_WORDS.get(tender.method, "Pagamento")

    def _words(self, text: str, limit: int = 0, fallback: str = "") -> str:
        """Un testo che l'apparecchio sa stampare."""
        return printable(text, limit or self._width(), keep=self.letters,
                         without=self.forbidden, fallback=fallback)

    def _width(self) -> int:
        return self.settings.description_length or self.description_length

    def _described(self, line: SaleLine, *, with_quantity: bool = False) -> str:
        """La descrizione di una riga, con la quantità davanti se il conto non è esatto."""
        text = f"{line.quantity_text()} {line.description}" if with_quantity else line.description
        return self._words(text, fallback="Articolo")

    def _serial_of(self, original: OriginalReceipt) -> str:
        return original.serial or self.settings.serial


def _how_many(before: Decimal | None, now: Decimal | None, amount: Decimal | None) -> int:
    """Quanti documenti di quell'importo hanno mosso il totale. Zero se non torna o non si può dire."""
    if before is None or now is None or not amount:
        return 0
    came = int(((now - before) / amount).to_integral_value(ROUND_HALF_UP))
    return came if came > 0 and abs(now - before - came * amount) <= came * ROUNDING else 0


def _with_copies(outcome: Outcome, came: int) -> Outcome:
    """L'esito di un documento uscito più volte: quello buono è l'ultimo, gli altri sono copie da annullare."""
    if came < 2:
        return outcome
    last = outcome.document or IssuedDocument()
    copies = tuple(replace(last, number=last.number - before if last.number else None)
                   for before in range(came - 1, 0, -1))
    return replace(outcome, copies=copies).with_warning(Problem.PRINTED_TWICE)


def _differs(printed: Decimal | None, expected: Decimal | None) -> bool:
    """Un totale che non è quello chiesto. Ai cinque centesimi dei contanti ne mancano al più due."""
    return printed is not None and expected is not None and abs(printed - expected) > Decimal("0.02")


def requests_with(headers: Mapping[str, str], path: str) -> Callable[..., RegisterRequest]:
    """Le richieste di un protocollo hanno sempre lo stesso indirizzo e la stessa intestazione."""
    def request(body: str, **more: Any) -> RegisterRequest:
        return RegisterRequest(path=path, body=body, headers=headers, **more)

    return request
