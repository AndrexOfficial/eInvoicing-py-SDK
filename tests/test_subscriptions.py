"""Abbonamenti: il periodo sulla riga, il rimborso pro rata, il cambio di piano.

Il conto dei giorni è dichiarato (``DayCount``); la nota di credito storna una
frazione della stessa riga, così il residuo della riga la conta e due rimborsi
non superano mai l'abbonamento.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from lxml import etree

from einvoice import (
    Address,
    DayCount,
    Invoice,
    LineItem,
    Party,
    ValidationError,
    add_months,
    billing_period,
    build_fattura_xml,
    change_plan,
    credit_balance,
    parse_invoice,
    period_fraction,
    prorate,
    prorated_credit_note,
    suspend,
    unused_entries_credit_note,
)
from einvoice.mock import check_sdi_file
from test_fatturapa_schema import SCHEMA

SELLER = Party(name="Palestra Fit Srl", vat_number="07643520567",
               address=Address("Via Roma 1", "20100", "Milano", "MI"))
MEMBER = Party(first_name="Mario", last_name="Rossi", tax_code="RSSMRA80A01H501U",
               address=Address("Via Verdi 9", "00100", "Roma", "RM"))
NOV = (date(2026, 11, 1), date(2026, 11, 30))


def _subscription(**overrides) -> Invoice:
    fields = {"number": "FT-5", "date": NOV[0], "seller": SELLER, "buyer": MEMBER, "lines": [
        LineItem("Abbonamento mensile", 1, Decimal("49.18"), 22,
                 period_start=NOV[0], period_end=NOV[1])]}
    fields.update(overrides)
    return Invoice(**fields)


def _clean(document: Invoice) -> None:
    xml = build_fattura_xml(document)
    assert SCHEMA.validate(etree.fromstring(xml)), SCHEMA.error_log
    findings = check_sdi_file(xml, received_on=date(2026, 12, 31)).findings
    assert findings == [], [str(f) for f in findings]


def test_days_are_counted_the_declared_way():
    assert DayCount().days(*NOV) == 30
    assert DayCount(include_end=False).days(*NOV) == 29
    assert DayCount(include_start=False, include_end=False).days(*NOV) == 28
    assert period_fraction(*NOV, date(2026, 11, 16)) == (15, 30)
    assert period_fraction(*NOV, date(2026, 11, 16), convention=DayCount(include_end=False)) == (14, 29)
    assert prorate("60.00", *NOV, date(2026, 11, 16)) == Decimal("30.00")
    with pytest.raises(ValidationError, match="non sta nel periodo"):
        period_fraction(*NOV, date(2026, 12, 1))
    with pytest.raises(ValidationError, match="al contrario"):
        DayCount().days(NOV[1], NOV[0])


def test_months_end_where_the_calendar_says():
    assert add_months(date(2026, 1, 31), 1) == date(2026, 2, 28)
    assert add_months(date(2028, 1, 31), 1) == date(2028, 2, 29)
    assert add_months(date(2026, 11, 15), 3) == date(2027, 2, 15)
    assert billing_period(date(2026, 1, 15)) == (date(2026, 1, 15), date(2026, 2, 14))
    assert billing_period(date(2026, 3, 1), 12) == (date(2026, 3, 1), date(2027, 2, 28))


def test_the_unused_half_of_the_month_comes_back_on_the_same_line():
    invoice = _subscription()
    note = prorated_credit_note(invoice, line=0, from_day=date(2026, 11, 16), number="NC-5",
                                date=date(2026, 11, 16))
    (line,) = note.lines
    assert line.description == "Abbonamento mensile" and line.quantity == Decimal("0.5")
    assert (line.period_start, line.period_end) == (date(2026, 11, 16), NOV[1])
    assert note.total_document() == Decimal("30.00")
    _clean(note)
    restored = parse_invoice(build_fattura_xml(note)).lines[0]
    assert (restored.quantity, restored.period_start, restored.period_end) == (
        Decimal("0.5"), date(2026, 11, 16), NOV[1])
    assert credit_balance(invoice, [note]).lines[0].remaining_quantity == Decimal("0.5")


def test_two_refunds_never_pass_the_subscription():
    invoice = _subscription()
    first = prorated_credit_note(invoice, line=0, from_day=date(2026, 11, 11),
                                 to_day=date(2026, 11, 20), number="NC-6", date=date(2026, 11, 21))
    second = prorated_credit_note(invoice, line=0, from_day=date(2026, 11, 21), number="NC-7",
                                  date=date(2026, 11, 21), already_credited=[first])
    assert first.total_document() + second.total_document() <= invoice.total_document()
    with pytest.raises(ValidationError, match="fuori da"):
        prorated_credit_note(invoice, line=0, from_day=date(2026, 11, 1), number="NC-8",
                             date=date(2026, 11, 21), already_credited=[first, second])


def test_a_refund_fixed_by_contract_is_said_to_the_cent():
    invoice = _subscription(lines=[LineItem("Abbonamento mensile", 1, Decimal("40.98"), 22,
                                            period_start=NOV[0], period_end=NOV[1])])
    note = prorated_credit_note(invoice, line=0, from_day=date(2026, 11, 21), number="NC-9",
                                date=date(2026, 11, 21), amount="16.67")
    assert note.total_document() == Decimal("16.67")
    _clean(note)
    with pytest.raises(ValidationError, match="non corrisponde"):
        prorated_credit_note(invoice, line=0, from_day=date(2026, 11, 21), number="NC-9",
                             date=date(2026, 11, 21), amount="20")


def test_a_line_without_a_period_must_be_given_one():
    invoice = _subscription(lines=[LineItem("Abbonamento", 1, Decimal("49.18"), 22)])
    with pytest.raises(ValidationError, match="che periodo copre"):
        prorated_credit_note(invoice, line=0, from_day=date(2026, 11, 16), number="NC-1",
                             date=date(2026, 11, 16))
    note = prorated_credit_note(invoice, line=0, from_day=date(2026, 11, 16), number="NC-1",
                                date=date(2026, 11, 16), period_start=NOV[0], period_end=NOV[1])
    assert note.lines[0].quantity == Decimal("0.5")


def test_changing_plan_credits_the_old_and_bills_the_new_for_the_same_days():
    invoice = _subscription()
    premium = LineItem("Abbonamento premium", 1, Decimal("81.97"), 22)
    change = change_plan(invoice, line=0, change_on=date(2026, 11, 16), new_line=premium,
                         credit_number="NC-10", invoice_number="FT-11", date=date(2026, 11, 16))
    assert change.credit_note.total_document() == Decimal("30.00")
    (charged,) = change.invoice.lines
    assert charged.quantity == Decimal("0.5")
    assert (charged.period_start, charged.period_end) == (date(2026, 11, 16), NOV[1])
    assert change.difference == change.invoice.total_document() - Decimal("30.00")
    assert premium.quantity == 1                                # il piano passato non si tocca
    _clean(change.credit_note)
    _clean(change.invoice)


def test_a_suspension_moves_the_end_or_is_credited():
    pause = suspend(*NOV, date(2026, 11, 10), date(2026, 11, 19))
    assert (pause.days, pause.period_end) == (10, date(2026, 12, 10))
    note = prorated_credit_note(_subscription(), line=0, from_day=date(2026, 11, 10),
                                to_day=date(2026, 11, 19), number="NC-11", date=date(2026, 11, 20))
    assert note.lines[0].quantity == Decimal("0.33333333")
    with pytest.raises(ValidationError, match="non sta nel periodo"):
        suspend(*NOV, date(2026, 11, 25), date(2026, 12, 5))


def test_unused_entries_of_a_package():
    by_entry = _subscription(lines=[LineItem("Ingressi", 10, Decimal("8.20"), 22)])
    note = unused_entries_credit_note(by_entry, line=0, used=4, entries=10, number="NC-12",
                                      date=date(2026, 11, 20))
    assert note.lines[0].quantity == 6
    package = _subscription(lines=[LineItem("Pacchetto 10 ingressi", 1, Decimal("82"), 22)])
    note = unused_entries_credit_note(package, line=0, used=4, entries=10, number="NC-13",
                                      date=date(2026, 11, 20))
    assert note.lines[0].quantity == Decimal("0.6")
    with pytest.raises(ValidationError, match="ingressi usati"):
        unused_entries_credit_note(package, line=0, used=10, entries=10, number="NC-14",
                                   date=date(2026, 11, 20))


def test_six_weekly_refunds_fit_in_the_month():
    """Le frazioni si troncano: arrotondate per eccesso, sei rimborsi da 5/30
    farebbero 1,00000002 abbonamenti e l'ultimo verrebbe rifiutato."""
    invoice = _subscription()
    notes: list[Invoice] = []
    for i, start in enumerate(range(1, 31, 5)):
        notes.append(prorated_credit_note(
            invoice, line=0, from_day=date(2026, 11, start), to_day=date(2026, 11, start + 4),
            number=f"NC-{20 + i}", date=date(2026, 11, 30), already_credited=notes))
    assert sum(n.lines[0].quantity for n in notes) <= 1
    assert sum(n.total_document() for n in notes) <= invoice.total_document()
