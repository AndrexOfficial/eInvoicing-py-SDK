"""Com'è andata un'operazione, e che cosa dice di sé il registratore.

Un comando a un registratore ha **tre** esiti, non due: fatto, non fatto, e *non si sa*.
Il terzo capita quando la risposta si perde per strada: lo scontrino può essere uscito,
e ristamparlo «per sicurezza» registra due volte lo stesso incasso. :class:`Outcome` lo
tiene separato dagli altri due e porta con sé il :class:`Mark`, il segno preso un attimo
prima, che serve a scoprirlo dopo.

Tutto qui si salva in JSON e si rilegge: un prodotto tiene l'esito accanto alla vendita.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, fields, replace
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from typing import Any

from .._fields import Fields, optional_member
from ..money import fmt2
from .problems import Problem

__all__ = ["ClosureResult", "IssuedDocument", "Mark", "Outcome", "OutcomeState", "Paper",
           "RegisterDepartment", "RegisterPayment", "RegisterStatus", "Verdict"]

#: Il registratore arrotonda i contanti ai cinque centesimi, e lo fa da solo: sotto questa
#: differenza due totali sono lo stesso scontrino.
ROUNDING = Decimal("0.04")


class OutcomeState(str, Enum):
    """I tre modi in cui può finire un comando."""

    DONE = "done"
    #: Non è successo niente: tolta la causa, il comando si può ripetere.
    NOT_DONE = "not_done"
    #: Non si sa. Il comando **non** va ripetuto finché qualcuno non ha guardato.
    UNKNOWN = "unknown"


class Paper(str, Enum):
    OK = "ok"
    LOW = "low"
    OUT = "out"


def _plain(value: Any) -> Any:
    """Un valore come lo scrive JSON: gli importi in testo, le date in ISO."""
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, Decimal):
        return fmt2(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, (tuple, list)):
        return [_plain(one) for one in value]
    if hasattr(value, "to_dict"):
        return value.to_dict()
    return value


def _written(record: Any) -> dict[str, Any]:
    return {one.name: _plain(getattr(record, one.name)) for one in fields(record)}


@dataclass(frozen=True)
class IssuedDocument:
    """Il documento commerciale uscito, con il numero che gli ha dato il registratore."""

    #: Numero della chiusura a cui apparterrà: quella di oggi non è ancora stata fatta.
    #: ``None``, come per ``number``, se il registratore non sa ridirlo: si legge sulla carta.
    closure: int | None = None
    number: int | None = None
    serial: str = ""
    amount: Decimal | None = None
    #: Ora del registratore, senza fuso: è quella stampata sul documento.
    issued_at: datetime | None = None

    @property
    def reference(self) -> str:
        """``0042-0007``, come sta scritto sullo scontrino. Vuoto se non si conosce."""
        if self.closure is None or self.number is None:
            return ""
        return f"{self.closure:04d}-{self.number:04d}"

    def to_dict(self) -> dict[str, Any]:
        return {**_written(self), "reference": self.reference}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> IssuedDocument:
        read = Fields(data, "documento", root=True)
        return cls(closure=read.whole("closure"), number=read.whole("number"),
                   serial=read.text("serial") or "", amount=read.amount("amount"),
                   issued_at=read.instant("issued_at"))


@dataclass(frozen=True)
class ClosureResult:
    """Una chiusura giornaliera stampata.

    Stampata, non trasmessa: il registratore manda il file per conto suo, anche ore dopo.
    ``files_waiting`` dice quanti ne ha ancora da mandare, e quando torna a zero la
    chiusura è arrivata.
    """

    number: int | None = None
    amount: Decimal | None = None
    serial: str = ""
    files_waiting: int | None = None
    files_rejected: int | None = None
    #: ``True`` quando l'Agenzia ha risposto a *questa* chiusura, ``False`` se è ancora in
    #: coda o è stata scartata, ``None`` se il registratore non lo dice.
    received: bool | None = None

    def to_dict(self) -> dict[str, Any]:
        return _written(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ClosureResult:
        read = Fields(data, "chiusura", root=True)
        return cls(number=read.whole("number"), amount=read.amount("amount"),
                   serial=read.text("serial") or "", files_waiting=read.whole("files_waiting"),
                   files_rejected=read.whole("files_rejected"),
                   received=None if data.get("received") is None else read.flag("received"))


@dataclass(frozen=True)
class RegisterDepartment:
    """Un reparto programmato sull'apparecchio, come lo racconta lui."""

    index: int
    description: str = ""
    rate: Decimal | None = None
    nature: str | None = None
    #: Importo massimo di una riga, se il registratore ne ha uno.
    limit: Decimal | None = None
    #: Chiude lo scontrino dopo la prima vendita: per una vendita di più righe non va.
    closes_receipt: bool = False

    def to_dict(self) -> dict[str, Any]:
        return _written(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RegisterDepartment:
        read = Fields(data, "reparto", root=True)
        return cls(index=read.whole("index") or 0, description=read.text("description") or "",
                   rate=read.amount("rate"), nature=read.text("nature"),
                   limit=read.amount("limit"), closes_receipt=read.flag("closes_receipt"))


@dataclass(frozen=True)
class RegisterPayment:
    """Una forma di pagamento programmata sull'apparecchio."""

    index: str
    description: str = ""
    cash: bool | None = None
    collected: bool | None = None

    def to_dict(self) -> dict[str, Any]:
        return _written(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RegisterPayment:
        read = Fields(data, "pagamento", root=True)
        return cls(index=read.text("index") or "", description=read.text("description") or "",
                   cash=read.flag("cash") if data.get("cash") is not None else None,
                   collected=read.flag("collected") if data.get("collected") is not None else None)


@dataclass(frozen=True)
class RegisterStatus:
    """Lo stato del registratore. Un campo ``None`` è una cosa che lui non sa dire."""

    maker: str = ""
    model: str = ""
    serial: str = ""
    firmware: str = ""
    in_service: bool | None = None
    #: In prova, simulazione o demo: stampa documenti senza valore fiscale.
    training: bool | None = None
    paper: Paper | None = None
    cover_open: bool | None = None
    drawer_open: bool | None = None
    day_open: bool | None = None
    closure_needed: bool | None = None
    document_open: bool | None = None
    #: Chiusure ancora da trasmettere, quelle in ritardo e quelle scartate dall'Agenzia.
    files_waiting: int | None = None
    files_overdue: int | None = None
    files_rejected: int | None = None
    certificate_expires: date | None = None
    last_closure: int | None = None
    last_document: int | None = None
    #: L'ora dell'apparecchio, senza fuso.
    clock: datetime | None = None
    #: Ciò che gli altri campi non sanno dire: un guasto, una matricola inattesa.
    faults: tuple[Problem, ...] = ()
    #: Avvisi che non impediscono di vendere, oltre a quelli che si ricavano dai campi.
    notes: tuple[Problem, ...] = ()

    @property
    def problems(self) -> tuple[Problem, ...]:
        """Che cosa impedisce di emettere un documento adesso, prima il più grave."""
        found = list(self.faults)
        for wrong, problem in (
            (self.in_service is False, Problem.NOT_IN_SERVICE),
            (self.cover_open is True, Problem.COVER_OPEN),
            (self.paper is Paper.OUT and self.cover_open is not True, Problem.PAPER_OUT),
            (self.closure_needed is True, Problem.CLOSURE_NEEDED),
        ):
            if wrong and problem not in found:
                found.append(problem)
        return tuple(found)

    @property
    def warnings(self) -> tuple[Problem, ...]:
        """Che cosa tenere d'occhio, anche se si può vendere."""
        found = list(self.notes)
        for wrong, problem in (
            (self.training is True, Problem.TRAINING_MODE),
            (bool(self.files_rejected), Problem.FILES_REJECTED),
            (bool(self.files_overdue), Problem.FILES_WAITING),
            (self.paper is Paper.LOW, Problem.PAPER_LOW),
            (self.document_open is True, Problem.DOCUMENT_OPEN),
        ):
            if wrong and problem not in found:
                found.append(problem)
        return tuple(found)

    @property
    def ready(self) -> bool:
        return not self.problems

    def to_dict(self) -> dict[str, Any]:
        return {**_written(self), "ready": self.ready, "problems": _plain(self.problems),
                "warnings": _plain(self.warnings)}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RegisterStatus:
        read = Fields(data, "stato", root=True)

        def maybe(key: str) -> bool | None:
            return None if data.get(key) is None else read.flag(key)

        return cls(
            maker=read.text("maker") or "", model=read.text("model") or "",
            serial=read.text("serial") or "", firmware=read.text("firmware") or "",
            in_service=maybe("in_service"), training=maybe("training"),
            paper=optional_member(Paper, read.text("paper"), read.path("paper")),
            cover_open=maybe("cover_open"), drawer_open=maybe("drawer_open"),
            day_open=maybe("day_open"), closure_needed=maybe("closure_needed"),
            document_open=maybe("document_open"), files_waiting=read.whole("files_waiting"),
            files_overdue=read.whole("files_overdue"), files_rejected=read.whole("files_rejected"),
            certificate_expires=read.day("certificate_expires"),
            last_closure=read.whole("last_closure"), last_document=read.whole("last_document"),
            clock=read.instant("clock"),
            faults=tuple(Problem(one) for one in read.texts("faults")),
            notes=tuple(Problem(one) for one in read.texts("notes")))


class Verdict(str, Enum):
    """Che cosa dicono due segni presi prima e dopo un comando senza risposta."""

    ISSUED = "issued"
    NOT_ISSUED = "not_issued"
    UNCLEAR = "unclear"


@dataclass(frozen=True)
class Mark:
    """Dove era arrivato il registratore: il segno da confrontare se la risposta si perde.

    Decidono i **totali della giornata**, non il numero progressivo. Su alcuni apparecchi
    anche uno scontrino annullato a metà consuma il suo numero: dal solo numero sembrerebbe
    uscito. Il numero conta quando i totali non si possono leggere.
    """

    #: Chiusure già fatte: se cambia, in mezzo la giornata è stata chiusa.
    closures: int | None = None
    #: L'ultimo documento della giornata, zero se non ce ne sono ancora.
    number: int | None = None
    #: Totale delle vendite della giornata, e quelli dei resi e degli annulli.
    takings: Decimal | None = None
    refunds: Decimal | None = None
    voids: Decimal | None = None
    #: Importo dell'ultimo documento.
    last_amount: Decimal | None = None

    @classmethod
    def taken(cls, counter: str, amount: Decimal | None, *, closures: int | None = None,
              number: int | None = None, last_amount: Decimal | None = None) -> Mark:
        """Un segno con il solo totale che il documento da emettere farà muovere."""
        totals: dict[str, Any] = {counter: amount}
        return cls(closures=closures, number=number, last_amount=last_amount, **totals)

    def compare(self, after: Mark, *, counter: str, amount: Decimal | None) -> Verdict:
        """Confronta con un segno preso dopo.

        ``counter`` è il totale che il documento avrebbe mosso (``takings``, ``refunds``
        o ``voids``), ``amount`` di quanto.
        """
        if None not in (self.closures, after.closures) and self.closures != after.closures:
            return Verdict.UNCLEAR
        before, now = getattr(self, counter), getattr(after, counter)
        if before is not None and now is not None:
            moved = now - before
            if moved == 0:
                return Verdict.NOT_ISSUED
            return Verdict.ISSUED if _same_amount(moved, amount) else Verdict.UNCLEAR
        if self.number is None or after.number is None:
            return Verdict.UNCLEAR
        if after.number == self.number:
            return Verdict.NOT_ISSUED
        one_more = after.number == self.number + 1
        if one_more and after.last_amount is not None and _same_amount(after.last_amount, amount):
            return Verdict.ISSUED
        return Verdict.UNCLEAR

    def to_dict(self) -> dict[str, Any]:
        return _written(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Mark:
        read = Fields(data, "segno", root=True)
        return cls(closures=read.whole("closures"), number=read.whole("number"),
                   takings=read.amount("takings"), refunds=read.amount("refunds"),
                   voids=read.amount("voids"), last_amount=read.amount("last_amount"))


def _same_amount(found: Decimal, expected: Decimal | None) -> bool:
    return expected is None or abs(found - expected) <= ROUNDING


@dataclass(frozen=True)
class Outcome:
    """Com'è andata, con tutto ciò che serve a mostrarlo e a decidere che cosa fare."""

    #: Il nome dell'operazione (``OperationKind``).
    operation: str
    state: OutcomeState
    problem: Problem | None = None
    #: Le parole del costruttore («PRINTER ERROR 17»), per l'assistenza.
    detail: str = ""
    document: IssuedDocument | None = None
    closure: ClosureResult | None = None
    status: RegisterStatus | None = None
    departments: tuple[RegisterDepartment, ...] = ()
    payments: tuple[RegisterPayment, ...] = ()
    #: Cose andate a buon fine ma da guardare: un arrotondamento, la carta quasi finita.
    warnings: tuple[Problem, ...] = ()
    #: Lo stesso documento uscito altre volte: chi portava l'ha rimandato da sé. ``document`` è
    #: l'ultimo, queste sono le copie in più, da annullare perché contano nell'incasso.
    copies: tuple[IssuedDocument, ...] = ()
    #: Il segno preso prima del comando, per scoprire dopo com'è finita.
    mark: Mark | None = None
    #: Quanto valeva il documento, per lo stesso motivo.
    amount: Decimal | None = field(default=None)

    @property
    def done(self) -> bool:
        return self.state is OutcomeState.DONE

    @property
    def unknown(self) -> bool:
        return self.state is OutcomeState.UNKNOWN

    @property
    def repeatable(self) -> bool:
        """``True`` solo se è certo che non è successo niente."""
        return self.state is OutcomeState.NOT_DONE

    def message(self, locale: str = "it") -> str:
        """Che cosa è successo e che cosa fare, pronto da mostrare. Vuoto se è andata bene."""
        if self.problem is None:
            return ""
        return f"{self.problem.text(locale)} {self.problem.advice(locale)}"

    def with_warning(self, problem: Problem) -> Outcome:
        if problem in self.warnings:
            return self
        return replace(self, warnings=(*self.warnings, problem))

    def to_dict(self) -> dict[str, Any]:
        return _written(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Outcome:
        read = Fields(data, "esito", root=True)

        def inside(key: str, kind: Any) -> Any:
            return None if data.get(key) is None else kind.from_dict(data[key])

        return cls(
            operation=read.required_text("operation"),
            state=read.required_choice(OutcomeState, "state"),
            problem=read.choice(Problem, "problem"), detail=read.text("detail") or "",
            document=inside("document", IssuedDocument), closure=inside("closure", ClosureResult),
            status=inside("status", RegisterStatus),
            departments=tuple(RegisterDepartment.from_dict(one) for one in data.get("departments") or ()),
            payments=tuple(RegisterPayment.from_dict(one) for one in data.get("payments") or ()),
            warnings=tuple(Problem(one) for one in read.texts("warnings")),
            copies=tuple(IssuedDocument.from_dict(one) for one in data.get("copies") or ()),
            mark=inside("mark", Mark), amount=read.amount("amount"))

