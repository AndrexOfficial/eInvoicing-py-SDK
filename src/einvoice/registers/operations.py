"""Che cosa si può chiedere a un registratore.

Una :class:`Operation` dice *che cosa*, mai *come*: è la stessa per ogni marca, si salva
in JSON e si rilegge. Chi la esegue è un :class:`~einvoice.registers.RegisterJob`.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from enum import Enum
from typing import Any

from .._fields import Fields
from ..errors import ValidationError
from .model import OriginalReceipt, RegisterSale, _money
from .outcome import Mark, Outcome, _written
from .problems import Problem

__all__ = ["Operation", "OperationKind"]


class OperationKind(str, Enum):
    """Le operazioni, con il nome che finisce in :attr:`Outcome.operation`."""

    #: Lo stato: si legge e basta, non stampa niente.
    CHECK = "check"
    #: Reparti e pagamenti programmati sull'apparecchio.
    PROGRAMMING = "programming"
    SALE = "sale"
    #: Annulla un documento già emesso. Per uno rimasto a metà c'è ``CANCEL_OPEN``.
    VOID = "void"
    REFUND = "refund"
    #: Lettura della giornata, senza chiuderla.
    X_REPORT = "x_report"
    #: Chiusura giornaliera: stampa, azzera e trasmette.
    Z_REPORT = "z_report"
    #: Se una chiusura è arrivata all'Agenzia delle Entrate.
    TRANSMISSION = "transmission"
    DRAWER = "drawer"
    REPRINT = "reprint"
    CASH_IN = "cash_in"
    CASH_OUT = "cash_out"
    #: Un foglio non fiscale: una prova di stampa, un promemoria per il personale.
    TEXT = "text"
    CANCEL_OPEN = "cancel_open"
    #: Scoprire com'è finita un'operazione dall'esito incerto.
    SETTLE = "settle"

    @property
    def fiscal(self) -> bool:
        """Emette un documento commerciale o chiude la giornata."""
        return self in _FISCAL


_FISCAL = frozenset({OperationKind.SALE, OperationKind.VOID, OperationKind.REFUND,
                     OperationKind.Z_REPORT})


@dataclass(frozen=True)
class Operation:
    """Un'operazione da fare. Si costruisce con i metodi qui sotto, non a mano."""

    kind: OperationKind
    #: La vendita, gli articoli resi, o la vendita da annullare quando il registratore
    #: vuole riscriverla.
    sale: RegisterSale | None = None
    original: OriginalReceipt | None = None
    amount: Decimal | None = None
    lines: Sequence[str] = ()
    closure: int | None = None
    #: Per ``SETTLE``: che cosa si stava facendo, e il segno preso prima.
    settles: OperationKind | None = None
    mark: Mark | None = None
    #: Per ``SETTLE``: il documento era in coda dietro a uno aperto dalla tastiera.
    queued: bool = False
    #: Per ``Z_REPORT``: chiudere anche una giornata senza incassi.
    even_if_empty: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "lines", tuple(self.lines))

    @classmethod
    def check(cls) -> Operation:
        return cls(OperationKind.CHECK)

    @classmethod
    def programming(cls) -> Operation:
        return cls(OperationKind.PROGRAMMING)

    @classmethod
    def sell(cls, sale: RegisterSale) -> Operation:
        return cls(OperationKind.SALE, sale=sale)

    @classmethod
    def void(cls, original: OriginalReceipt, sale: RegisterSale | None = None) -> Operation:
        """Annulla uno scontrino.

        ``sale`` è la vendita di origine: la vuole il registratore che non trova lo
        scontrino nella propria memoria, e serve a riconoscere l'importo se la risposta
        si perde. Se il gestionale ce l'ha, conviene darla sempre.
        """
        return cls(OperationKind.VOID, original=original, sale=sale)

    @classmethod
    def refund(cls, original: OriginalReceipt, returned: RegisterSale) -> Operation:
        """Rende uno o più articoli: ``returned`` dice quali e come si restituisce il denaro."""
        return cls(OperationKind.REFUND, original=original, sale=returned)

    @classmethod
    def x_report(cls) -> Operation:
        return cls(OperationKind.X_REPORT)

    @classmethod
    def z_report(cls, *, even_if_empty: bool = False) -> Operation:
        return cls(OperationKind.Z_REPORT, even_if_empty=even_if_empty)

    @classmethod
    def transmission(cls, closure: int) -> Operation:
        return cls(OperationKind.TRANSMISSION, closure=closure)

    @classmethod
    def open_drawer(cls) -> Operation:
        return cls(OperationKind.DRAWER)

    @classmethod
    def reprint(cls) -> Operation:
        """Una copia dell'ultimo documento."""
        return cls(OperationKind.REPRINT)

    @classmethod
    def cash_in(cls, amount: Any) -> Operation:
        return cls(OperationKind.CASH_IN, amount=_positive(amount))

    @classmethod
    def cash_out(cls, amount: Any) -> Operation:
        return cls(OperationKind.CASH_OUT, amount=_positive(amount))

    @classmethod
    def text(cls, lines: Sequence[str]) -> Operation:
        if not lines:
            raise ValidationError("Stampa: manca almeno una riga")
        return cls(OperationKind.TEXT, lines=lines)

    @classmethod
    def cancel_open(cls) -> Operation:
        """Annulla il documento rimasto a metà sull'apparecchio."""
        return cls(OperationKind.CANCEL_OPEN)

    @classmethod
    def settle(cls, uncertain: Outcome) -> Operation:
        """Guarda com'è finita un'operazione dall'esito incerto. Non ripete il comando."""
        if not uncertain.unknown:
            raise ValidationError("Questa operazione ha già un esito")
        return cls(OperationKind.SETTLE, settles=OperationKind(uncertain.operation),
                   mark=uncertain.mark, amount=uncertain.amount,
                   queued=uncertain.problem is Problem.DOCUMENT_OPEN)

    def to_dict(self) -> dict[str, Any]:
        written = _written(self)
        return {key: value for key, value in written.items() if value not in (None, [], False)}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Operation:
        read = Fields(data, "operazione", root=True)

        def inside(key: str, kind: Any) -> Any:
            return None if data.get(key) is None else kind.from_dict(data[key])

        return cls(kind=read.required_choice(OperationKind, "kind"), sale=inside("sale", RegisterSale),
                   original=inside("original", OriginalReceipt), amount=read.amount("amount"),
                   lines=read.texts("lines"), closure=read.whole("closure"),
                   settles=read.choice(OperationKind, "settles"), mark=inside("mark", Mark),
                   queued=read.flag("queued"),
                   even_if_empty=read.flag("even_if_empty"))


def _positive(value: Any) -> Decimal:
    amount = _money(value, "Importo")
    if amount <= 0:
        raise ValidationError("Importo: deve essere maggiore di zero")
    return amount
