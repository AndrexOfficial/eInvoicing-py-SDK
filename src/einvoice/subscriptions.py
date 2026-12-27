"""Abbonamenti e pacchetti: fatturare un periodo, restituirne la parte non goduta.

Una palestra fattura per periodi — un mese, un trimestre, un anno — e poi la
vita succede: il socio recede a metà mese, passa a un piano più caro, si rompe
una gamba e sospende. Ognuna di queste cose è un documento con un numero che
qualcuno ricontrolla.

* **Il periodo sta sulla riga** (``LineItem.period_start`` / ``period_end``,
  ``DataInizioPeriodo`` / ``DataFinePeriodo`` in FatturaPA): la fattura dice che
  cosa copre, e la nota di credito dice che cosa restituisce.
* **Il rimborso pro rata** è una nota di credito **sulla riga dell'abbonamento**
  per la frazione non goduta, con le date del periodo restituito: è una
  quantità frazionaria della stessa riga, quindi il residuo della riga la
  conta (:func:`~einvoice.documents.credit_balance`) e due rimborsi non
  superano mai l'abbonamento. Per i contratti a esecuzione periodica risolti
  per inadempimento, la variazione non si estende alle prestazioni già
  eseguite da entrambe le parti (art. 26 c.9 DPR 633/72, dal 2027 art. 92 c.9
  del testo unico IVA): è proprio la parte non goduta che si storna.
* **Il cambio di piano** è lo storno del non goduto del vecchio e la fattura del
  nuovo per la stessa parte di periodo: due documenti, e la differenza che il
  socio paga o riceve.
* **La sospensione** sposta la fine del periodo (nessun documento) oppure,
  se si preferisce restituire, è un rimborso pro rata dei giorni sospesi.

**Il conto dei giorni è dichiarato**, mai implicito: :class:`DayCount` dice se
il primo e l'ultimo giorno contano. Predefinito: giorni effettivi di
calendario, estremi inclusi — un abbonamento dal 1° al 30 novembre dura 30
giorni, e chi recede dal 16 ne riceve indietro 15. La legge non fissa un
criterio: è il contratto col socio a farlo, e il parametro lo rende esplicito.
"""
from __future__ import annotations

import calendar
import copy
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date as _date
from datetime import timedelta
from decimal import ROUND_DOWN, Decimal
from typing import Any

from .documents import _settle, credit_balance, credit_note_for
from .errors import ValidationError
from .models import Invoice, LineItem
from .money import D, q2

__all__ = [
    "DayCount",
    "add_months",
    "billing_period",
    "period_fraction",
    "prorate",
    "prorated_credit_note",
    "unused_entries_credit_note",
    "PlanChange",
    "change_plan",
    "Suspension",
    "suspend",
]

#: FatturaPA ``QuantitaType`` porta al massimo otto decimali: la quota non
#: goduta si scrive con quelli, troncata (mai arrotondata per eccesso: una
#: quantità restituita oltre la frazione vera storna un centesimo di troppo).
_QUANTITY = Decimal("0.00000001")


@dataclass(frozen=True)
class DayCount:
    """Come si contano i giorni di un intervallo.

    Predefinito: giorni di calendario, primo e ultimo inclusi (``include_start``
    e ``include_end`` veri). ``DayCount(include_end=False)`` conta le notti,
    come un albergo.
    """

    include_start: bool = True
    include_end: bool = True

    def days(self, start: _date, end: _date) -> int:
        if end < start:
            raise ValidationError(f"Intervallo al contrario: dal {start:%d/%m/%Y} al {end:%d/%m/%Y}")
        span = (end - start).days
        if self.include_start and self.include_end:
            return span + 1
        if not self.include_start and not self.include_end:
            return max(span - 1, 0)
        return span


def add_months(day: _date, months: int) -> _date:
    """``day`` spostato di ``months`` mesi; il 31 gennaio più un mese è il 28 (o 29) febbraio."""
    index = day.month - 1 + months
    year, month = day.year + index // 12, index % 12 + 1
    return _date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


def billing_period(start: _date, months: int = 1) -> tuple[_date, _date]:
    """Il periodo di ``months`` mesi che comincia il giorno ``start``: ``(inizio, fine)``.

    La fine è il giorno prima dello stesso giorno ``months`` mesi dopo: dal 15
    gennaio al 14 febbraio, dal 1° al 31 marzo.
    """
    if months < 1:
        raise ValidationError("Un periodo di fatturazione dura almeno un mese")
    return start, add_months(start, months) - timedelta(days=1)


def period_fraction(period_start: _date, period_end: _date, from_day: _date,
                    to_day: _date | None = None, *,
                    convention: DayCount = DayCount()) -> tuple[int, int]:
    """``(giorni della frazione, giorni del periodo)``.

    La frazione va da ``from_day`` a ``to_day`` (predefinito: la fine del
    periodo), contata con ``convention`` come il periodo intero.
    """
    end = to_day or period_end
    if not period_start <= from_day <= end <= period_end:
        raise ValidationError(
            f"La frazione dal {from_day:%d/%m/%Y} al {end:%d/%m/%Y} non sta nel periodo "
            f"dal {period_start:%d/%m/%Y} al {period_end:%d/%m/%Y}")
    total = convention.days(period_start, period_end)
    part = convention.days(from_day, end)
    if total <= 0:
        raise ValidationError("Periodo senza giorni da contare")
    return part, total


def prorate(amount: Decimal | int | str, period_start: _date, period_end: _date,
            from_day: _date, to_day: _date | None = None, *,
            convention: DayCount = DayCount()) -> Decimal:
    """``amount`` per la frazione del periodo, al centesimo (``ROUND_HALF_UP``)."""
    part, total = period_fraction(period_start, period_end, from_day, to_day,
                                  convention=convention)
    return q2(D(amount) * part / total)


def _line_period(invoice: Invoice, line: int, period_start: _date | None,
                 period_end: _date | None) -> tuple[LineItem, _date, _date]:
    if not 0 <= line < len(invoice.lines):
        raise ValidationError(f"Abbonamento: la riga {line + 1} non esiste")
    item = invoice.lines[line]
    start = period_start or item.period_start
    end = period_end or item.period_end
    if start is None or end is None:
        raise ValidationError(
            f"Abbonamento: la riga {line + 1} non dice che periodo copre (period_start, "
            "period_end): indicarlo")
    return item, start, end


def prorated_credit_note(invoice: Invoice, *, line: int, from_day: _date,
                         to_day: _date | None = None, number: str, date: _date,
                         convention: DayCount = DayCount(),
                         already_credited: Sequence[Invoice] = (), reason: str | None = None,
                         period_start: _date | None = None, period_end: _date | None = None,
                         amount: Decimal | int | str | None = None) -> Invoice:
    """La nota di credito della parte **non goduta** di un abbonamento.

    Storna, della riga ``line`` (indice da zero), la frazione di periodo da
    ``from_day`` a ``to_day`` (predefinito: la fine del periodo), contata con
    ``convention``. È una quantità frazionaria della stessa riga, a otto
    decimali e troncata: il residuo della riga la conta, e la somma dei rimborsi
    non supera mai l'abbonamento (``already_credited`` sono le note precedenti).
    La riga della nota porta le date del periodo restituito.

    ``amount``, se il contratto fissa il rimborso in euro, fa dire alla nota
    esattamente quella cifra: lo scarto di arrotondamento — al massimo pochi
    centesimi — va nell'arrotondamento del documento.
    """
    item, start, end = _line_period(invoice, line, period_start, period_end)
    part, total = period_fraction(start, end, from_day, to_day, convention=convention)
    if part == 0:
        raise ValidationError("Abbonamento: nessun giorno da restituire")
    quantity = (item.quantity * part / total).quantize(_QUANTITY, rounding=ROUND_DOWN)
    note = credit_note_for(invoice, number=number, date=date, lines={line: quantity},
                           reason=reason, already_credited=already_credited)
    credited = note.lines[0]
    credited.period_start, credited.period_end = from_day, to_day or end
    if amount is not None:
        wanted = q2(D(amount))
        if abs(wanted - note.total_document()) > Decimal("0.05"):
            raise ValidationError(
                f"Abbonamento: il rimborso di {wanted} non corrisponde alla quota non goduta "
                f"({note.total_document()})")
        left = credit_balance(invoice, already_credited).total
        if wanted > left:
            raise ValidationError(
                f"Abbonamento: il rimborso di {wanted} supera il residuo stornabile ({left})")
        _settle(note, wanted)
    return note


def unused_entries_credit_note(invoice: Invoice, *, line: int, used: int, entries: int,
                               number: str, date: _date,
                               already_credited: Sequence[Invoice] = (),
                               reason: str | None = None) -> Invoice:
    """La nota di credito degli ingressi non usati di un pacchetto.

    ``entries`` è quanti ingressi il pacchetto dava, ``used`` quanti ne sono
    stati usati. Se la riga era già «10 ingressi × prezzo» si stornano i
    rimanenti; se era «1 pacchetto» se ne storna la frazione.
    """
    if not 0 <= used < entries:
        raise ValidationError(f"Pacchetto: {used} ingressi usati su {entries}")
    if not 0 <= line < len(invoice.lines):
        raise ValidationError(f"Pacchetto: la riga {line + 1} non esiste")
    item = invoice.lines[line]
    if item.quantity == entries:
        quantity = Decimal(entries - used)
    else:
        quantity = (item.quantity * (entries - used) / entries).quantize(_QUANTITY,
                                                                          rounding=ROUND_DOWN)
    return credit_note_for(invoice, number=number, date=date, lines={line: quantity},
                           reason=reason, already_credited=already_credited)


@dataclass
class PlanChange:
    """Il cambio di piano: lo storno del vecchio e la fattura del nuovo."""

    credit_note: Invoice
    invoice: Invoice

    @property
    def difference(self) -> Decimal:
        """Quanto il socio paga in più (positivo) o riceve (negativo)."""
        return q2(self.invoice.total_document() - self.credit_note.total_document())


def change_plan(invoice: Invoice, *, line: int, change_on: _date, new_line: LineItem,
                credit_number: str, invoice_number: str, date: _date,
                convention: DayCount = DayCount(),
                already_credited: Sequence[Invoice] = (), reason: str | None = None,
                **overrides: Any) -> PlanChange:
    """Passare a un altro piano dal giorno ``change_on``, fino alla fine del periodo.

    ``new_line`` è il nuovo piano **per il periodo intero** (prezzo e aliquota
    pieni): ne viene fatturata la stessa frazione che del vecchio si storna,
    con le date della frazione. Il periodo è quello della riga ``line`` della
    fattura.
    """
    _item, start, end = _line_period(invoice, line, None, None)
    if not new_line.quantity:
        raise ValidationError("Cambio di piano: la riga del nuovo piano ha quantità zero")
    credit = prorated_credit_note(invoice, line=line, from_day=change_on, number=credit_number,
                                  date=date, convention=convention,
                                  already_credited=already_credited, reason=reason)
    part, total = period_fraction(start, end, change_on, convention=convention)
    charged = copy.deepcopy(new_line)
    charged.quantity = (new_line.quantity * part / total).quantize(_QUANTITY, rounding=ROUND_DOWN)
    ratio = charged.quantity / new_line.quantity
    for discount in charged.discounts:
        discount.amount = q2(discount.amount * ratio)
    charged.period_start, charged.period_end = change_on, end
    fields: dict[str, Any] = {
        "number": invoice_number, "date": date,
        "seller": copy.deepcopy(invoice.seller), "buyer": copy.deepcopy(invoice.buyer),
        "lines": [charged], "currency": invoice.currency,
        "transmission_format": invoice.transmission_format,
        "recipient_code": invoice.recipient_code, "recipient_pec": invoice.recipient_pec,
    }
    fields.update(overrides)
    return PlanChange(credit_note=credit, invoice=Invoice(**fields))


@dataclass(frozen=True)
class Suspension:
    """Una sospensione: quanti giorni, e dove finisce il periodo se lo si allunga."""

    days: int
    period_end: _date


def suspend(period_start: _date, period_end: _date, suspend_from: _date, suspend_to: _date, *,
            convention: DayCount = DayCount()) -> Suspension:
    """I giorni di sospensione, e la nuova fine del periodo che li recupera.

    Allungare il periodo non chiede nessun documento: il socio ha già pagato
    quei giorni e li gode dopo. Per restituirli invece, :func:`prorated_credit_note`
    con ``from_day=suspend_from`` e ``to_day=suspend_to``.
    """
    if not period_start <= suspend_from <= suspend_to <= period_end:
        raise ValidationError(
            f"La sospensione dal {suspend_from:%d/%m/%Y} al {suspend_to:%d/%m/%Y} non sta nel "
            f"periodo dal {period_start:%d/%m/%Y} al {period_end:%d/%m/%Y}")
    days = convention.days(suspend_from, suspend_to)
    return Suspension(days=days, period_end=period_end + timedelta(days=days))
