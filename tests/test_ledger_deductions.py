"""Quando si detrae un acquisto, e da che numero parte un registro stampato a mesi.

La regola guarda il giorno dell'**operazione**: per una fattura differita quello
delle consegne. Il pacchetto guardava la data della fattura, e la detrazione nel
mese delle consegne era rifiutata. Fonti: art. 1 c.1 DPR 100/1998, circolare 14/E
del 17/06/2019, § 3.4.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from einvoice import (
    DocumentReference,
    DocumentType,
    FatturaPARenderer,
    Frequency,
    Purchase,
    Register,
    Sale,
    TakingsDay,
    ValidationError,
    VatPeriod,
    build_ledger,
    parse_invoice,
    settle,
)
from test_vat_ledger import SUPPLIER, bought, line, sale

D = Decimal
OCTOBER, NOVEMBER = VatPeriod.month(2026, 10), VatPeriod.month(2026, 11)


def deferred(day: date, *deliveries: date, number: str = "D/7"):
    return bought(number, day, line("1000", "22"), document_type=DocumentType.DEFERRED_INVOICE,
                  references=[DocumentReference("ddt", f"DDT-{n}", when)
                              for n, when in enumerate(deliveries, start=1)])


def _deducted(purchase: Purchase, period: VatPeriod) -> Decimal:
    return settle(build_ledger(received=[purchase]), period).vp5


def _codes(result) -> list[str]:
    return [a.code for a in result.advisories if a.code != "settlement_without_previous"]


# ── il giorno dell'operazione ──────────────────────────────────────────────


@pytest.mark.parametrize("choice", [date(2026, 10, 31), date(2026, 10, 28), None])
def test_a_deferred_invoice_is_deducted_in_the_month_of_the_deliveries(choice):
    """Merce consegnata a ottobre, fattura del 10 novembre ricevuta il 12 e
    annotata il 14: era «detrazione prima dell'operazione»."""
    invoice = deferred(date(2026, 11, 10), date(2026, 10, 5), date(2026, 10, 28))
    purchase = Purchase(invoice, received=date(2026, 11, 12), recorded=date(2026, 11, 14), deduct_on=choice)
    ledger = build_ledger(received=[purchase])
    october, november = settle(ledger, OCTOBER), settle(ledger, NOVEMBER)
    assert (october.vp3, october.vp5) == (D(1000), D(220))
    assert (november.vp3, november.vp5) == (0, 0)
    assert _codes(october) == []
    entry, = ledger.purchases
    assert (entry.issued, entry.recorded) == (date(2026, 11, 10), date(2026, 11, 14)), "il registro non cambia"


def test_it_works_on_the_file_of_the_supplier_too():
    """Le consegne si leggono dal file ricevuto (``DatiDDT``)."""
    invoice = deferred(date(2026, 11, 10), date(2026, 10, 5), date(2026, 10, 28))
    read = parse_invoice(FatturaPARenderer().render(invoice).content)
    assert _deducted(Purchase(read, received=date(2026, 11, 12)), OCTOBER) == D(220)


def test_a_deferred_invoice_received_after_the_15th_waits():
    invoice = deferred(date(2026, 11, 15), date(2026, 10, 28))
    late = Purchase(invoice, received=date(2026, 11, 16))
    assert (_deducted(late, OCTOBER), _deducted(late, NOVEMBER)) == (0, D(220))


def test_the_month_of_the_invoice_can_still_be_chosen():
    """Detrarre più tardi è un diritto (art. 19 c.1): chi vuole il calcolo di prima lo chiede."""
    invoice = deferred(date(2026, 11, 10), date(2026, 10, 28))
    chosen = Purchase(invoice, received=date(2026, 11, 12), deduct_on=invoice.date)
    assert (_deducted(chosen, OCTOBER), _deducted(chosen, NOVEMBER)) == (0, D(220))


def test_an_immediate_invoice_sent_days_later_can_say_when_the_operation_was():
    """L'esempio della circolare: operazione del 28 settembre, fattura dell'8 ottobre
    ricevuta il 10, annotata entro il 15. Si detrae a settembre."""
    invoice = bought("I/1", date(2026, 10, 8), line("1000", "22"))
    known = Purchase(invoice, received=date(2026, 10, 10), operation_date=date(2026, 9, 28))
    assert _deducted(known, VatPeriod.month(2026, 9)) == D(220)
    assert _deducted(Purchase(invoice, received=date(2026, 10, 10)), VatPeriod.month(2026, 9)) == 0


def test_the_same_rule_holds_for_the_quarter():
    """L'altro esempio: operazione del 29 giugno, fattura dell'8 luglio, ricevuta
    il 13. Secondo trimestre."""
    invoice = bought("I/2", date(2026, 7, 8), line("1000", "22"))
    known = Purchase(invoice, received=date(2026, 7, 13), operation_date=date(2026, 6, 29))
    second = settle(build_ledger(received=[known]), VatPeriod.quarter(2026, 2))
    assert second.vp5 == D(220) and _codes(second) == []


def test_a_wrong_date_written_by_the_supplier_does_not_move_the_operation_forward():
    invoice = deferred(date(2026, 11, 10), date(2026, 10, 28), date(2026, 12, 3))
    purchase = Purchase(invoice, received=date(2026, 11, 12), deduct_on=date(2026, 11, 30))
    assert _deducted(purchase, NOVEMBER) == D(220)


# ── ciò che la legge non consente ──────────────────────────────────────────


@pytest.mark.parametrize("invoice", [
    deferred(date(2027, 1, 10), date(2026, 12, 28)),
    bought("I/3", date(2026, 12, 28), line("1000", "22")),
], ids=["differita", "immediata"])
def test_a_december_operation_received_in_january_is_never_deducted_in_december(invoice):
    january = Purchase(invoice, received=date(2027, 1, 12), recorded=date(2027, 1, 14))
    assert _deducted(january, VatPeriod.month(2027, 1)) == D(220)
    with pytest.raises(ValidationError, match=r"ricevuto nel 2027.*art\. 1 c\.1 DPR 100/1998"):
        build_ledger(received=[Purchase(invoice, received=date(2027, 1, 12), recorded=date(2027, 1, 14),
                                        deduct_on=date(2026, 12, 31))])


def test_nothing_is_deducted_before_the_goods_arrive():
    invoice = deferred(date(2026, 11, 10), date(2026, 10, 5), date(2026, 10, 28))
    with pytest.raises(ValidationError, match=r"30/09/2026, prima dell'operazione \(28/10/2026\)"):
        build_ledger(received=[Purchase(invoice, received=date(2026, 11, 12), deduct_on=date(2026, 9, 30))])


def test_a_deduction_moved_back_without_the_conditions_is_reported():
    """Ricevuta il 20 novembre e detratta a ottobre: i conti tornano solo per chi
    liquida a trimestre."""
    invoice = bought("I/4", date(2026, 10, 10), line("500", "10"), line("500", "22"))
    ledger = build_ledger(received=[
        Purchase(invoice, received=date(2026, 11, 20), deduct_on=date(2026, 10, 31))])
    october = settle(ledger, OCTOBER)
    assert _codes(october) == ["settlement_early_deduction"], "un rilievo per documento, non per aliquota"
    message = next(a.message for a in october.advisories if a.code == "settlement_early_deduction")
    assert "I/4" in message and "20/11/2026" in message and "DPR 100/1998" in message
    assert _codes(settle(ledger, VatPeriod.quarter(2026, 4))) == []


def test_an_invoice_received_in_december_and_recorded_in_january_is_reported():
    """Si detrae nella dichiarazione annuale, non nella liquidazione di dicembre."""
    invoice = bought("I/5", date(2026, 12, 10), line("1000", "22"))
    ledger = build_ledger(received=[Purchase(invoice, received=date(2026, 12, 29), recorded=date(2027, 1, 5),
                                             deduct_on=date(2026, 12, 31))])
    assert _codes(settle(ledger, VatPeriod.month(2026, 12))) == ["settlement_early_deduction"]


def test_an_integration_recorded_later_is_not_a_deduction_moved_back():
    """TD17: debito e credito stanno nello stesso mese per costruzione."""
    foreign = bought("TD17/1", date(2026, 10, 20), line("1000", "22"),
                     document_type=DocumentType.SELF_INVOICE_FOREIGN_SERVICES)
    ledger = build_ledger(received=[Purchase(foreign, received=date(2026, 11, 20))])
    october = settle(ledger, OCTOBER)
    assert (october.vp4, october.vp5) == (D(220), D(220)) and _codes(october) == []


# ── il protocollo ──────────────────────────────────────────────────────────


def _november() -> dict:
    return {"issued": [sale("41", date(2026, 11, 3), line("10", "22")), sale("42", date(2026, 11, 9), line("10", "22"))],
            "received": [bought("A", date(2026, 11, 4), line("10", "22"))],
            "takings": [TakingsDay(date(2026, 11, d), {(D(22), None): D(122)}) for d in (2, 3)]}


def _protocols(ledger) -> dict[str, list[int]]:
    return {r.value: [e.protocol for e in ledger.entries(r)] for r in Register}


def test_a_month_on_its_own_goes_on_from_the_last_number():
    first = {Register.SALES: 213, "purchases": 98, "takings": 305}
    assert _protocols(build_ledger(**_november(), first_protocol=first)) == {
        "sales": [213, 214], "takings": [305, 306], "purchases": [98]}
    assert _protocols(build_ledger(**_november())) == {"sales": [1, 2], "takings": [1, 2], "purchases": [1]}


def test_twelve_months_printed_one_by_one_are_the_register_of_the_year():
    documents = [sale(str(n), date(2026, 1 + n % 12, 1 + n % 28), line("10", "22")) for n in range(60)]
    whole = build_ledger(issued=documents)
    pages, following = [], 1
    for month in range(1, 13):
        page = build_ledger(issued=[d for d in documents if d.date.month == month],
                            first_protocol={Register.SALES: following}).sales
        pages.extend((e.protocol, e.number) for e in page)
        following = page[-1].protocol + 1
    assert pages == [(e.protocol, e.number) for e in whole.sales]


def test_the_new_year_starts_from_one_whatever_the_first_number_was():
    documents = [sale("98", date(2026, 12, 30), line("10", "22")), sale("1", date(2027, 1, 2), line("10", "22"))]
    ledger = build_ledger(issued=documents, first_protocol={"sales": 98})
    assert [e.protocol for e in ledger.sales] == [98, 1]


def test_the_takings_of_two_years_passed_together_go_on_counting():
    """Come dalla 0.12, e come dice LEDGER.md: si passa un anno per volta."""
    days = [TakingsDay(day, {(D(22), None): D(122)}) for day in (date(2026, 12, 31), date(2027, 1, 2))]
    assert [e.protocol for e in build_ledger(takings=days).takings] == [1, 2]


def test_a_sale_keeps_the_protocol_it_already_has():
    """Come un acquisto: chi l'ha già stampato non lo rinumera."""
    documents = [Sale(sale("41", date(2026, 11, 3), line("10", "22")), protocol=77),
                 sale("42", date(2026, 11, 9), line("10", "22"))]
    assert [e.protocol for e in build_ledger(issued=documents).sales] == [77, 2]
    foreign = bought("TD17/1", date(2026, 10, 20), line("1000", "22"), seller=SUPPLIER,
                     document_type=DocumentType.SELF_INVOICE_FOREIGN_SERVICES)
    ledger = build_ledger(issued=[Sale(foreign, protocol=12)])
    assert ledger.sales[0].protocol == 12 and ledger.purchases[0].protocol == 1


@pytest.mark.parametrize("first", [{"sales": 0}, {"sales": True}, {"sales": "213"}, {"sales": 1.5},
                                   {"sales": -3}, {"vendite": 5}, {"sales": None}])
def test_a_first_number_that_is_not_one_is_refused(first):
    with pytest.raises(ValidationError, match=r"primo protocollo|Registro IVA"):
        build_ledger(**_november(), first_protocol=first)


def test_quarterly_and_monthly_agree_on_what_is_in_time():
    invoice = deferred(date(2026, 10, 12), date(2026, 9, 30))
    ledger = build_ledger(received=[Purchase(invoice, received=date(2026, 10, 14))])
    third = settle(ledger, VatPeriod.containing(date(2026, 9, 30), Frequency.QUARTERLY))
    assert third.vp5 == settle(ledger, VatPeriod.month(2026, 9)).vp5 == D(220)
