"""Il rimborso sceglie il documento da sé, e i rimborsi non superano il pagato.

Fattura (anche d'acconto) → nota di credito; scontrino → reso o annullo;
caparra confirmatoria → nessun documento fiscale, solo la ricevuta della
restituzione. Più rimborsi della stessa vendita non vanno mai oltre ciò che la
vendita valeva o ciò che il cliente ha davvero pagato.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from einvoice import (
    Address,
    CommercialDocument,
    Deposit,
    DepositKind,
    DepositRefund,
    DocumentType,
    Invoice,
    LineItem,
    Party,
    PosPaymentMethod,
    Quote,
    ReceiptKind,
    ReceiptPayment,
    ValidationError,
    advance_invoice,
    build_fattura_xml,
    plan_refund,
    refund,
)
from einvoice.mock import check_sdi_file

SELLER = Party(name="Palestra Fit Srl", vat_number="07643520567",
               address=Address("Via Roma 1", "20100", "Milano", "MI"))
BUYER = Party(name="Cliente Spa", vat_number="09876543217", sdi_code="ABCDEFG",
              address=Address("Via Verdi 9", "00100", "Roma", "RM"))
DAY = date(2026, 12, 1)


def _invoice() -> Invoice:
    return Invoice(number="20/2026", date=DAY, seller=SELLER, buyer=BUYER, lines=[
        LineItem("Abbonamento annuale", 1, Decimal("409.84"), 22),
        LineItem("Integratori", 4, Decimal("9.09"), 10)])


def _receipt() -> CommercialDocument:
    return CommercialDocument(number="0007-0011", date=DAY, rt_serial="99MEX000001", lines=[
        LineItem.from_gross("Borraccia", 2, "12.00", 22),
        LineItem.from_gross("Barretta", 5, "2.20", 10)],
        payments=[ReceiptPayment("card", "35.00")])


def test_an_advance_invoice_is_refunded_with_a_credit_note():
    quote = Quote(number="P-1", date=DAY, seller=SELLER, buyer=BUYER,
                  lines=[LineItem("Corso", 10, Decimal("40.98"), 22)])
    advance = advance_invoice(quote, number="30/2026", date=DAY, amount="150")
    assert advance.document_type is DocumentType.ADVANCE
    plan = plan_refund(advance, number="31/2026", date=date(2026, 12, 5), amount="60",
                       method="bank_transfer")
    assert plan.kind == "credit_note" and plan.fiscal
    assert plan.amount == Decimal("60.00") and plan.method is PosPaymentMethod.BANK_TRANSFER
    # Il mezzo non finisce nella nota: è uno storno, non un incasso.
    assert plan.document.payments == []
    findings = check_sdi_file(build_fattura_xml(plan.document), received_on=date(2026, 12, 31)).findings
    assert findings == [], [str(f) for f in findings]


def test_repeated_partial_refunds_never_pass_the_invoice():
    invoice = _invoice()
    notes: list[Invoice] = []
    for i, amount in enumerate(["100.00", "100.00", "100.00"], start=1):
        notes.append(refund(invoice, number=f"NC-{i}", date=date(2026, 12, 5), amount=amount,
                            already_refunded=notes))
    left = invoice.total_document() - Decimal("300.00")
    with pytest.raises(ValidationError, match="supera il residuo"):
        refund(invoice, number="NC-4", date=date(2026, 12, 5), amount=left + Decimal("0.01"),
               already_refunded=notes)
    last = refund(invoice, number="NC-4", date=date(2026, 12, 5), already_refunded=notes)
    assert sum(n.total_document() for n in [*notes, last]) == invoice.total_document()


def test_refunds_never_pass_what_was_actually_paid():
    invoice = _invoice()
    first = refund(invoice, number="NC-1", date=date(2026, 12, 5), amount="200", paid="300")
    with pytest.raises(ValidationError, match="supera il pagato"):
        refund(invoice, number="NC-2", date=date(2026, 12, 5), amount="100.01", paid="300",
               already_refunded=[first])
    refund(invoice, number="NC-2", date=date(2026, 12, 5), amount="100", paid="300",
           already_refunded=[first])


def test_an_invoice_is_not_voided_and_the_history_must_be_notes():
    invoice = _invoice()
    with pytest.raises(ValidationError, match="non si annulla"):
        refund(invoice, number="NC-1", date=DAY, void=True)
    with pytest.raises(ValidationError, match="note di credito"):
        refund(invoice, number="NC-1", date=DAY, amount="1", already_refunded=[_receipt()])


def test_a_receipt_is_returned_with_the_means_the_money_goes_back_by():
    sale = _receipt()
    plan = plan_refund(sale, number="0007-0012", date=DAY, lines={0: 1}, method="cash")
    assert plan.kind == "return" and plan.amount == Decimal("12.00")
    assert [(p.method, p.amount) for p in plan.document.payments] == [
        (PosPaymentMethod.CASH, Decimal("12.00"))]
    second = refund(sale, number="0007-0013", date=DAY, lines={0: 1}, already_refunded=[plan.document])
    assert second.kind is ReceiptKind.RETURN
    with pytest.raises(ValidationError, match="fuori da"):
        refund(sale, number="0007-0014", date=DAY, lines={0: 1},
               already_refunded=[plan.document, second])


def test_a_receipt_already_partly_returned_is_not_voided():
    sale = _receipt()
    back = refund(sale, number="0007-0012", date=DAY, lines={1: 2})
    with pytest.raises(ValidationError, match="non si annulla"):
        refund(sale, number="0007-0013", date=DAY, void=True, already_refunded=[back])
    void = refund(_receipt(), number="0007-0014", date=DAY, void=True, method="cash")
    assert void.kind is ReceiptKind.VOID
    assert [(p.method, p.amount) for p in void.payments] == [(PosPaymentMethod.CASH, void.total())]


def test_a_confirmatory_deposit_is_given_back_without_a_fiscal_document():
    deposit = Deposit("C-7", DAY, "200", DepositKind.CONFIRMATORY, method="bank_transfer")
    plan = plan_refund(deposit, number="R-1", date=date(2026, 12, 9), amount="50")
    assert plan.document is None and not plan.fiscal and plan.kind == "deposit_refund"
    assert isinstance(plan.record, DepositRefund) and plan.amount == Decimal("50.00")
    rest = refund(deposit, number="R-2", date=date(2026, 12, 9), already_refunded=[plan.record])
    assert rest.returned == Decimal("150.00")
    with pytest.raises(ValidationError, match="già stata restituita"):
        refund(deposit, number="R-3", date=date(2026, 12, 9), already_refunded=[plan.record, rest])
    doubled = refund(Deposit("C-8", DAY, "200", DepositKind.CONFIRMATORY), number="R-4",
                     date=date(2026, 12, 9), doubled=True)
    assert (doubled.returned, doubled.damages, doubled.amount) == (
        Decimal("200.00"), Decimal("200.00"), Decimal("400.00"))


def test_an_advance_is_refunded_through_its_own_document():
    advance = Deposit("A-1", DAY, "100", DepositKind.ADVANCE)
    with pytest.raises(ValidationError, match="documento fiscale"):
        refund(advance, number="R-1", date=DAY)
    with pytest.raises(TypeError):
        refund("non è un documento", number="R-1", date=DAY)  # type: ignore[arg-type]
