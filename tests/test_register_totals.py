"""Gli incassi di giornata come li trasmette il registratore, e le mance.

Le specifiche dei corrispettivi distinguono il non riscosso (beni, servizi,
fatture), gli omaggi, i beni in sospeso (acconti e buoni monouso), lo sconto a
pagare (buoni multiuso compresi) e i buoni pasto («Tipi Dati per i
Corrispettivi» 7.1). Il pacchetto li tiene distinti e li fa tornare negli
incassi; la mancia sta fuori dal corrispettivo ma dentro i soldi incassati.
"""
from __future__ import annotations

import json
from datetime import date
from decimal import Decimal

import pytest

from einvoice import (
    RT_FIELD_BY_POS,
    Address,
    CommercialDocument,
    LineItem,
    Party,
    PosPaymentMethod,
    ReceiptPayment,
    check_receipt,
    daily_takings,
    invoice_from_receipt,
    payment_means_for,
    receipt_from_dict,
    receipt_lines,
    receipt_to_dict,
    translate,
)
from einvoice.i18n import LOCALES, number_marks

DAY = date(2026, 12, 1)
SELLER = Party(name="Trattoria Da Mario Srl", vat_number="07643520567",
               address=Address("Via Roma 1", "20100", "Milano", "MI"))
BUYER = Party(name="Cliente Spa", vat_number="09876543217", sdi_code="ABCDEFG",
              address=Address("Via Verdi 9", "00100", "Roma", "RM"))


def _sale(number: str, payments, lines=None, **fields) -> CommercialDocument:
    return CommercialDocument(number=number, date=DAY, lines=lines or [
        LineItem.from_gross("Cena", 1, "55.00", 10)], payments=payments, **fields)


def test_a_tip_paid_with_the_card_is_money_but_not_takings():
    bill = _sale("0001-0001", [ReceiptPayment("card", "55.00")],
                 tips=[ReceiptPayment("card", "5.00")])
    assert bill.total() == Decimal("55.00") and bill.tips_total() == Decimal("5.00")
    assert bill.change() == 0
    day = daily_takings([bill])
    assert day.total == Decimal("55.00")                       # corrispettivi
    assert day.taxable + day.tax == Decimal("55.00")           # niente IVA sulla mancia
    assert day.payments["card"] == Decimal("60.00")            # ma i soldi ci sono
    assert day.tips == {"card": Decimal("5.00")} and day.tips_total == Decimal("5.00")
    assert day.register.electronic == Decimal("55.00")         # non nel tracciato RT
    invoice = invoice_from_receipt(bill, seller=SELLER, buyer=BUYER, number="1/2026", date=DAY,
                                   simplified=False)
    assert invoice.total_document() == Decimal("55.00")
    assert sum(p.amount for p in invoice.payments) == Decimal("55.00")


def test_a_cash_tip_stays_in_the_drawer_after_the_change():
    bill = _sale("0001-0002", [ReceiptPayment("cash", "60.00")], tips=[ReceiptPayment("cash", "3.00")])
    assert bill.change() == Decimal("5.00")
    day = daily_takings([bill])
    assert day.cash == Decimal("58.00")                        # 60 − 5 di resto + 3 di mancia
    assert day.register.cash == Decimal("55.00")


def test_every_kind_of_tender_lands_in_its_register_field():
    docs = [
        _sale("0001-0010", [ReceiptPayment("not_collected_services", "55.00")]),
        _sale("0001-0011", [ReceiptPayment("not_collected_invoiced", "55.00")]),
        _sale("0001-0012", [ReceiptPayment("gift", "55.00")]),
        _sale("0001-0013", [ReceiptPayment("advance_paid", "55.00", reference="A-1")]),
        _sale("0001-0014", [ReceiptPayment("discount_at_payment", "5.00"),
                            ReceiptPayment("card", "50.00")]),
        _sale("0001-0015", [ReceiptPayment("not_collected", "55.00")]),
        _sale("0001-0016", [ReceiptPayment("cheque", "55.00")]),
    ]
    reg = daily_takings(docs).register
    (ten,) = reg.rates
    net = Decimal("50.00")                                     # 55,00 / 1,10
    assert ten.not_collected_services == net
    assert ten.not_collected_invoiced == net
    assert ten.goods_pending == net
    assert ten.gifts == net
    # Nell'imponibile: omaggio, sconto a pagare, non riscosso beni, assegno.
    assert ten.taxable == net * 4
    assert ten.amount == net * 7 == sum(d.taxable_total() for d in docs)
    assert ten.tax == Decimal("20.00")
    assert reg.discount_at_payment == Decimal("5.00") and reg.electronic == Decimal("50.00")
    assert reg.cheques == Decimal("55.00") and reg.documents == 7
    data = reg.to_dict()
    assert data["Riepilogo"][0]["NonRiscossoServizi"] == "50.00"
    json.dumps(daily_takings(docs).to_dict())


def test_returns_and_voids_leave_the_taxable_and_show_on_their_own():
    sale = _sale("0001-0020", [ReceiptPayment("cash", "55.00")])
    other = _sale("0001-0021", [ReceiptPayment("card", "55.00")])
    reg = daily_takings([sale, other, other.void_document(number="0001-0022", date=DAY)]).register
    (ten,) = reg.rates
    assert (ten.voids, ten.taxable, ten.amount) == (Decimal("50.00"), Decimal("50.00"), Decimal("100.00"))


def test_a_non_collected_tranche_follows_its_rate_when_told():
    bill = _sale("0001-0030", [ReceiptPayment("not_collected_services", "10.00", vat_rate=22),
                               ReceiptPayment("cash", "65.00")],
                 lines=[LineItem.from_gross("Cena", 1, "55", 10), LineItem.from_gross("Vino", 1, "20", 22)])
    reg = daily_takings([bill]).register
    by_rate = {r.vat_rate: r for r in reg.rates}
    assert by_rate[Decimal("22")].not_collected_services == Decimal("8.20")
    assert by_rate[Decimal("10")].not_collected_services == 0


def test_the_takings_split_collected_and_not():
    day = daily_takings([
        _sale("0001-0040", [ReceiptPayment("gift", "55.00")]),
        _sale("0001-0041", [ReceiptPayment("card", "55.00")], tips=[ReceiptPayment("cash", "2")]),
    ])
    assert day.uncollected == Decimal("55.00")
    assert day.collected == Decimal("57.00")
    assert day.collected + day.uncollected == day.total + day.tips_total


def test_every_tender_has_a_register_field_entry_and_no_payment_code_invented():
    for method in PosPaymentMethod:
        assert method in RT_FIELD_BY_POS
        if not method.collected:
            assert payment_means_for(method).code is None, method


def test_receipts_keep_tips_counts_rates_and_references_through_json():
    bill = _sale("0001-0050", [ReceiptPayment("meal_voucher", "16", count=2, vat_rate=10),
                               ReceiptPayment("single_purpose_voucher", "20", reference="GC-1"),
                               ReceiptPayment("card", "19")],
                 tips=[ReceiptPayment("card", "4")])
    assert receipt_from_dict(receipt_to_dict(bill)) == bill
    assert receipt_to_dict(bill)["payments"][0] == {
        "method": "meal_voucher", "amount": "16", "count": 2, "vat_rate": "10"}


@pytest.mark.parametrize("locale", LOCALES)
def test_the_tip_prints_under_the_payments_outside_the_total(locale):
    bill = _sale("0001-0060", [ReceiptPayment("card", "55.00")], tips=[ReceiptPayment("card", "5.00")],
                 locale=locale)
    lines = receipt_lines(bill, width=32)
    tip = next(i for i, line in enumerate(lines) if line.startswith(translate("receipt.tip", locale)[:10]))
    mark = number_marks(locale)[1]
    total = next(i for i, line in enumerate(lines) if f"55{mark}00 EUR" in line)
    assert tip > total and lines[tip].endswith(f"5{mark}00")
    assert all(len(line) <= 32 for line in lines)


@pytest.mark.parametrize("method", list(PosPaymentMethod))
def test_every_tender_prints_a_word_not_a_key(method):
    for locale in LOCALES:
        label = translate(f"pos_method.{method.value}", locale)
        assert label != f"pos_method.{method.value}"


def test_tender_advisories():
    no_count = _sale("0001-0070", [ReceiptPayment("meal_voucher", "60")])
    assert {a.code for a in check_receipt(no_count)} >= {
        "receipt_meal_voucher_count", "receipt_meal_voucher_exceeds_total"}
    wrong_rate = _sale("0001-0071", [ReceiptPayment("not_collected_services", "55", vat_rate=4)])
    assert "receipt_payment_rate_missing" in {a.code for a in check_receipt(wrong_rate)}
    sale = _sale("0001-0072", [ReceiptPayment("card", "55")])
    reversal = sale.void_document(number="0001-0073", date=DAY)
    reversal.tips = [ReceiptPayment("card", "0")]
    codes = {a.code for a in check_receipt(reversal)}
    assert {"receipt_tip_on_reversal", "receipt_tip_not_positive"} <= codes
    assert check_receipt(_sale("0001-0074", [ReceiptPayment("gift", "55")])) == []
