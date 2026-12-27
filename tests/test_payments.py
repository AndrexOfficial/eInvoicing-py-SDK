"""Scadenzario, incassi, abbinamento e interessi di mora.

I tassi vengono dai comunicati in Gazzetta Ufficiale elencati in
``RATE_SOURCES``; i conti degli interessi sono rifatti a mano nei commenti.
"""
from __future__ import annotations

import json
from datetime import date, timedelta
from decimal import Decimal

import pytest

from einvoice import (
    Address,
    DocumentReference,
    DocumentType,
    Invoice,
    LineItem,
    Party,
    Payment,
    ValidationError,
    VatNature,
    WithholdingTax,
    parse_invoice,
)
from einvoice.payments import (
    ECB_REFERENCE_RATES,
    LEGAL_INTEREST_RATES,
    PAYMENTS_VERIFIED_AS_OF,
    RATE_SOURCES,
    RECOVERY_COSTS_FLAT,
    Collection,
    InterestBasis,
    OpenItem,
    PaymentStatus,
    amount_due,
    declared_documents,
    due_dates,
    installment_plan,
    interest_rates_reference,
    invoice_balance,
    late_interest,
    late_interest_note,
    late_payment_rate,
    open_items,
    reconcile,
)
from test_fatturapa_schema import assert_valid

D = Decimal
US = Party(name="Palestra Fit S.r.l.", vat_number="07643520567",
           address=Address("Via Roma 1", "20100", "Milano", "MI"))
CLIENT = Party(name="ACME Eventi S.p.A.", vat_number="09876543217", sdi_code="ABCDEFG",
               address=Address("Via Verdi 9", "00100", "Roma", "RM"))


def invoice(number: str = "1/2026", day: date = date(2026, 1, 10), net: str = "1000",
            rate: str = "22", **kw: object) -> Invoice:
    return Invoice(number=number, date=day, seller=US, buyer=CLIENT,
                   lines=[LineItem("Abbonamento annuale", D("1"), D(net), D(rate))], **kw)


def credit(amount_net: str, *, of: Invoice, number: str = "NC1", day: date = date(2026, 2, 1),
           kind: DocumentType = DocumentType.CREDIT_NOTE) -> Invoice:
    return Invoice(number=number, date=day, seller=US, buyer=CLIENT,
                   lines=[LineItem("Rettifica", D("1"), D(amount_net), D("22"))],
                   document_type=kind,
                   references=[DocumentReference("invoice", of.number, of.date)])


# ── tassi ──────────────────────────────────────────────────────────────────


def test_the_commercial_rate_is_the_semester_ecb_rate_plus_eight_points():
    assert late_payment_rate(date(2026, 3, 1)) == D("10.15")      # 2,15 + 8
    assert late_payment_rate(date(2026, 7, 1)) == D("10.40")      # 2,40 + 8
    assert late_payment_rate(date(2025, 2, 1)) == D("11.15")      # 3,15 + 8
    assert late_payment_rate(date(2026, 3, 1), InterestBasis.LEGAL) == D("1.60")


def test_a_rate_the_table_does_not_have_is_asked_for_not_guessed():
    with pytest.raises(ValidationError, match="non in tabella"):
        late_payment_rate(date(2023, 3, 1))
    with pytest.raises(ValidationError, match="non in tabella"):
        late_payment_rate(date(2028, 2, 1), InterestBasis.LEGAL)


def test_the_2027_legal_rate_is_the_one_in_the_gazette():
    """DM 14/12/2026, GU n. 291 del 15/12/2026: 3,40% dal 1° gennaio 2027. Un
    privato in ritardo a cavallo d'anno paga due tassi, ognuno per i suoi giorni."""
    assert late_payment_rate(date(2026, 12, 31), InterestBasis.LEGAL) == D("1.60")
    assert late_payment_rate(date(2027, 1, 1), InterestBasis.LEGAL) == D("3.40")
    interest = late_interest(D("1000"), date(2026, 12, 21), date(2027, 1, 10),
                             basis=InterestBasis.LEGAL)
    # 1000 × 1,60% × 10/365 = 0,44 · 1000 × 3,40% × 10/365 = 0,93
    assert [(p.rate, p.days, p.amount) for p in interest.periods] == [
        (D("1.60"), 10, D("0.44")), (D("3.40"), 10, D("0.93"))]


def test_the_ecb_rate_of_2027_is_not_there_before_the_ministry_publishes_it():
    """Il comunicato del primo semestre esce in Gazzetta a gennaio. Quando esce,
    si aggiungono il valore e la fonte in ``payments.py`` e questa prova si
    aggiorna: finché non c'è, il tasso si chiede."""
    if (2027, 1) in ECB_REFERENCE_RATES:
        assert "ecb:2027-1" in RATE_SOURCES
        return
    with pytest.raises(ValidationError, match=r"1° semestre 2027 non in tabella.*rate="):
        late_payment_rate(date(2027, 1, 11))


def test_every_rate_names_its_gazette_and_the_table_is_fresh():
    assert {f"ecb:{y}-{s}" for y, s in ECB_REFERENCE_RATES} | {
        f"legal:{y}" for y in LEGAL_INTEREST_RATES} == set(RATE_SOURCES)
    assert (date.today() - PAYMENTS_VERIFIED_AS_OF).days <= 365
    json.dumps(interest_rates_reference())


# ── interessi di mora ──────────────────────────────────────────────────────


def test_interest_runs_from_the_day_after_the_due_date():
    """Scaduta il 31/01, pagata il 10/02: dieci giorni. 1000 × 10,15% × 10/365 = 2,78."""
    interest = late_interest(D("1000"), date(2026, 1, 31), date(2026, 2, 10))
    assert interest.total == D("2.78")
    assert (interest.start, interest.end) == (date(2026, 2, 1), date(2026, 2, 10))
    assert late_interest(D("1000"), date(2026, 1, 31), date(2026, 1, 31)).total == D("0.00")


def test_each_semester_uses_its_own_rate_and_a_payment_lowers_the_capital_from_the_next_day():
    """21-30 giugno su 1000 al 10,15% = 2,78; 1-10 luglio su 600 al 10,40% = 1,71."""
    interest = late_interest(D("1000"), date(2026, 6, 20), date(2026, 7, 10),
                             payments=[(date(2026, 6, 30), D("400"))])
    assert [(p.start, p.end, p.principal, p.rate, p.amount) for p in interest.periods] == [
        (date(2026, 6, 21), date(2026, 6, 30), D("1000.00"), D("10.15"), D("2.78")),
        (date(2026, 7, 1), date(2026, 7, 10), D("600.00"), D("10.40"), D("1.71"))]
    assert interest.total == D("4.49")


def test_the_rate_changes_on_the_first_of_july_even_with_nothing_paid():
    """Venti giorni a cavallo del semestre, nessun incasso: 21-30 giugno al 10,15%
    (2,78) e 1-10 luglio al 10,40% (2,85). Un tratto solo al 10,15% darebbe 5,56."""
    interest = late_interest(D("1000"), date(2026, 6, 20), date(2026, 7, 10))
    assert [(p.rate, p.days, p.amount) for p in interest.periods] == [
        (D("10.15"), 10, D("2.78")), (D("10.40"), 10, D("2.85"))]
    assert interest.total == D("5.63")


def test_what_was_paid_by_the_due_date_was_never_late():
    interest = late_interest(D("1000"), date(2026, 3, 31), date(2026, 4, 30),
                             payments=[(date(2026, 3, 30), D("1000"))])
    assert interest.total == D("0.00") and not interest.periods


def test_an_agreed_rate_applies_to_the_whole_period():
    interest = late_interest(D("1000"), date(2026, 6, 20), date(2026, 7, 10), rate=D("5"))
    assert len(interest.periods) == 1 and interest.basis is None
    assert interest.total == D("2.74")              # 1000 × 5% × 20/365


def test_legal_interest_and_the_actual_days_of_a_leap_year():
    """Tasso legale 2024 al 2,50%, divisore 366: 10000 × 2,5% × 30/366 = 20,49."""
    interest = late_interest(D("10000"), date(2024, 3, 1), date(2024, 3, 31),
                             basis=InterestBasis.LEGAL, days_in_year=None)
    assert interest.total == D("20.49")
    assert D("40.00") == RECOVERY_COSTS_FLAT


# ── importo dovuto e piano a rate ──────────────────────────────────────────


def test_the_customer_owes_less_than_the_document_with_withholding_or_split_payment():
    assert amount_due(invoice()) == D("1220.00")
    withheld = invoice(withholdings=[WithholdingTax(D("200"), D("20"))])
    assert amount_due(withheld) == D("1020.00")              # 1220 − 200 di ritenuta
    split = invoice(split_payment=True)
    assert amount_due(split) == D("1000.00")                 # l'IVA la versa l'ente
    assert amount_due(credit("100", of=invoice())) == D("122.00")   # sempre positivo


def test_an_installment_plan_adds_up_to_the_cent_with_tp01():
    plan = installment_plan(D("100"), [date(2026, 1, 31), date(2026, 2, 28), date(2026, 3, 31)])
    assert [p.amount for p in plan] == [D("33.34"), D("33.33"), D("33.33")]
    assert {p.condition for p in plan} == {"TP01"}
    weighted = installment_plan(invoice(split_payment=True), [date(2026, 2, 1), date(2026, 3, 1)],
                                weights=[30, 70])
    assert [p.amount for p in weighted] == [D("300.00"), D("700.00")]
    assert installment_plan(D("50"), [date(2026, 2, 1)])[0].condition == "TP02"
    with pytest.raises(ValidationError, match="crescenti"):
        installment_plan(D("50"), [date(2026, 2, 1), date(2026, 1, 1)])


def test_an_invoice_paid_in_installments_passes_the_official_schema_and_reads_back():
    doc = invoice()
    doc.payments = installment_plan(doc, due_dates(doc.date, days=(30, 60, 90), end_of_month=True))
    xml = assert_valid(doc)
    back = parse_invoice(xml)
    assert [(p.amount, p.due_date, p.condition) for p in back.payments] == [
        (D("406.67"), date(2026, 2, 28), "TP01"), (D("406.67"), date(2026, 3, 31), "TP01"),
        (D("406.66"), date(2026, 4, 30), "TP01")]


def test_due_dates_from_days_or_months():
    assert due_dates(date(2026, 1, 31), months=(1, 2)) == [date(2026, 2, 28), date(2026, 3, 31)]
    assert due_dates(date(2026, 1, 10), days=(30,)) == [date(2026, 2, 9)]
    with pytest.raises(ValidationError):
        due_dates(date(2026, 1, 10), days=(30,), months=(1,))


# ── stato di una fattura ───────────────────────────────────────────────────


def _three_rates() -> Invoice:
    doc = invoice()
    doc.payments = installment_plan(doc, [date(2026, 2, 10), date(2026, 3, 10), date(2026, 4, 10)])
    return doc


def test_open_partial_overdue_paid_and_overpaid():
    doc = _three_rates()                     # 406,67 + 406,67 + 406,66
    first = Collection(date(2026, 2, 5), D("406.67"))
    assert invoice_balance(doc, as_of=date(2026, 2, 1)).status is PaymentStatus.OPEN
    assert invoice_balance(doc, [first], as_of=date(2026, 2, 20)).status is PaymentStatus.PARTIAL
    late = invoice_balance(doc, [first], as_of=date(2026, 3, 15))
    assert late.status is PaymentStatus.OVERDUE
    assert (late.overdue_amount, late.days_overdue, late.outstanding) == (
        D("406.67"), 5, D("813.33"))
    paid = invoice_balance(doc, [Collection(date(2026, 4, 1), D("1220"))], as_of=date(2026, 5, 1))
    assert paid.status is PaymentStatus.PAID and paid.outstanding == D("0.00")
    over = invoice_balance(doc, [Collection(date(2026, 4, 1), D("1250"))], as_of=date(2026, 5, 1))
    assert over.status is PaymentStatus.OVERPAID and over.outstanding == D("-30.00")
    assert PaymentStatus.OVERDUE.label("it") == "Scaduta"
    json.dumps(late.to_dict())


def test_the_split_payment_customer_pays_only_the_taxable_amount():
    doc = invoice(split_payment=True)
    balance = invoice_balance(doc, [Collection(date(2026, 2, 1), D("1000"))], as_of=date(2026, 3, 1))
    assert balance.status is PaymentStatus.PAID


def test_with_withholding_the_customer_pays_the_net():
    doc = invoice(withholdings=[WithholdingTax(D("200"), D("20"))])
    balance = invoice_balance(doc, [Collection(date(2026, 2, 1), D("1020"))], as_of=date(2026, 3, 1))
    assert balance.status is PaymentStatus.PAID


def test_a_credit_note_shrinks_the_last_installments_first():
    """Nota da 500 + 110 = 610: la terza rata (406,66) sparisce, la seconda scende a
    203,33. Con la prima pagata, la fattura è in regola fino al 10 marzo."""
    doc = _three_rates()
    note = credit("500", of=doc)
    balance = invoice_balance(doc, [Collection(date(2026, 2, 10), D("406.67"))], notes=[note],
                              as_of=date(2026, 3, 1))
    assert [i.amount for i in balance.installments] == [D("406.67"), D("203.33"), D("0.00")]
    assert (balance.credited, balance.outstanding, balance.status) == (
        D("610.00"), D("203.33"), PaymentStatus.PARTIAL)


def test_a_fully_credited_invoice_is_cancelled_and_a_debit_note_adds_its_own_installment():
    doc = invoice()
    assert invoice_balance(doc, notes=[credit("1000", of=doc)],
                           as_of=date(2026, 3, 1)).status is PaymentStatus.CANCELLED
    debit = credit("100", of=doc, number="ND1", kind=DocumentType.DEBIT_NOTE)
    debit.payments = [Payment(amount=D("122"), due_date=date(2026, 3, 31))]
    balance = invoice_balance(doc, notes=[debit], as_of=date(2026, 3, 1), default_term_days=30)
    assert balance.due_total == D("1342.00")
    assert [(i.due, i.amount) for i in balance.installments] == [
        (date(2026, 2, 9), D("1220.00")), (date(2026, 3, 31), D("122.00"))]
    assert balance.status is PaymentStatus.OVERDUE          # la fattura, a 30 giorni


def test_a_note_that_does_not_cite_the_invoice_is_refused():
    doc = invoice()
    stray = credit("10", of=invoice(number="99/2026"))
    with pytest.raises(ValidationError, match="non cita"):
        invoice_balance(doc, notes=[stray], as_of=date(2026, 3, 1))


def test_installments_that_do_not_add_up_are_fixed_on_the_last_one_and_flagged():
    """Fattura in scissione con le rate scritte al lordo: il cliente deve 1000, non 1220."""
    doc = invoice(split_payment=True)
    doc.payments = [Payment(amount=D("610"), due_date=date(2026, 2, 10)),
                    Payment(amount=D("610"), due_date=date(2026, 3, 10))]
    balance = invoice_balance(doc, as_of=date(2026, 1, 20))
    assert [i.amount for i in balance.installments] == [D("610.00"), D("390.00")]
    assert "schedule_mismatch" in {a.code for a in balance.advisories}


def test_interest_accrues_only_on_the_installments_that_are_late():
    """Prima rata (406,67) scaduta il 10/02 e pagata il 20/02: 10 giorni al 10,15% =
    1,13. La seconda, scaduta il 10/03, è pagata in tempo: niente."""
    doc = _three_rates()
    balance = invoice_balance(doc, [Collection(date(2026, 2, 20), D("406.67")),
                                    Collection(date(2026, 3, 10), D("406.67"))],
                              as_of=date(2026, 3, 31))
    interest = balance.late_interest()
    assert [(p.start, p.end, p.amount) for p in interest.periods] == [
        (date(2026, 2, 11), date(2026, 2, 20), D("1.13"))]


# ── abbinamento degli incassi ──────────────────────────────────────────────


def test_a_collection_goes_first_where_the_payer_said():
    items = [OpenItem("1/2026", D("100"), date(2026, 1, 31)),
             OpenItem("2/2026", D("100"), date(2026, 2, 28))]
    result = reconcile(items, [Collection(date(2026, 3, 5), D("100"), declared=("2/2026",))])
    assert [(a.document, a.amount, a.rule) for a in result.allocations] == [
        ("2/2026", D("100.00"), "declared")]


def test_without_a_declaration_the_oldest_overdue_debt_is_paid_first():
    items = [OpenItem("3/2026", D("100"), date(2026, 4, 30)),
             OpenItem("2/2026", D("100"), date(2026, 2, 28)),
             OpenItem("1/2026", D("100"), date(2026, 1, 31))]
    result = reconcile(items, [Collection(date(2026, 3, 5), D("250"))])
    assert [(a.document, a.amount, a.rule) for a in result.allocations] == [
        ("1/2026", D("100.00"), "overdue"), ("2/2026", D("100.00"), "overdue"),
        ("3/2026", D("50.00"), "not_yet_due")]
    assert result.unallocated == (D("0.00"),)


def test_debts_alike_in_every_criterion_share_the_payment_in_proportion():
    items = [OpenItem("A", D("300"), date(2026, 1, 31), date(2026, 1, 1)),
             OpenItem("B", D("100"), date(2026, 1, 31), date(2026, 1, 1))]
    result = reconcile(items, [Collection(date(2026, 3, 5), D("100"))])
    assert {(a.document, a.amount, a.rule) for a in result.allocations} == {
        ("A", D("75.00"), "proportional"), ("B", D("25.00"), "proportional")}


def test_interest_is_paid_before_its_capital():
    items = [OpenItem("1/2026", D("1000"), date(2026, 1, 31)),
             OpenItem("ND1", D("12.50"), date(2026, 3, 31), interest_for="1/2026")]
    result = reconcile(items, [Collection(date(2026, 3, 5), D("500"), declared=("1/2026",))])
    assert [(a.document, a.amount, a.rule) for a in result.allocations] == [
        ("ND1", D("12.50"), "interest_first"), ("1/2026", D("487.50"), "declared")]


def test_what_finds_no_debt_stays_unallocated():
    result = reconcile([OpenItem("1/2026", D("100"), date(2026, 1, 31))],
                       [Collection(date(2026, 3, 5), D("130"))])
    assert result.unallocated == (D("30.00"),)
    assert result.allocated_to("1/2026") == D("100.00")
    json.dumps(result.to_dict())


def test_open_items_come_from_balances_and_reconcile_back():
    doc = _three_rates()
    items = open_items([invoice_balance(doc, as_of=date(2026, 3, 15))])
    assert [i.amount for i in items] == [D("406.67"), D("406.67"), D("406.66")]
    result = reconcile(items, [Collection(date(2026, 3, 15), D("813.34"))])
    assert [i.amount for i in result.remaining] == [D("0.00"), D("0.00"), D("406.66")]


def test_a_document_number_is_found_whole_in_the_transfer_description():
    text = "Saldo fatt. 112/2026 e 12/2026, acconto 3/2026"
    assert declared_documents(text, ["12/2026", "112/2026", "3/2026", "4/2026"]) == (
        "112/2026", "12/2026", "3/2026")
    assert declared_documents("Pagamento 112/2026", ["12/2026"]) == ()


# ── la nota di debito degli interessi ──────────────────────────────────────


def test_the_late_interest_note_is_a_debit_note_outside_the_vat_base():
    doc = invoice(split_payment=True)
    interest = late_interest(D("1000"), date(2026, 1, 31), date(2026, 3, 2))
    note = late_interest_note(doc, interest, number="ND-INT-1", date=date(2026, 3, 3))
    assert note.document_type is DocumentType.DEBIT_NOTE
    [row] = note.lines
    assert (row.vat_rate, row.nature, row.unit_price) == (D("0"), VatNature.EXCLUDED, interest.total)
    assert row.exemption_reason.startswith("Escluso art. 15 c.1 n.1 DPR 633/72")
    assert "dal 01/02/2026 al 02/03/2026 sulla fattura n. 1/2026" in row.description
    assert not note.split_payment and note.resolved_exigibility() == "I"
    assert any(r.kind == "invoice" and r.doc_id == "1/2026" for r in note.references)
    xml = assert_valid(note)
    assert parse_invoice(xml).total_document() == interest.total


def test_from_2027_the_note_cites_the_consolidated_vat_act():
    interest = late_interest(D("1000"), date(2026, 11, 30), date(2026, 12, 30))
    note = late_interest_note(invoice(), interest, number="ND-INT-2", date=date(2027, 1, 4))
    assert note.lines[0].exemption_reason.startswith("Escluso art. 29 c.1 lett. a D.Lgs. 10/2026")


def test_no_interest_no_note_and_extra_lines_travel_with_it():
    doc = invoice()
    with pytest.raises(ValidationError, match="non ci sono interessi"):
        late_interest_note(doc, late_interest(D("10"), date(2026, 1, 31), date(2026, 1, 31)),
                           number="X", date=date(2026, 2, 1))
    interest = late_interest(D("1000"), date(2026, 1, 31), date(2026, 3, 2))
    costs = LineItem("Spese di recupero (art. 6 D.Lgs. 231/2002)", D("1"), RECOVERY_COSTS_FLAT,
                     D("0"), nature=VatNature.NOT_SUBJECT)
    note = late_interest_note(doc, interest, number="ND-INT-3", date=date(2026, 3, 3),
                              extra_lines=[costs])
    assert note.total_document() == interest.total + D("40.00")
    assert_valid(note)


def test_interest_days_never_count_the_due_date_itself():
    for days_late in (1, 2, 31):
        due = date(2026, 3, 31)
        interest = late_interest(D("365"), due, due + timedelta(days=days_late), rate=D("100"))
        assert interest.total == D(days_late)
