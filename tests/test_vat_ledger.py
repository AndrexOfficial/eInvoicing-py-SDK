"""Registri IVA e liquidazione periodica: i conti fatti coi documenti.

Ogni prova costruisce documenti veri del pacchetto e confronta i righi della
comunicazione LIPE con numeri fatti a mano, scritti nel commento accanto. Le
regole e le loro fonti stanno in ``docs/LEDGER.md``.
"""
from __future__ import annotations

import json
from datetime import date
from decimal import Decimal

import pytest

import einvoice
from einvoice import (
    Address,
    DocumentReference,
    DocumentType,
    Invoice,
    LineItem,
    Party,
    ReceiptKind,
    ValidationError,
    VatExigibility,
    VatNature,
    daily_takings,
)
from einvoice.payments import Collection
from einvoice.receipt import CommercialDocument
from einvoice.vat_ledger import (
    ADVANCE_MINIMUM,
    LEDGER_VERIFIED_AS_OF,
    LIPE_ROWS,
    MINIMUM_PAYMENT,
    AdvanceMethod,
    Chargeability,
    Frequency,
    Purchase,
    Register,
    Sale,
    TakingsDay,
    VatPeriod,
    analytical_advance,
    build_ledger,
    december_advance,
    historical_advance_base,
    lipe_label,
    scorporo,
    settle,
    settle_year,
    takings_days,
)

D = Decimal
US = Party(name="Trattoria da Mario S.r.l.", vat_number="07643520567",
           address=Address("Via Roma 1", "20100", "Milano", "MI"))
CLIENT = Party(name="ACME Eventi S.p.A.", vat_number="09876543217", sdi_code="ABCDEFG",
               address=Address("Via Verdi 9", "00100", "Roma", "RM"))
COMUNE = Party(name="Comune di Roma", tax_code="02438750586",
               address=Address("Piazza del Campidoglio 1", "00186", "Roma", "RM"))
SUPPLIER = Party(name="Noleggi Rossi S.r.l.", vat_number="01234567897",
                 address=Address("Via Po 3", "10100", "Torino", "TO"))
FOREIGN = Party(name="Cloud GmbH", vat_number="DE123456789", country_code="DE",
                address=Address("Hauptstr. 1", "10115", "Berlin", country="DE"))


def sale(number: str, day: date, *lines: LineItem, buyer: Party = CLIENT, **kw: object) -> Invoice:
    return Invoice(number=number, date=day, seller=US, buyer=buyer, lines=list(lines), **kw)


def bought(number: str, day: date, *lines: LineItem, seller: Party = SUPPLIER,
           **kw: object) -> Invoice:
    return Invoice(number=number, date=day, seller=seller, buyer=US, lines=list(lines), **kw)


def line(net: str, rate: str, nature: VatNature | None = None) -> LineItem:
    return LineItem("Voce", D("1"), D(net), D(rate), nature=nature)


# ── periodi ────────────────────────────────────────────────────────────────


def test_a_period_knows_its_bounds_neighbours_and_deadline():
    march = VatPeriod.month(2026, 3)
    assert (march.start, march.end) == (date(2026, 3, 1), date(2026, 3, 31))
    assert march.payment_due() == date(2026, 4, 16)
    assert VatPeriod.month(2026, 12).payment_due() == date(2027, 1, 16)
    assert VatPeriod.month(2026, 1).previous() == VatPeriod.month(2025, 12)

    q1 = VatPeriod.containing(date(2026, 2, 28), Frequency.QUARTERLY)
    assert q1 == VatPeriod.quarter(2026, 1)
    assert (q1.start, q1.end) == (date(2026, 1, 1), date(2026, 3, 31))
    # Il 16 del secondo mese dopo il trimestre; il quarto col saldo annuale.
    assert q1.payment_due() == date(2026, 5, 16)
    assert VatPeriod.quarter(2026, 4).payment_due() == date(2027, 3, 16)
    assert VatPeriod.quarter(2026, 4).payment_due(q4_with_annual_return=False) == date(2027, 2, 16)
    with pytest.raises(ValidationError):
        VatPeriod.quarter(2026, 5)


# ── scorporo e corrispettivi ───────────────────────────────────────────────


def test_scorporo_computes_the_tax_on_the_taxable_share_as_article_27_says():
    """«Imposta ... calcolata su una quota imponibile»: 100,01 al 22% fa 81,98 di
    imponibile e 18,04 di imposta (81,98 × 22%), non 18,03 (lordo meno imponibile)."""
    assert scorporo(D("122.00"), D("22")) == (D("100.00"), D("22.00"))
    assert scorporo(D("100.01"), D("22")) == (D("81.98"), D("18.04"))
    assert scorporo(D("165.00"), D("10")) == (D("150.00"), D("15.00"))


def _receipt(number: str, day: date, gross: str, rate: str,
             kind: ReceiptKind = ReceiptKind.SALE) -> CommercialDocument:
    item = LineItem.from_gross("Coperto", D("1"), D(gross), D(rate))
    return CommercialDocument(number=number, date=day, lines=[item], kind=kind)


def test_takings_net_returns_and_take_out_what_was_invoiced_afterwards():
    day = date(2026, 1, 15)
    sold = _receipt("0001-0001", day, "110.00", "10")
    wine = _receipt("0001-0002", day, "122.00", "22")
    back = _receipt("0001-0003", day, "22.00", "10", kind=ReceiptKind.RETURN)
    invoiced = _receipt("0001-0004", day, "55.00", "10")

    days = takings_days([sold, wine, back, invoiced], invoiced=[invoiced])

    assert len(days) == 1
    assert days[0].gross == {(D("10"), None): D("88.00"), (D("22"), None): D("122.00")}
    assert days[0].invoiced == ("0001-0004",)


def test_a_day_can_come_from_the_takings_of_daily_takings():
    """Stesso giorno, stesse vendite: da ``daily_takings`` o dagli scontrini il
    corrispettivo lordo per aliquota è lo stesso, e lo scontrino fatturato si toglie."""
    day = date(2026, 1, 15)
    docs = [_receipt("0001-0001", day, "110.00", "10"), _receipt("0001-0002", day, "122.00", "22"),
            _receipt("0001-0003", day, "22.00", "10", kind=ReceiptKind.RETURN)]
    invoiced = docs[1]
    from_takings = TakingsDay.from_takings(day, daily_takings(docs), invoiced=[invoiced])
    assert from_takings.gross == takings_days(docs, invoiced=[invoiced])[0].gross
    assert from_takings.gross == {(D("10"), None): D("88.00"), (D("22"), None): D("0.00")}
    with pytest.raises(ValidationError):
        TakingsDay.from_takings(date(2026, 1, 16), daily_takings(docs), invoiced=[invoiced])


def test_the_ledger_rules_are_dated_and_fresh():
    assert (date.today() - LEDGER_VERIFIED_AS_OF).days <= 365


def test_an_invoiced_receipt_must_be_among_the_takings():
    stray = _receipt("0009-0001", date(2026, 1, 15), "10.00", "10")
    with pytest.raises(ValidationError, match="non è fra i corrispettivi"):
        takings_days([], invoiced=[stray])


def test_the_settlement_scorporates_the_period_total_not_each_day():
    """Tre giorni da 100,01 al 22%: scorporati uno per uno darebbero 3 × 18,04 =
    54,12; sul totale del mese (300,03 → 245,93) l'imposta è 54,10."""
    days = [TakingsDay(date(2026, 1, d), {(D("22"), None): D("100.01")}) for d in (5, 6, 7)]
    result = settle(build_ledger(takings=days), VatPeriod.month(2026, 1))
    assert result.vp2 == D("245.93")
    assert result.vp4 == D("54.10")
    assert sum(e.tax for e in build_ledger(takings=days).takings) == D("54.12")


def test_a_receipt_invoiced_but_still_in_the_takings_is_flagged_twice_counted():
    day = date(2026, 1, 15)
    receipt = _receipt("0001-0007", day, "55.00", "10")
    invoice = sale("9/2026", day, line("50", "10"),
                   causale="Documento commerciale n. 0001-0007 del 15/01/2026")

    twice = build_ledger(issued=[invoice], takings=takings_days([receipt]))
    once = build_ledger(issued=[invoice], takings=takings_days([receipt], invoiced=[receipt]))

    assert "ledger_receipt_counted_twice" in {a.code for a in twice.advisories}
    assert "ledger_receipt_counted_twice" not in {a.code for a in once.advisories}
    # Scorporato dai corrispettivi, l'incasso conta una volta: con la fattura.
    assert settle(once, VatPeriod.month(2026, 1)).vp4 == D("5.00")


def test_the_receipt_cited_in_management_data_is_recognised_too():
    """La FAQ n. 45 vuole lo scontrino in ``AltriDatiGestionali`` (TipoDato
    «N.DOC.COMM», identificativo, progressivo e data): è riconosciuto come quello
    nella causale."""
    from einvoice import ManagementData

    day = date(2026, 1, 15)
    receipt = _receipt("0001-0007", day, "55.00", "10")
    item = LineItem("Pranzo", D("1"), D("50"), D("10"),
                    management_data=[ManagementData("N.DOC.COMM", text="RT 99MEX012345",
                                                    number=D("7"), date=day)])
    invoice = sale("9/2026", day, item)

    twice = build_ledger(issued=[invoice], takings=takings_days([receipt]))
    once = build_ledger(issued=[invoice], takings=takings_days([receipt], invoiced=[receipt]))

    assert "ledger_receipt_counted_twice" in {a.code for a in twice.advisories}
    assert "ledger_receipt_counted_twice" not in {a.code for a in once.advisories}


# ── il trimestre del brief ─────────────────────────────────────────────────


def _quarter_ledger():
    f1 = sale("1/2026", date(2026, 1, 10), line("1000", "10"), line("500", "22"))
    nc = sale("NC1/2026", date(2026, 2, 5), line("100", "22"),
              document_type=DocumentType.CREDIT_NOTE,
              references=[DocumentReference("invoice", "1/2026", date(2026, 1, 10))])
    split = sale("2/2026", date(2026, 2, 10), line("2000", "10"), buyer=COMUNE, split_payment=True)
    cash = sale("3/2026", date(2026, 3, 1), line("1000", "22"),
                exigibility=VatExigibility.DEFERRED)
    car = bought("F88", date(2026, 3, 3), line("500", "22"))
    takings = [TakingsDay(date(2026, 1, 15), {(D("10"), None): D("110.00"),
                                             (D("22"), None): D("122.00")}),
               TakingsDay(date(2026, 2, 20), {(D("10"), None): D("55.00")})]
    return build_ledger(
        issued=[f1, nc, split, Sale(cash, collections=[Collection(date(2026, 3, 20), D("610.00"))])],
        received=[Purchase(car, received=date(2026, 3, 5), deductible_percent=40,
                           payments=[Collection(date(2026, 3, 10), D("610.00"))])],
        takings=takings, cash_accounting=True)


def test_a_quarter_with_two_rates_a_credit_note_split_payment_cash_vat_and_a_car():
    """Primo trimestre, liquidazione trimestrale per opzione, IVA per cassa.

    VP2 = 1500 − 100 (nota) + 2000 (scissione: imponibile sì) + 1000 (cassa:
          operazione effettuata) + 150 + 100 (corrispettivi scorporati) = 4650
    VP3 = 500 (noleggio auto)
    VP4 = 210 − 22 + 110 (metà della fattura per cassa, incassata a metà)
          + 15 + 22 (corrispettivi) = 335; i 200 della scissione no
    VP5 = 110 × 40% = 44, perché la fattura è stata pagata a marzo
    VP9 = 50 di credito dell'anno prima; VP12 = 1% × (291 − 50) = 2,41
    VP14 = 291 + 2,41 − 50 = 243,41
    """
    ledger = _quarter_ledger()
    q1 = settle(ledger, VatPeriod.quarter(2026, 1), prior_year_credit=D("50"))

    assert (q1.vp2, q1.vp3, q1.vp4, q1.vp5) == (D("4650.00"), D("500.00"), D("335.00"),
                                                D("44.00"))
    assert (q1.vp6_debit, q1.vp9, q1.vp12) == (D("291.00"), D("50.00"), D("2.41"))
    assert q1.vp14_debit == D("243.41") and q1.payable == D("243.41")
    assert q1.payment_due == date(2026, 5, 16)
    assert q1.lipe()["VP14"] == {"debit": "243.41", "credit": "0.00"}
    json.dumps(q1.to_dict())                      # niente float, niente date nude


def test_the_split_payment_invoice_is_in_the_register_but_never_in_the_settlement():
    ledger = _quarter_ledger()
    entry = next(e for e in ledger.sales if e.number == "2/2026")
    assert entry.chargeability is Chargeability.SPLIT_PAYMENT
    assert entry.tax == D("200.00") and not entry.in_settlement
    assert not [m for m in ledger.movements if m.document == "2/2026" and m.row.value == "VP4"]


def test_cash_vat_collected_by_half_owes_the_other_half_after_one_year():
    ledger = _quarter_ledger()
    tax = [(m.on, m.amount, m.reason) for m in ledger.movements
           if m.document == "3/2026" and m.row.value == "VP4"]
    assert tax == [(date(2026, 3, 20), D("110.00"), "incasso"),
                   (date(2027, 3, 1), D("110.00"), "decorso un anno")]


def test_without_cash_accounting_a_deferred_invoice_waits_for_payment_with_no_time_limit():
    invoice = sale("4/2026", date(2026, 3, 1), line("1000", "22"),
                   exigibility=VatExigibility.DEFERRED)
    ledger = build_ledger(issued=[invoice])
    assert ledger.sales[0].chargeability is Chargeability.DEFERRED
    assert not [m for m in ledger.movements if m.row.value == "VP4"]


def test_the_year_limit_does_not_apply_to_a_customer_in_insolvency_proceedings():
    invoice = sale("5/2026", date(2026, 3, 1), line("1000", "22"),
                   exigibility=VatExigibility.DEFERRED)
    ledger = build_ledger(issued=[Sale(invoice, no_time_limit=True)], cash_accounting=True)
    assert not [m for m in ledger.movements if m.row.value == "VP4"]


def test_a_credit_note_on_a_cash_invoice_lowers_what_becomes_due_from_then_on():
    """Fattura 1000 + 220 per cassa; incassati 610 (metà) → 110 esigibili. Poi una
    nota da 500 + 110: la posizione vale 500 + 110 e ne è incassato tutto (610),
    quindi l'imposta esigibile in tutto è 110 e non cambia; l'anno dopo non resta
    niente da rendere esigibile."""
    invoice = sale("6/2026", date(2026, 3, 1), line("1000", "22"),
                   exigibility=VatExigibility.DEFERRED)
    note = sale("NC6/2026", date(2026, 4, 2), line("500", "22"),
                document_type=DocumentType.CREDIT_NOTE, exigibility=VatExigibility.DEFERRED,
                references=[DocumentReference("invoice", "6/2026", date(2026, 3, 1))])
    ledger = build_ledger(issued=[Sale(invoice, collections=[Collection(date(2026, 3, 20),
                                                                        D("610"))]), note],
                          cash_accounting=True)
    tax = [(m.on, m.amount) for m in ledger.movements if m.row.value == "VP4"]
    assert tax == [(date(2026, 3, 20), D("110.00"))]
    assert "ledger_deferred_notes_netted" in {a.code for a in ledger.advisories}


def test_cash_accounting_does_not_apply_to_consumers_and_says_so():
    invoice = sale("7/2026", date(2026, 3, 1), line("100", "22"),
                   buyer=Party(first_name="Anna", last_name="Neri", tax_code="NRENNA80A41H501X",
                               address=Address("Via Po 1", "00100", "Roma", "RM")),
                   exigibility=VatExigibility.DEFERRED)
    codes = {a.code for a in build_ledger(issued=[invoice], cash_accounting=True).advisories}
    assert "ledger_cash_accounting_consumer" in codes


# ── acquisti: quando si detrae e quanto ────────────────────────────────────


@pytest.mark.parametrize("received, month", [
    (date(2026, 4, 10), 3),     # entro il 15 del mese dopo: nel mese dell'operazione
    (date(2026, 4, 15), 3),
    (date(2026, 4, 16), 4),     # dopo: nel mese in cui arriva
])
def test_a_purchase_received_by_the_15th_is_deducted_in_the_month_of_the_operation(received, month):
    invoice = bought("A1", date(2026, 3, 20), line("100", "22"))
    ledger = build_ledger(received=[Purchase(invoice, received=received)])
    for m in (3, 4):
        result = settle(ledger, VatPeriod.month(2026, m))
        assert result.vp5 == (D("22.00") if m == month else D("0.00"))
        assert result.vp3 == (D("100.00") if m == month else D("0.00"))


def test_under_cash_accounting_a_purchase_counts_when_recorded_and_is_deducted_when_paid():
    """In IVA per cassa l'imponibile va nel periodo di registrazione e l'imposta nel
    periodo del pagamento (istruzioni LIPE, rigo VP5): nessun ritorno a marzo."""
    invoice = bought("A7", date(2026, 3, 20), line("100", "22"))
    ledger = build_ledger(received=[Purchase(invoice, received=date(2026, 4, 10),
                                             payments=[Collection(date(2026, 5, 4), D("122"))])],
                          cash_accounting=True)
    march, april, may = (settle(ledger, VatPeriod.month(2026, m)) for m in (3, 4, 5))
    assert (march.vp3, april.vp3, may.vp3) == (D("0.00"), D("100.00"), D("0.00"))
    assert (march.vp5, april.vp5, may.vp5) == (D("0.00"), D("0.00"), D("22.00"))


def test_a_purchase_of_last_year_is_never_deducted_in_last_years_december():
    invoice = bought("A2", date(2026, 12, 20), line("100", "22"))
    ledger = build_ledger(received=[Purchase(invoice, received=date(2027, 1, 10))])
    assert settle(ledger, VatPeriod.month(2026, 12)).vp5 == D("0.00")
    assert settle(ledger, VatPeriod.month(2027, 1)).vp5 == D("22.00")


def test_deductibility_per_line_splits_the_rate_by_line_totals():
    """Due righe al 22%: 300 detraibili al 100%, 200 al 40%. Imposta 110 divisa
    66 + 44; detraibile 66 + 17,60 = 83,60."""
    invoice = bought("A3", date(2026, 3, 2), line("300", "22"), line("200", "22"))
    ledger = build_ledger(received=[Purchase(invoice, received=date(2026, 3, 2),
                                             line_deductible={1: 40})])
    entry = ledger.purchases[0]
    assert [(ln.deductible_percent, ln.taxable, ln.tax, ln.deductible) for ln in entry.lines] == [
        (D("100"), D("300.00"), D("66.00"), D("66.00")),
        (D("40"), D("200.00"), D("44.00"), D("17.60"))]
    assert settle(ledger, VatPeriod.month(2026, 3)).vp5 == D("83.60")


def test_a_received_credit_note_reduces_purchases_and_deductions():
    invoice = bought("A4", date(2026, 3, 2), line("100", "22"))
    note = bought("NC-A4", date(2026, 3, 25), line("50", "22"),
                  document_type=DocumentType.CREDIT_NOTE,
                  references=[DocumentReference("invoice", "A4", date(2026, 3, 2))])
    ledger = build_ledger(received=[Purchase(invoice, received=date(2026, 3, 2)),
                                    Purchase(note, received=date(2026, 3, 26))])
    result = settle(ledger, VatPeriod.month(2026, 3))
    assert (result.vp3, result.vp5) == (D("50.00"), D("11.00"))


def test_a_purchase_cannot_be_recorded_before_it_arrives():
    invoice = bought("A5", date(2026, 3, 2), line("100", "22"))
    with pytest.raises(ValidationError, match="prima di riceverlo"):
        build_ledger(received=[Purchase(invoice, received=date(2026, 3, 5),
                                        recorded=date(2026, 3, 4))])


def test_a_split_payment_purchase_is_recorded_but_not_deducted():
    invoice = bought("A6", date(2026, 3, 2), line("100", "22"), split_payment=True)
    ledger = build_ledger(received=[invoice])
    assert settle(ledger, VatPeriod.month(2026, 3)).vp5 == D("0.00")
    assert "ledger_split_payment_purchase" in {a.code for a in ledger.advisories}


# ── integrazioni e inversione contabile ────────────────────────────────────


def _integration():
    return Invoice(number="INT-1", date=date(2026, 3, 8), seller=FOREIGN, buyer=US,
                   lines=[line("1000", "22")],
                   document_type=DocumentType.SELF_INVOICE_FOREIGN_SERVICES,
                   references=[DocumentReference("invoice", "DE-77", date(2026, 3, 1))])


def test_an_integration_goes_into_both_registers_and_weighs_on_both_sides():
    ledger = build_ledger(received=[Purchase(_integration(), received=date(2026, 3, 8),
                                             deductible_percent=40)])
    assert [e.register for e in ledger.sales] == [Register.SALES]
    assert [e.register for e in ledger.purchases] == [Register.PURCHASES]
    assert ledger.sales[0].counterparty == "Cloud GmbH"    # nelle vendite: il fornitore
    result = settle(ledger, VatPeriod.month(2026, 3))
    # Un acquisto: in VP3 e non in VP2. Imposta a debito piena, detratta al 40%.
    assert (result.vp2, result.vp3, result.vp4, result.vp5) == (
        D("0.00"), D("1000.00"), D("220.00"), D("88.00"))


def test_an_integration_passed_as_issued_and_as_received_counts_once():
    doc = _integration()
    ledger = build_ledger(issued=[doc], received=[Purchase(doc, received=date(2026, 3, 8))])
    assert len(ledger.sales) == len(ledger.purchases) == 1
    assert settle(ledger, VatPeriod.month(2026, 3)).vp6_debit == D("0.00")


def test_a_reverse_charge_invoice_without_its_integration_is_flagged():
    cleaning = bought("RC-9", date(2026, 3, 4), line("800", "0", VatNature.REVERSE_CHARGE_CONSTRUCTION))
    codes = {a.code for a in build_ledger(received=[cleaning]).advisories}
    assert "ledger_reverse_charge_not_integrated" in codes


def test_an_integrated_supplier_invoice_is_not_counted_twice_in_purchases():
    supplier = bought("RC-10", date(2026, 3, 4), line("800", "0", VatNature.REVERSE_CHARGE_CONSTRUCTION))
    integration = Invoice(number="TD16-1", date=date(2026, 3, 6), seller=SUPPLIER, buyer=US,
                          lines=[line("800", "22")],
                          document_type=DocumentType.REVERSE_CHARGE_INTERNAL,
                          references=[DocumentReference("invoice", "RC-10", date(2026, 3, 4))])
    ledger = build_ledger(received=[Purchase(supplier, received=date(2026, 3, 5)),
                                    Purchase(integration, received=date(2026, 3, 6))])
    result = settle(ledger, VatPeriod.month(2026, 3))
    assert (result.vp3, result.vp4, result.vp5) == (D("800.00"), D("176.00"), D("176.00"))
    assert not ledger.advisories


# ── soglia dei 100 euro, crediti, interessi ────────────────────────────────


def test_up_to_100_euro_the_debt_moves_to_the_next_month():
    """Gennaio 55: non si versa. Febbraio 44 + 55 = 99: ancora no. Marzo 2,20 + 99
    = 101,20: si versa tutto."""
    ledger = build_ledger(issued=[sale("1", date(2026, 1, 9), line("250", "22")),
                                  sale("2", date(2026, 2, 9), line("200", "22")),
                                  sale("3", date(2026, 3, 9), line("10", "22"))])
    jan, feb, mar, *_ = settle_year(ledger, 2026)
    assert (jan.payable, jan.carried_debit) == (D("0.00"), D("55.00"))
    assert (feb.vp7, feb.payable, feb.carried_debit) == (D("55.00"), D("0.00"), D("99.00"))
    assert (mar.vp7, mar.payable, mar.carried_debit) == (D("99.00"), D("101.20"), D("0.00"))
    assert D("100.00") == MINIMUM_PAYMENT


@pytest.mark.parametrize("month", [11, 12])
def test_november_and_december_are_paid_whatever_the_amount(month):
    """Entro il 16 dicembre comunque (art. 1 c.4 DPR 100/1998), e dicembre il 16 gennaio."""
    ledger = build_ledger(issued=[sale("1", date(2026, month, 9), line("100", "22"))])
    result = settle(ledger, VatPeriod.month(2026, month))
    assert (result.payable, result.carried_debit) == (D("22.00"), D("0.00"))


def test_a_quarterly_filer_carries_small_debts_with_their_interest_until_the_third_quarter():
    """T1: 95 + 0,95 di interessi = 95,95, non si versa. T2: 10 + 0,10 + 95,95 = 106,05,
    si versa (gli interessi del T1 non si ripagano). T3: 10,10, si versa comunque."""
    ledger = build_ledger(issued=[sale("1", date(2026, 2, 9), line("950", "10")),
                                  sale("2", date(2026, 5, 9), line("100", "10")),
                                  sale("3", date(2026, 8, 9), line("100", "10"))])
    q1, q2, q3, _ = settle_year(ledger, 2026, Frequency.QUARTERLY)
    assert (q1.vp12, q1.payable, q1.carried_debit) == (D("0.95"), D("0.00"), D("95.95"))
    assert (q2.vp7, q2.vp12, q2.payable) == (D("95.95"), D("0.10"), D("106.05"))
    assert (q3.vp12, q3.payable) == (D("0.10"), D("10.10"))


def test_the_fourth_quarter_goes_to_the_annual_return_and_the_lipe_leaves_its_rows_out():
    ledger = build_ledger(issued=[sale("1", date(2026, 11, 9), line("1000", "22"))])
    q4 = settle(ledger, VatPeriod.quarter(2026, 4))
    rows = q4.lipe()
    assert rows["VP1"] == {"month": None, "quarter": 5}
    assert not {"VP11", "VP12", "VP14"} & set(rows)
    assert q4.payable == D("222.20")              # 220 + 1%, col saldo annuale
    assert q4.payment_due == date(2027, 3, 16)


def test_quarterly_filers_by_law_pay_no_interest():
    ledger = build_ledger(issued=[sale("1", date(2026, 2, 9), line("1000", "22"))])
    q1 = settle(ledger, VatPeriod.quarter(2026, 1), quarterly_interest=0)
    assert (q1.vp12, q1.payable) == (D("0.00"), D("220.00"))


def test_a_credit_carries_within_the_year_and_goes_to_the_annual_return_in_december():
    ledger = build_ledger(received=[bought("A1", date(2026, 1, 9), line("200", "22")),
                                    bought("A2", date(2026, 12, 9), line("100", "22"))])
    year = settle_year(ledger, 2026)
    assert (year[0].carried_credit, year[1].vp8) == (D("44.00"), D("44.00"))
    december = year[11]
    assert (december.vp8, december.vp14_credit) == (D("44.00"), D("66.00"))
    assert (december.carried_credit, december.annual_credit) == (D("0.00"), D("66.00"))
    # Il credito di dicembre non diventa il VP8 di gennaio: è il VP9, se si usa.
    january = settle(ledger, VatPeriod.month(2027, 1), previous=december)
    assert january.vp8 == D("0.00")


def test_the_previous_settlement_must_be_the_previous_period():
    ledger = build_ledger()
    january = settle(ledger, VatPeriod.month(2026, 1))
    with pytest.raises(ValidationError, match="precedente"):
        settle(ledger, VatPeriod.month(2026, 3), previous=january)


def test_a_settlement_without_its_previous_says_it_assumed_zero():
    codes = {a.code for a in settle(build_ledger(), VatPeriod.month(2026, 5)).advisories}
    assert "settlement_without_previous" in codes


# ── acconto di dicembre ────────────────────────────────────────────────────


def test_the_december_advance_is_deducted_in_december_and_december_is_paid_anyway():
    """Dicembre: 440 a debito, 100 detraibili → 340. Acconto storico 88% di 300 =
    264. VP14 = 76: sotto i 100 euro, ma dicembre si versa sempre."""
    ledger = build_ledger(issued=[sale("1", date(2026, 12, 3), line("2000", "22"))],
                          received=[bought("A1", date(2026, 12, 4), line("454.55", "22"))])
    advance = december_advance(2026, AdvanceMethod.HISTORICAL, D("300"))
    assert (advance.amount, advance.due_date) == (D("264.00"), date(2026, 12, 27))
    december = settle(ledger, VatPeriod.month(2026, 12), advance=advance)
    assert (december.vp5, december.vp13, december.vp14_debit) == (D("100.00"), D("264.00"),
                                                                 D("76.00"))
    assert december.payable == D("76.00")
    assert december.lipe()["VP13"] == {"method": "1", "amount": "264.00"}
    # La base storica dell'anno dopo è il versamento prima dell'acconto: 340.
    assert historical_advance_base(december) == D("340.00")


def test_an_advance_under_103_29_is_not_due():
    assert december_advance(2026, AdvanceMethod.HISTORICAL, D("117.37")).amount == D("103.29")
    assert december_advance(2026, AdvanceMethod.HISTORICAL, D("117.36")).amount == D("0.00")
    assert D("103.29") == ADVANCE_MINIMUM


def test_the_advance_belongs_to_the_last_period_only():
    with pytest.raises(ValidationError, match="dicembre"):
        settle(build_ledger(), VatPeriod.month(2026, 11),
               advance=december_advance(2026, AdvanceMethod.FORECAST, D("1000")))


def test_the_analytical_advance_counts_operations_from_the_1st_to_the_20th_of_december():
    """Vendita del 5 dicembre (220 di IVA) sì, del 22 no; acquisto annotato il 10
    (44 detraibili) sì, quello annotato il 21 no: 220 − 44 = 176, al 100%."""
    ledger = build_ledger(
        issued=[sale("1", date(2026, 12, 5), line("1000", "22")),
                sale("2", date(2026, 12, 22), line("500", "22"))],
        received=[Purchase(bought("A1", date(2026, 12, 10), line("200", "22")),
                           received=date(2026, 12, 10)),
                  Purchase(bought("A2", date(2026, 12, 21), line("300", "22")),
                           received=date(2026, 12, 21))])
    advance = analytical_advance(ledger, 2026)
    assert (advance.method, advance.base, advance.amount) == (
        AdvanceMethod.ANALYTICAL, D("176.00"), D("176.00"))


# ── tipi particolari ───────────────────────────────────────────────────────


def test_a_deferred_invoice_is_recorded_in_the_month_of_its_deliveries():
    invoice = sale("D1", date(2026, 4, 15), line("100", "22"),
                   document_type=DocumentType.DEFERRED_INVOICE,
                   references=[DocumentReference("ddt", "DDT-3", date(2026, 3, 28))])
    ledger = build_ledger(issued=[invoice])
    assert ledger.sales[0].recorded == date(2026, 3, 28)
    assert settle(ledger, VatPeriod.month(2026, 3)).vp4 == D("22.00")


def test_documents_the_package_cannot_place_are_left_out_with_a_finding():
    report = Invoice(number="TD29-1", date=date(2026, 3, 1), seller=SUPPLIER, buyer=US,
                     lines=[line("100", "22")], document_type=DocumentType.OMITTED_INVOICE_REPORT)
    ledger = build_ledger(received=[report])
    assert not ledger.purchases and not ledger.movements
    assert "ledger_type_not_modelled" in {a.code for a in ledger.advisories}


def test_excluded_amounts_stay_out_of_the_volume_of_operations():
    interest = sale("ND1", date(2026, 3, 1), line("12.50", "0", VatNature.EXCLUDED),
                    document_type=DocumentType.DEBIT_NOTE,
                    references=[DocumentReference("invoice", "1/2026", date(2026, 1, 10))])
    export = sale("X1", date(2026, 3, 1), line("300", "0", VatNature.NOT_TAXABLE_EXPORT))
    result = settle(build_ledger(issued=[interest, export]), VatPeriod.month(2026, 3))
    assert result.vp2 == D("300.00")


# ── registri, etichette, superficie pubblica ───────────────────────────────


def test_registers_are_numbered_by_year_and_summarised_by_rate():
    ledger = build_ledger(issued=[sale("2", date(2026, 12, 30), line("100", "10")),
                                  sale("1", date(2026, 12, 2), line("100", "22")),
                                  sale("1/27", date(2027, 1, 3), line("100", "22"))])
    assert [(e.number, e.protocol) for e in ledger.sales] == [("1", 1), ("2", 2), ("1/27", 1)]
    summary = ledger.summary(Register.SALES, VatPeriod.month(2026, 12))
    assert [(s.vat_rate, s.taxable, s.tax) for s in summary] == [
        (D("10"), D("100.00"), D("10.00")), (D("22"), D("100.00"), D("22.00"))]
    json.dumps(ledger.to_dict())


def test_every_lipe_row_and_register_has_a_label():
    assert lipe_label("VP4") == "IVA esigibile"
    assert lipe_label("VP14", "en") == "VAT to pay or credit"
    assert len(LIPE_ROWS) == 13
    assert Register.PURCHASES.label("it") == "Registro degli acquisti"
    with pytest.raises(ValidationError):
        lipe_label("VP99")


def test_every_public_name_of_the_ledger_and_payments_is_exported():
    """Nei due versi: un nome in ``__all__`` del modulo che il pacchetto non esporta
    è codice che nessuno trova, e uno esportato che non esiste è un import rotto."""
    import importlib

    for name in ("vat_ledger", "payments"):
        module = importlib.import_module(f"einvoice.{name}")
        assert module.__all__, name
        assert [n for n in module.__all__ if n not in einvoice.__all__] == [], name
        assert [n for n in module.__all__ if not hasattr(einvoice, n)] == [], name
