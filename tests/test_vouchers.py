"""Buoni corrispettivo (art. 6-bis/6-ter/6-quater DPR 633/72) e buoni pasto.

Monouso: IVA alla vendita del buono, il riscatto non si tassa di nuovo (beni in
sospeso sul registratore). Multiuso: niente IVA alla vendita, IVA al riscatto
sulla vendita intera (sconto a pagare sul registratore). Buoni pasto: non
riscosso sullo scontrino, IVA sulla fattura alla società emettitrice che cita
gli scontrini.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from lxml import etree

from einvoice import (
    Address,
    CommercialDocument,
    DocumentType,
    LineItem,
    Party,
    PosPaymentMethod,
    ReceiptPayment,
    ValidationError,
    VatNature,
    Voucher,
    VoucherKind,
    build_fattura_xml,
    daily_takings,
    meal_voucher_invoice,
    parse_invoice,
    redeem_voucher,
    sell_voucher,
    voucher_balance,
    voucher_from_dict,
    voucher_invoice,
    voucher_kind,
    voucher_to_dict,
)
from einvoice.mock import check_sdi_file
from test_fatturapa_schema import SCHEMA

SELLER = Party(name="Trattoria Da Mario Srl", vat_number="07643520567",
               address=Address("Via Roma 1", "20100", "Milano", "MI"))
ISSUER = Party(name="Buoni Pasto Italia Spa", vat_number="09876543217", sdi_code="ABCDEFG",
               address=Address("Via Verdi 9", "00100", "Roma", "RM"))
DAY = date(2026, 12, 1)


def _dinner(**overrides) -> Voucher:
    fields = {"code": "GC-1", "kind": VoucherKind.SINGLE_PURPOSE, "face_value": "50",
              "issued_on": DAY, "expires_on": date(2027, 11, 30), "vat_rate": "10"}
    fields.update(overrides)
    return Voucher(**fields)


def test_the_kind_follows_from_how_many_vat_treatments_are_known():
    assert voucher_kind([(10, None)]) is VoucherKind.SINGLE_PURPOSE
    assert voucher_kind([(10, None), ("10.00", None)]) is VoucherKind.SINGLE_PURPOSE
    assert voucher_kind([(10, None), (22, None)]) is VoucherKind.MULTI_PURPOSE
    assert voucher_kind([]) is VoucherKind.MULTI_PURPOSE
    assert voucher_kind([(0, VatNature.EXEMPT), (0, VatNature.NOT_SUBJECT)]) is VoucherKind.MULTI_PURPOSE


def test_a_single_purpose_voucher_is_taxed_when_sold():
    sale = sell_voucher(_dinner(), number="0001-0001", date=DAY,
                        payments=[ReceiptPayment("card", "50")])
    assert sale.total() == Decimal("50.00")
    (summary,) = sale.vat_summary()
    assert summary.vat_rate == Decimal("10") and summary.taxable + summary.tax == Decimal("50.00")
    assert sale.lines[0].article_code == "GC-1"
    invoice = voucher_invoice(_dinner(), seller=SELLER, buyer=ISSUER, number="50/2026", date=DAY,
                              quantity=10)
    assert invoice.total_document() == Decimal("500.00")
    assert SCHEMA.validate(etree.fromstring(build_fattura_xml(invoice))), SCHEMA.error_log


def test_a_multi_purpose_voucher_sold_is_not_an_operation():
    gift = Voucher("MP-1", VoucherKind.MULTI_PURPOSE, "100", DAY)
    assert sell_voucher(gift, number="0001-0002", date=DAY) is None
    with pytest.raises(ValidationError, match="6-quater"):
        voucher_invoice(gift, seller=SELLER, buyer=ISSUER, number="51/2026", date=DAY)
    with pytest.raises(ValidationError, match="non ha un'aliquota"):
        Voucher("MP-2", VoucherKind.MULTI_PURPOSE, "100", DAY, vat_rate=22).validate()
    with pytest.raises(ValidationError, match="serve l'aliquota"):
        Voucher("SP-1", VoucherKind.SINGLE_PURPOSE, "100", DAY).validate()


def test_a_voucher_never_pays_more_than_it_is_worth():
    voucher = _dinner()
    first = redeem_voucher(voucher, "20", on=DAY)
    assert first.method is PosPaymentMethod.SINGLE_PURPOSE_VOUCHER and first.reference == "GC-1"
    assert voucher_balance(voucher, [first]) == Decimal("30.00")
    rest = redeem_voucher(voucher, on=DAY, already_redeemed=[first])
    assert rest.amount == Decimal("30.00")
    with pytest.raises(ValidationError, match="niente da riscattare"):
        redeem_voucher(voucher, on=DAY, already_redeemed=[first, rest])
    with pytest.raises(ValidationError, match="supera"):
        redeem_voucher(voucher, "30.01", already_redeemed=[first])
    multi = redeem_voucher(Voucher("MP-1", VoucherKind.MULTI_PURPOSE, "100", DAY), "40")
    assert multi.method is PosPaymentMethod.MULTI_PURPOSE_VOUCHER


def test_an_expired_voucher_is_flagged_not_refused():
    voucher = _dinner(expires_on=date(2026, 12, 10))
    assert [a.code for a in voucher.check(date(2026, 12, 11))] == ["voucher_expired"]
    assert voucher.check(date(2026, 12, 10)) == []
    redeem_voucher(voucher, "10", on=date(2027, 1, 5))
    discounted = Voucher("MP-1", VoucherKind.MULTI_PURPOSE, "50", DAY, price="45")
    assert [a.code for a in discounted.check()] == ["voucher_discounted_multi_purpose"]


def test_redeemed_vouchers_land_where_the_register_puts_them():
    single = CommercialDocument(number="0001-0010", date=DAY, lines=[
        LineItem.from_gross("Cena", 1, "50", 10)],
        payments=[redeem_voucher(_dinner())])
    multi = CommercialDocument(number="0001-0011", date=DAY, lines=[
        LineItem.from_gross("Cena", 1, "60", 10), LineItem.from_gross("Vino", 1, "20", 22)],
        payments=[redeem_voucher(Voucher("MP-1", VoucherKind.MULTI_PURPOSE, "50", DAY)),
                  ReceiptPayment("cash", "30")])
    register = daily_takings([single, multi]).register
    ten = next(r for r in register.rates if r.vat_rate == 10)
    # Monouso: già tassato alla vendita del buono, esce dall'imponibile del giorno.
    assert ten.goods_pending == Decimal("45.45")
    # Multiuso: tassato ora per intero, nello sconto a pagare.
    assert ten.taxable == Decimal("54.55")
    assert register.discount_at_payment == Decimal("50.00")
    assert register.cash == Decimal("30.00")


def test_vouchers_round_trip_through_json():
    voucher = _dinner(description="Cena per due", price="45")
    assert voucher_from_dict(voucher_to_dict(voucher)) == voucher
    gift = Voucher("MP-1", VoucherKind.MULTI_PURPOSE, "100", DAY)
    assert voucher_from_dict(voucher_to_dict(gift)) == gift


# ── buoni pasto ────────────────────────────────────────────────────────────


def _meals() -> list[CommercialDocument]:
    first = CommercialDocument(number="0012-0003", date=DAY, lines=[
        LineItem.from_gross("Menu del giorno", 2, "12.50", 10),
        LineItem.from_gross("Birra", 1, "5.00", 22)],
        payments=[ReceiptPayment("meal_voucher", "16.00", count=2), ReceiptPayment("card", "14.00")])
    second = CommercialDocument(number="0012-0004", date=date(2026, 12, 2), lines=[
        LineItem.from_gross("Primo", 1, "9.00", 10)],
        payments=[ReceiptPayment("meal_voucher", "8.00", count=1), ReceiptPayment("cash", "1.00")])
    wrong = CommercialDocument(number="0012-0005", date=date(2026, 12, 2), lines=[
        LineItem.from_gross("Primo", 1, "9.00", 10)],
        payments=[ReceiptPayment("meal_voucher", "8.00", count=1), ReceiptPayment("cash", "1.00")])
    return [first, second, wrong, wrong.void_document(number="0012-0006", date=date(2026, 12, 2))]


def test_the_issuer_is_invoiced_the_face_value_with_the_receipts_cited():
    invoice = meal_voucher_invoice(_meals(), seller=SELLER, issuer=ISSUER, number="70/2026",
                                   date=date(2026, 12, 31), meal_voucher_option=True)
    assert invoice.document_type is DocumentType.INVOICE
    assert invoice.total_document() == Decimal("24.00")          # i valori facciali, al centesimo
    assert [ln.vat_rate for ln in invoice.lines] == [Decimal("10"), Decimal("10")]
    assert "0012-0003" in invoice.lines[0].description and "0012-0004" in invoice.lines[1].description
    assert not any("0012-0005" in ln.description for ln in invoice.lines)   # annullato
    assert "01/12/2026" in invoice.causale and "02/12/2026" in invoice.causale
    xml = build_fattura_xml(invoice)
    assert SCHEMA.validate(etree.fromstring(xml)), SCHEMA.error_log
    findings = check_sdi_file(xml, received_on=date(2026, 12, 31)).findings
    assert findings == [], [str(f) for f in findings]
    assert parse_invoice(xml).total_document() == Decimal("24.00")


def test_without_the_option_the_voucher_follows_the_rates_of_the_receipt():
    invoice = meal_voucher_invoice(_meals()[:1], seller=SELLER, issuer=ISSUER, number="71/2026",
                                   date=date(2026, 12, 31))
    assert {ln.vat_rate for ln in invoice.lines} == {Decimal("10"), Decimal("22")}
    assert invoice.total_document() == Decimal("16.00")
    pinned = CommercialDocument(number="0012-0007", date=DAY, lines=[
        LineItem.from_gross("Menu", 1, "12.50", 10), LineItem.from_gross("Vino", 1, "5", 22)],
        payments=[ReceiptPayment("meal_voucher", "10", count=1, vat_rate=10),
                  ReceiptPayment("cash", "7.50")])
    only_food = meal_voucher_invoice([pinned], seller=SELLER, issuer=ISSUER, number="72/2026",
                                     date=date(2026, 12, 31))
    assert {ln.vat_rate for ln in only_food.lines} == {Decimal("10")}


def test_the_same_receipt_twice_or_no_voucher_is_refused():
    first = _meals()[0]
    with pytest.raises(ValidationError, match="due volte"):
        meal_voucher_invoice([first, first], seller=SELLER, issuer=ISSUER, number="73/2026",
                             date=date(2026, 12, 31))
    plain = CommercialDocument(number="0012-0008", date=DAY, lines=[
        LineItem.from_gross("Caffè", 1, "1.20", 10)], payments=[ReceiptPayment("cash", "1.20")])
    with pytest.raises(ValidationError, match="nessun buono"):
        meal_voucher_invoice([plain], seller=SELLER, issuer=ISSUER, number="74/2026",
                             date=date(2026, 12, 31))


def test_with_the_option_the_register_moves_the_vouchers_out_of_the_taxable():
    """ST RT v11.2 §2.7.1: valore netto dei ticket nel NonRiscossoServizi del 10%,
    RifNormativo «TICKET»."""
    meals = _meals()[:2]
    plain = daily_takings(meals).register
    option = daily_takings(meals, meal_voucher_option=True).register
    ten_plain = next(r for r in plain.rates if r.vat_rate == 10)
    ten_option = next(r for r in option.rates if r.vat_rate == 10)
    assert ten_plain.not_collected_services == 0 and ten_plain.legal_reference is None
    assert ten_option.not_collected_services == Decimal("21.82")      # 24,00 / 1,10
    assert ten_option.legal_reference == "TICKET"
    assert ten_option.taxable == ten_plain.taxable - Decimal("21.82")
    assert ten_option.amount == ten_plain.amount
    assert (option.tickets, option.ticket_count) == (Decimal("24.00"), 3)
