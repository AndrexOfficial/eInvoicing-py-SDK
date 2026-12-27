"""Registri grandi e dati scritti male: i conti dell'anno arrivano in fondo.

Una palestra con duemila rate che scadono il primo del mese, un numero di fattura
digitato senza la barra, una data impossibile in una causale: nessuno è un attacco, e
ognuno fermava un'elaborazione.
"""
from __future__ import annotations

import time
import tracemalloc
from datetime import date, timedelta
from decimal import Decimal

import pytest

from einvoice import Address, Invoice, LineItem, Party
from einvoice.commerce import NumberFormat, check_sequence
from einvoice.errors import ValidationError
from einvoice.payments import Collection, OpenItem, reconcile
from einvoice.receipt import CommercialDocument
from einvoice.vat_ledger import build_ledger, takings_days

NEW_YEAR = date(2026, 1, 1)


def test_two_thousand_instalments_due_the_same_day():
    """Erano 61 secondi con 2.000 partite e 400 incassi, e crescevano col cubo."""
    items = [OpenItem(f"{i}/2026", Decimal("100"), NEW_YEAR, NEW_YEAR) for i in range(2000)]
    items.append(OpenItem("interessi", Decimal("5"), NEW_YEAR, NEW_YEAR, interest_for="0/2026"))
    collections = [Collection(NEW_YEAR + timedelta(days=40), Decimal("150")) for _ in range(400)]
    started = time.perf_counter()
    done = reconcile(items, collections)
    assert time.perf_counter() - started < 10
    assert sum(a.amount for a in done.allocations) == Decimal("60000")
    assert sum(i.amount for i in done.remaining) == Decimal("140005")
    assert done.allocations[0].rule == "interest_first"


@pytest.mark.parametrize("typed", ["2000001", "20260001", "99999999999999999999"])
def test_a_number_out_of_scale_does_not_fill_the_memory(typed):
    """Il confronto elencava uno per uno tutti i numeri fino al più alto."""
    documents = [("1", NEW_YEAR), ("3", NEW_YEAR), (typed, NEW_YEAR)]
    tracemalloc.start()
    try:
        found = check_sequence(documents, fmt=NumberFormat("{seq}"))
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 1_000_000
    gap, = [a for a in found if a.code == "numbering_gap"]
    assert "2, 4, 5, 6, 7, 8, 9, 10, 11, 12…" in gap.message


def test_the_gaps_are_listed_one_by_one_when_they_are_few():
    documents = [(f"{n}/2026", NEW_YEAR) for n in (2, 3, 6)]
    gap, = [a for a in check_sequence(documents) if a.code == "numbering_gap"]
    assert "progressivi 1, 4, 5:" in gap.message
    assert check_sequence([(f"{n}/2026", NEW_YEAR) for n in range(1, 9)]) == []


@pytest.mark.parametrize("pattern", [
    "FT", "{seq}-{seq}", "{year}/{year}-{seq}", "{seq}/{month}", "{seq:4000}", "{seq}}", "",
])
def test_a_pattern_that_cannot_number_is_refused_when_it_is_written(pattern):
    with pytest.raises(ValidationError):
        NumberFormat(pattern)


@pytest.mark.parametrize("pattern, number", [
    ("{seq}/{year}", "7/2026"), ("{prefix}{seq:4}-{yy}", "FT0007-26"), ("{seq}", "7"),
])
def test_the_patterns_in_use_stay_good(pattern, number):
    fmt = NumberFormat(pattern, prefix="FT")
    assert fmt.format(7, 2026) == number
    assert fmt.parse(number) is not None and fmt.parse(number)[0] == 7


def test_an_impossible_date_in_a_causale_does_not_stop_the_vat_return():
    """La causale è testo libero: «del 31/02/2026» fermava la liquidazione dell'anno."""
    seller = Party(name="Trattoria", country_code="IT", vat_number="12345678903",
                   address=Address("Via Roma 1", "20100", "Milano", "MI"))
    invoice = Invoice(number="1", date=NEW_YEAR, seller=seller, buyer=seller,
                      lines=[LineItem("Pranzo", Decimal("1"), Decimal("10"), Decimal("10"))],
                      causale="Documento commerciale n. 0001-0007 del 31/02/2026")
    receipt = CommercialDocument(number="0001-0007", date=NEW_YEAR, lines=invoice.lines,
                                 payments=[])
    ledger = build_ledger(issued=[invoice], takings=takings_days([receipt]))
    assert len(ledger.sales) == 1
