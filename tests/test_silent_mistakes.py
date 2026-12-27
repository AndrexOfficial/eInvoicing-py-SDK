"""Sviste di chi chiama che darebbero un documento sbagliato senza dirlo.

Una quantità scritta come testo, un argomento con il nome sbagliato, la stessa
fattura passata due volte: o il risultato è quello giusto, o arriva un errore che
dice che cosa correggere.
"""
from __future__ import annotations

import random
import time
from datetime import date
from decimal import Decimal

import pytest

from einvoice import (
    Address,
    AllowanceCharge,
    CommercialDocument,
    DeliveryLine,
    DeliveryNote,
    Invoice,
    LineItem,
    Party,
    PosPaymentMethod,
    ReceiptPayment,
    balance_invoice,
    build_ledger,
    credit_balance,
    credit_note_for,
    deferred_invoice,
    invoice_from_receipt,
    validate_lottery_code,
)
from einvoice.commerce import NumberFormat, check_sequence
from einvoice.errors import EInvoiceWarning, ValidationError
from einvoice.formats.en16931 import item_codes
from einvoice.models import ArticleCode
from einvoice.payments import Collection, OpenItem, declared_documents, reconcile
from einvoice.subscriptions import change_plan

SELLER = Party(name="Officina Prova Srl", vat_number="12345670017",
               address=Address("Via Roma 1", "10100", "Torino", "TO", "IT"))
BUYER = Party(name="Cliente Srl", vat_number="00488410010",
              address=Address("Via Po 2", "10100", "Torino", "TO", "IT"))
DAY = date(2026, 12, 1)


def _invoice(*lines: LineItem, number: str = "1/2026", **changes) -> Invoice:
    return Invoice(**{"number": number, "date": DAY, "seller": SELLER, "buyer": BUYER,
                      "lines": list(lines) or [LineItem("Ricambio", Decimal("1"), Decimal("100"),
                                                        Decimal("22"))], **changes})


# ── note di credito ────────────────────────────────────────────────────────


def test_quantities_written_as_text_credit_the_same_cents():
    """Con le quantità come testo il saldo lasciava fuori un centesimo."""
    rnd = random.Random(4)
    compared = 0
    for _ in range(300):
        lines = [LineItem(f"Riga {n}", Decimal(rnd.randint(1, 5)),
                          Decimal(rnd.randint(1, 999)) / 1000, Decimal("22"))
                 for n in range(rnd.randint(1, 4))]
        invoice = _invoice(*lines)
        try:
            first = credit_note_for(invoice, number="NC1", date=DAY, lines={0: 1})
        except ValidationError:
            continue
        left = {line.index: line.remaining_quantity
                for line in credit_balance(invoice, [first]).lines if line.remaining_quantity > 0}
        if not left:
            continue
        rest = [credit_note_for(invoice, number="NC2", date=DAY, lines=asked,
                                already_credited=[first]).total_document()
                for asked in (left, {n: str(quantity) for n, quantity in left.items()})]
        assert rest[0] == rest[1]
        compared += 1
    assert compared > 200


def test_a_credit_note_of_five_thousand_lines_is_matched_quickly():
    invoice = _invoice(*[LineItem(f"Riga {n}", Decimal("2"), Decimal("1.50"), Decimal("22"))
                         for n in range(5000)])
    note = credit_note_for(invoice, number="NC1", date=DAY)
    start = time.process_time()
    balance = credit_balance(invoice, [note])
    assert time.process_time() - start < 0.5
    assert balance.fully_credited
    assert all(line.remaining_quantity == 0 for line in balance.lines)


# ── argomenti con il nome sbagliato, righe cambiate ────────────────────────


def test_the_balance_of_an_invoice_names_an_unknown_field():
    """Restava su un attributo che nessuno legge, senza dirlo."""
    with pytest.warns(EInvoiceWarning, match="causle"):
        balance = balance_invoice(_invoice(), [], number="9/2026", date=DAY, causle="Saldo")
    assert balance.causale is None and not hasattr(balance, "causle")


def test_the_balance_of_an_invoice_reads_amounts_like_the_constructor():
    balance = balance_invoice(_invoice(), [], number="9/2026", date=DAY,
                              causale="Saldo", rounding="0.01")
    assert (balance.number, balance.causale) == ("9/2026", "Saldo")
    assert balance.total_document() == Decimal("122.01")


def _receipt(*lines: LineItem) -> CommercialDocument:
    return CommercialDocument("0001-0002", DAY, list(lines) or [
        LineItem.from_gross("Caffè", Decimal("1"), Decimal("1.20"), Decimal("10"))],
        payments=[ReceiptPayment(PosPaymentMethod.CASH, Decimal("1.20"))])


def test_lines_that_do_not_match_the_receipt_are_not_rounded_away():
    """Prima usciva una fattura da 122 euro con un arrotondamento di -120,80."""
    with pytest.raises(ValidationError, match=r"1\.20.*122\.00"):
        invoice_from_receipt(_receipt(), seller=SELLER, buyer=BUYER, number="1/2026", date=DAY,
                             lines=[LineItem("Altro", Decimal("1"), Decimal("100"), Decimal("22"))])


def test_the_cents_of_a_real_receipt_still_go_in_the_rounding():
    receipt = _receipt(*[LineItem.from_gross(f"Voce {n}", Decimal("0.333"), Decimal(n) / 7,
                                             Decimal(rate))
                         for n in range(1, 30) for rate in ("4", "10", "22")])
    invoice = invoice_from_receipt(receipt, seller=SELLER, buyer=BUYER, number="1/2026", date=DAY)
    assert invoice.total_document() == receipt.total()


# ── incassi ────────────────────────────────────────────────────────────────


def test_a_collection_may_name_its_only_invoice_as_text():
    """Una stringa si leggeva lettera per lettera: «F», «T», «-», «1»."""
    items = [OpenItem("FT-1", Decimal("100"), due=date(2026, 12, 31)),
             OpenItem("FT-2", Decimal("100"), due=date(2026, 1, 1))]
    paid = Collection(DAY, Decimal("100"), declared="FT-1")
    assert paid.declared == ("FT-1",)
    assert reconcile(items, [paid]).allocated_to("FT-1") == Decimal("100.00")


def test_invoices_named_in_a_bank_transfer_are_found_quickly():
    numbers = [f"FT-{n}/2026" for n in range(5000)]
    start = time.process_time()
    for n in range(0, 100):
        text = f"SALDO FATTURE FT-{n}/2026 E FT-{n + 50}/2026"
        assert declared_documents(text, numbers) == (f"FT-{n}/2026", f"FT-{n + 50}/2026")
    assert time.process_time() - start < 2


def test_a_number_inside_a_longer_one_is_not_named():
    assert declared_documents("saldo FT-12", ["FT-1", "FT-12", "2"]) == ("FT-12",)
    assert declared_documents("FT-12 e FT-1", ["FT-1"]) == ("FT-1",)


# ── registri IVA ───────────────────────────────────────────────────────────


def test_the_same_invoice_twice_in_the_registers_is_reported():
    invoice = _invoice()
    ledger = build_ledger(issued=[invoice, invoice], received=[_invoice(number="7"),
                                                               _invoice(number="7")])
    found = [advisory for advisory in ledger.advisories
             if advisory.code == "ledger_duplicate_document"]
    assert len(found) == 2
    assert "1/2026" in found[0].message
    assert "7" in found[1].message


def test_two_suppliers_may_use_the_same_number():
    other = Party(name="Altro fornitore Srl", vat_number="01234567897", address=SELLER.address)
    ledger = build_ledger(received=[_invoice(number="7"), _invoice(number="7", seller=other)])
    assert not [a for a in ledger.advisories if a.code == "ledger_duplicate_document"]


# ── numeri ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("number", ["9" * 5000 + "/2026", "٣/2026", "３/2026", "3/２０２６"])
def test_a_number_that_is_not_ours_is_unreadable_and_does_not_break(number):
    assert NumberFormat().parse(number) is None
    assert [a.code for a in check_sequence([(number, DAY)])] == ["numbering_unreadable"]


def test_delivery_notes_with_very_long_numbers_still_sort():
    notes = [DeliveryNote(number, DAY, SELLER, BUYER,
                          [DeliveryLine("Merce", Decimal("1"), unit_price=Decimal("1"),
                                        vat_rate=Decimal("22"))])
             for number in ("9" * 5000, "DDT-10", "DDT-9", "DDT-010b")]
    invoice = deferred_invoice(notes, number="2/2026", date=date(2026, 12, 31))
    assert [r.doc_id for r in invoice.references] == ["9" * 5000, "DDT-9", "DDT-10", "DDT-010b"]


def test_a_lottery_code_read_by_a_scanner_with_a_newline_is_not_valid():
    assert validate_lottery_code("ABCD1234")
    assert not validate_lottery_code("ABCD1234\n")


def test_a_scheme_in_foreign_digits_is_not_an_identifier_scheme():
    codes = item_codes(LineItem("Filtro", Decimal("1"), Decimal("1"), Decimal("22"),
                                article_codes=[ArticleCode("०१६०", "4006381333931")]))
    assert codes.standard is None
    assert codes.attributes == [("०१६०", "4006381333931")]


# ── abbonamenti ────────────────────────────────────────────────────────────


def test_a_new_plan_without_quantity_is_refused():
    invoice = _invoice(LineItem("Abbonamento", Decimal("1"), Decimal("100"), Decimal("22"),
                                period_start=date(2026, 1, 1), period_end=date(2026, 12, 31)))
    empty = LineItem("Piano nuovo", Decimal("0"), Decimal("100"), Decimal("22"),
                     discounts=[AllowanceCharge(Decimal("1"))])
    with pytest.raises(ValidationError, match="quantità"):
        change_plan(invoice, line=0, change_on=date(2026, 7, 1), new_line=empty,
                    credit_number="NC1", invoice_number="2/2026", date=date(2026, 7, 1))
