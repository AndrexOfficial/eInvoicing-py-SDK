"""FA(3) riletto: il giro scrivi→rileggi, campo per campo, e i file del Ministero.

Un campo che si scrive e non si rilegge non rompe niente di visibile: il file
resta valido e cambiano gli importi alla riemissione. Per questo il confronto
è sui dataclass interi, dopo aver validato il file contro lo schema, e le
perdite dichiarate in docs/PARSING.md hanno ciascuna la sua prova.
"""
from __future__ import annotations

import dataclasses
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from einvoice import (
    Address,
    AllowanceCharge,
    BankAccount,
    DocumentReference,
    DocumentType,
    LineItem,
    Party,
    Payment,
    PaymentMeans,
    VatNature,
    compare_declared_totals,
    detect_standard,
    parse_invoice,
    parse_invoices,
    parse_ksef_xml,
    read_ksef_details,
)
from einvoice.formats.ksef import KsefDetails, build_ksef_xml
from test_ksef_schema import CASES, CREATED, _credit_note, assert_valid, invoice, render

SAMPLES = Path(__file__).parent / "schemas" / "ksef" / "przyklady"


def _full():
    """Ogni campo che FA(3) sa riportare indietro, acceso."""
    return invoice(
        seller=dataclasses.replace(invoice().seller),
        buyer=Party(name="Firma Klient S.A.", vat_number="7680002466", country_code="PL",
                    email="faktury@klient.pl", phone="+48123456789",
                    address=Address("ul. Długa 5", "30-001", "Kraków", country="PL")),
        lines=[
            LineItem("Obiad firmowy", 10, Decimal("45.00"), 8, unit_of_measure="szt.",
                     article_code="OB-1", period_start=date(2026, 11, 1),
                     period_end=date(2026, 11, 30)),
            LineItem("Wino", 2, Decimal("80.00"), 23, discounts=[AllowanceCharge(Decimal("20"))],
                     period_start=date(2026, 11, 1), period_end=date(2026, 11, 30)),
            LineItem("Karnet ucznia", 1, Decimal("120"), 0, nature=VatNature.EXEMPT,
                     exemption_reason="art. 43 ust. 1 pkt 32 ustawy o VAT",
                     period_start=date(2026, 11, 1), period_end=date(2026, 11, 30)),
            LineItem("Usługa za granicą", 1, Decimal("300"), 0, nature=VatNature.NOT_SUBJECT,
                     period_start=date(2026, 11, 1), period_end=date(2026, 11, 30)),
        ],
        causale=("Kolacja świąteczna dla zespołu " * 12).strip(),
        payment_terms_note="Płatne przelewem w 14 dni.",
        payments=[Payment(PaymentMeans.BANK_TRANSFER, due_date=date(2026, 12, 22),
                          account=BankAccount("PL61109010140000071219812874", bic="WBKPPLPP",
                                              bank_name="Santander Bank Polska"))],
        references=[DocumentReference("ddt", "WZ/2026/55"), DocumentReference("contract", "UM/7"),
                    DocumentReference("order", "ZAM/1", date(2026, 10, 30))],
        split_payment=True,
    )


FULL_DETAILS = {"rate_codes": {4: "np I"}, "cash_accounting": True, "self_billing": True,
                "system_info": "einvoice"}


def test_fa3_is_lossless_field_by_field():
    original = _full()
    xml = render(original, **FULL_DETAILS)
    assert_valid(xml)

    back = parse_invoice(xml)

    assert dataclasses.asdict(back) == dataclasses.asdict(original)


def test_the_details_come_back_and_render_the_same_bytes():
    """Rilegge, riemette: stessi byte. È la prova che lettore e renderer
    dicono la stessa cosa di ogni campo, compresi quelli di KsefDetails."""
    xml = render(_full(), **FULL_DETAILS)
    details = read_ksef_details(xml)

    assert details == KsefDetails(created_at=CREATED, **FULL_DETAILS)
    assert build_ksef_xml(parse_ksef_xml(xml), details=details) == xml


@pytest.mark.parametrize("case", sorted(CASES))
def test_every_case_of_the_matrix_rerenders_to_the_same_bytes(case):
    build, extra = CASES[case]
    xml = render(build(), **extra)
    assert build_ksef_xml(parse_invoice(xml), details=read_ksef_details(xml)) == xml


def test_a_credit_note_comes_back_positive_with_its_reference_and_ksef_number():
    number = "5265877635-20250826-0100001AF629-AF"
    note = _credit_note()
    xml = render(note, ksef_numbers={"FV/2026/12/001": number}, correction_reason="zwrot",
                 correction_type=2)

    back = parse_invoice(xml)
    details = read_ksef_details(xml)

    assert back.document_type is DocumentType.CREDIT_NOTE
    assert back.total_document() == note.total_document() > 0
    assert back.references == note.references
    assert details.ksef_numbers == {"FV/2026/12/001": number}
    assert (details.correction_reason, details.correction_type) == ("zwrot", 2)
    assert compare_declared_totals(xml)["difference"] == 0


def test_a_positive_correction_comes_back_as_a_debit_note():
    xml = render(dataclasses.replace(_credit_note(), document_type=DocumentType.DEBIT_NOTE))
    assert parse_invoice(xml).document_type is DocumentType.DEBIT_NOTE


def test_an_advance_invoice_comes_back_with_its_order():
    build, extra = CASES["acconto (ZAL) con l'ordine"]
    xml = render(build(), **extra)
    back = parse_invoice(xml)
    order = read_ksef_details(xml).order_lines

    assert back.document_type is DocumentType.ADVANCE
    assert [(ln.description, ln.unit_price, ln.vat_rate) for ln in order] == [
        (ln.description, ln.unit_price, ln.vat_rate) for ln in extra["order_lines"]]


def test_detection_and_the_batch_reader_know_fa3():
    xml = render(invoice())
    assert detect_standard(xml) == "ksef"
    assert len(parse_invoices(xml)) == 1


# ── le perdite dichiarate in docs/PARSING.md, una per una ──────────────────


def test_declared_losses_of_fa3():
    inv = invoice(
        buyer=Party(first_name="Anna", last_name="Nowak", country_code="PL",
                    address=Address("ul. Biała 52a", "11-111", "Poznań", province="WP",
                                    country="PL")),
        lines=[LineItem("Wino", 2, Decimal("80"), 23,
                        discounts=[AllowanceCharge(Decimal("4")), AllowanceCharge(Decimal("6"))]),
               LineItem("Złom", 1, Decimal("10"), 0, nature=VatNature.REVERSE_CHARGE_GOLD)],
        allowances_charges=[AllowanceCharge(Decimal("5"), vat_rate=Decimal("23"))],
        payments=[Payment(PaymentMeans.BANK_TRANSFER, amount=Decimal("100"),
                          due_date=date(2026, 12, 20))],
        references=[DocumentReference("ddt", "WZ/1", date(2026, 12, 1))],
    )
    xml = render(inv)
    assert_valid(xml)
    back = parse_invoice(xml)

    assert back.buyer.name == "Anna Nowak" and back.buyer.first_name is None
    assert back.buyer.address.province is None
    assert [d.amount for d in back.lines[0].discounts] == [Decimal("10.00")]
    assert back.lines[1].nature is VatNature.REVERSE_CHARGE_OTHER       # «oo» non dice quale N6
    assert back.allowances_charges == [] and back.lines[2].unit_price == Decimal("-5")
    assert back.payments[0].amount is None
    assert back.references == [DocumentReference("ddt", "WZ/1")]
    # …e i soldi non si spostano.
    assert back.total_document() == inv.total_document()
    assert back.tax_total() == inv.tax_total()


# ── i file del Ministero ───────────────────────────────────────────────────


@pytest.mark.parametrize("name", sorted(p.name for p in SAMPLES.glob("FA_3_*.xml")))
def test_the_ministrys_samples_are_valid_and_readable(name):
    xml = (SAMPLES / name).read_bytes()
    assert_valid(xml)
    invoice_read = parse_invoice(xml)
    assert invoice_read.seller.vat_number and invoice_read.lines


@pytest.mark.parametrize(("name", "kind", "total"), [
    ("FA_3_Przyklad_2.xml", DocumentType.CREDIT_NOTE, Decimal("200.00")),   # stan przed / po
    ("FA_3_Przyklad_3.xml", DocumentType.CREDIT_NOTE, Decimal("200.00")),   # per differenza
    ("FA_3_Przyklad_10.xml", DocumentType.ADVANCE, Decimal("20000.00")),
    ("FA_3_Przyklad_15.xml", DocumentType.SIMPLIFIED_INVOICE, Decimal("450.00")),
    ("FA_3_Przyklad_20.xml", DocumentType.INVOICE, Decimal("16678.80")),
    ("FA_3_Przyklad_22.xml", DocumentType.INVOICE, Decimal("4000.00")),
])
def test_the_ministrys_samples_add_up_from_their_lines(name, kind, total):
    xml = (SAMPLES / name).read_bytes()
    read = parse_invoice(xml)
    assert read.document_type is kind
    assert read.total_document() == total
    assert compare_declared_totals(xml)["difference"] == 0


def test_totals_are_recomputed_not_believed():
    """Esempio 1: P_15 = 2051, le righe fanno 2050,99. Il pacchetto non
    adotta il totale dichiarato: lo mette accanto al suo."""
    xml = (SAMPLES / "FA_3_Przyklad_1.xml").read_bytes()
    result = compare_declared_totals(xml)
    assert result["declared"] == Decimal("2051")
    assert result["computed"] == Decimal("2050.99")
    assert result["difference"] == Decimal("0.01")


def test_a_wdt_sample_reads_as_intra_community_supply_to_an_eu_buyer():
    read = parse_invoice((SAMPLES / "FA_3_Przyklad_22.xml").read_bytes())
    assert read.buyer.country_code == "DE" and read.buyer.vat_number == "999999999"
    assert read.lines[0].nature is VatNature.NOT_TAXABLE
