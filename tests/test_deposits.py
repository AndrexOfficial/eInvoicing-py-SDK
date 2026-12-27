"""Caparra e acconto: che documento si emette all'incasso, al saldo, alla disdetta.

La caparra confirmatoria non è un corrispettivo (Risoluzione AdE 197/E del
2007): nessun documento fiscale quando entra, quando torna, quando si
trattiene. L'acconto sì: si documenta subito, con l'IVA, e al saldo si deduce.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from einvoice import (
    Address,
    CommercialDocument,
    Deposit,
    DepositForfeit,
    DepositKind,
    DocumentType,
    LineItem,
    Party,
    PosPaymentMethod,
    Quote,
    ReceiptKind,
    ValidationError,
    balance_invoice,
    balance_receipt,
    build_fattura_xml,
    collect_deposit,
    deposit_from_dict,
    deposit_lines,
    deposit_payment,
    deposit_to_dict,
    forfeit_deposit,
    refund,
    translate,
)
from einvoice.i18n import LOCALES, number_marks
from einvoice.mock import check_sdi_file

SELLER = Party(name="Trattoria Da Mario Srl", vat_number="07643520567",
               address=Address("Via Roma 1", "20100", "Milano", "MI"))
BUYER = Party(name="Eventi Spa", vat_number="09876543217", sdi_code="ABCDEFG",
              address=Address("Via Verdi 9", "00100", "Roma", "RM"))
DAY = date(2026, 11, 10)
EVENT = date(2026, 12, 31)


def _menu() -> CommercialDocument:
    return CommercialDocument(number="PRE-31", date=DAY, merchant="Trattoria Da Mario", lines=[
        LineItem.from_gross("Cenone", 20, "80.00", 10),
        LineItem.from_gross("Vini", 10, "30.00", 22)])


def _quote() -> Quote:
    return Quote(number="P-31", date=DAY, seller=SELLER, buyer=BUYER, lines=[
        LineItem("Cenone aziendale", 40, Decimal("72.73"), 10),
        LineItem("Vini", 12, Decimal("24.59"), 22)])


def test_a_confirmatory_deposit_has_no_fiscal_document_ever():
    deposit = Deposit("C-1", DAY, "300", DepositKind.CONFIRMATORY, method="card",
                      refers_to="Prenotazione 31/12")
    assert collect_deposit(deposit, sale=_menu(), number="0001-0001") is None
    retained = forfeit_deposit(deposit, number="T-1", date=EVENT, reason="No-show")
    assert retained.out_of_scope and retained.document is None
    assert retained.amount == Decimal("300")


def test_the_kind_has_no_default():
    with pytest.raises(TypeError):
        Deposit("C-1", DAY, "300")  # type: ignore[call-arg]


def test_an_advance_on_a_quote_is_an_advance_invoice_split_over_the_rates():
    deposit = Deposit("A-1", DAY, "1000", DepositKind.ADVANCE)
    invoice = collect_deposit(deposit, sale=_quote(), number="40/2026")
    assert invoice.document_type is DocumentType.ADVANCE
    assert invoice.total_document() == Decimal("1000.00")
    assert {s.vat_rate for s in invoice.vat_summary()} == {Decimal("10.00"), Decimal("22.00")}
    findings = check_sdi_file(build_fattura_xml(invoice), received_on=EVENT).findings
    assert findings == [], [str(f) for f in findings]
    balance = balance_invoice(_quote(), [invoice], number="60/2026", date=EVENT)
    assert balance.total_document() + invoice.total_document() == _quote().total_document()


def test_a_deposit_that_is_also_an_advance_is_taxed_on_payment():
    deposit = Deposit("CA-1", DAY, "500", DepositKind.CONFIRMATORY_ADVANCE)
    assert deposit.kind.taxed_on_payment
    assert collect_deposit(deposit, sale=_quote(), number="41/2026").total_document() == Decimal("500.00")


def test_an_advance_at_the_till_and_its_balance_add_up_to_the_bill():
    deposit = Deposit("A-2", DAY, "250", DepositKind.ADVANCE, method="card", refers_to="Pren. 31/12")
    advance = collect_deposit(deposit, sale=_menu(), number="0001-0002")
    assert isinstance(advance, CommercialDocument) and advance.kind is ReceiptKind.SALE
    assert advance.total() == Decimal("250.00")
    assert advance.merchant == "Trattoria Da Mario"
    assert [(p.method, p.amount) for p in advance.payments] == [(PosPaymentMethod.CARD, Decimal("250"))]
    saldo = balance_receipt(_menu(), [advance], number="0001-0050", date=EVENT)
    assert saldo.total() + advance.total() == _menu().total()
    by_rate = {k: saldo.gross_by_rate().get(k, 0) + advance.gross_by_rate().get(k, 0)
               for k in _menu().gross_by_rate()}
    assert by_rate == _menu().gross_by_rate()
    with pytest.raises(ValidationError, match="coprono già"):
        balance_receipt(_menu(), [advance, saldo], number="0001-0051", date=EVENT)


def test_a_confirmatory_deposit_becomes_a_payment_of_the_full_sale():
    deposit = Deposit("C-2", DAY, "100", DepositKind.CONFIRMATORY, method="bank_transfer")
    tranche = deposit_payment(deposit)
    assert (tranche.method, tranche.amount, tranche.reference) == (
        PosPaymentMethod.BANK_TRANSFER, Decimal("100"), "C-2")
    with pytest.raises(ValidationError, match="si deduce"):
        deposit_payment(Deposit("A-3", DAY, "100", DepositKind.ADVANCE))


def test_a_retained_advance_needs_an_explicit_choice():
    deposit = Deposit("A-4", DAY, "300", DepositKind.ADVANCE)
    advance = collect_deposit(deposit, sale=_quote(), number="42/2026")
    with pytest.raises(ValidationError, match="treatment="):
        forfeit_deposit(deposit, number="T-2", date=EVENT)
    kept = forfeit_deposit(deposit, number="T-2", date=EVENT, treatment="keep_taxed")
    assert not kept.out_of_scope and kept.document is None
    penalty = forfeit_deposit(deposit, number="T-3", date=EVENT, treatment="penalty",
                              advance_document=advance, document_number="43/2026")
    assert penalty.out_of_scope
    assert penalty.document.document_type is DocumentType.CREDIT_NOTE
    assert penalty.document.total_document() == advance.total_document()
    till = collect_deposit(deposit, sale=_menu(), number="0001-0003")
    at_till = forfeit_deposit(deposit, number="T-4", date=EVENT, treatment="penalty",
                              advance_document=till, document_number="0001-0060")
    assert at_till.document.kind is ReceiptKind.RETURN and at_till.document.payments == []


def test_deposits_round_trip_through_json():
    deposit = Deposit("C-3", DAY, "120.50", DepositKind.CONFIRMATORY, method="card", payer="Rossi",
                      refers_to="Pren. 12", merchant="Trattoria", merchant_details=["Via Roma 1"])
    assert deposit_from_dict(deposit_to_dict(deposit)) == deposit
    back = refund(deposit, number="R-1", date=EVENT, doubled=True)
    assert deposit_from_dict(deposit_to_dict(back)) == back
    advance = Deposit("A-5", DAY, "300", DepositKind.ADVANCE)
    note_doc = collect_deposit(advance, sale=_quote(), number="44/2026")
    forfeit = forfeit_deposit(advance, number="T-5", date=EVENT, treatment="penalty",
                              advance_document=note_doc, document_number="45/2026")
    restored = deposit_from_dict(deposit_to_dict(forfeit))
    assert isinstance(restored, DepositForfeit)
    assert restored.document.total_document() == forfeit.document.total_document()
    till = forfeit_deposit(advance, number="T-6", date=EVENT, treatment="penalty",
                           advance_document=collect_deposit(advance, sale=_menu(), number="0001-0004"),
                           document_number="0001-0061")
    assert deposit_from_dict(deposit_to_dict(till)).document == till.document
    with pytest.raises(ValidationError):
        deposit_from_dict({"record": "boh"})


@pytest.mark.parametrize("locale", LOCALES)
def test_the_deposit_receipt_says_what_it_is_in_every_language(locale):
    deposit = Deposit("C-4", DAY, "300", DepositKind.CONFIRMATORY, method="card", locale=locale)
    lines = deposit_lines(deposit, width=32)
    # Le parole intere: in russo e in maltese «non fiscale» occupa due righe.
    text = " ".join(" ".join(lines).split())
    assert translate("deposit.receipt_title", locale) in text
    assert translate("receipt.not_fiscal", locale) in text
    assert all(len(line) <= 32 for line in lines)
    mark = number_marks(locale)[1]
    assert any(line.endswith(f"300{mark}00 EUR") for line in lines)
    doubled = refund(deposit, number="R-1", date=EVENT, doubled=True)
    assert any(line.endswith(f"600{mark}00 EUR") for line in deposit_lines(doubled, locale=locale))
