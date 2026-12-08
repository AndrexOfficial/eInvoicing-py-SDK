"""Prove a proprietà: documenti generati a caso contro le invarianti dei soldi.

Una prova a esempi controlla i casi a cui chi l'ha scritta ha pensato; queste
generano centinaia di fatture con quantità frazionarie, prezzi a sei decimali,
sconti, più aliquote, e controllano ciò che deve valere per TUTTE:

* ogni FatturaPA prodotta passa l'XSD ufficiale, dichiara i totali che le sue
  righe producono e, riletta e riemessa, torna identica byte per byte;
* UBL e CII riletti danno gli stessi totali (qui si è visto che una quantità
  di 2,353 kg usciva 2,35 in UBL);
* le note di credito per importo non superano mai la fattura, e la nota «del
  resto» la chiude al centesimo;
* acconti e saldo ridanno il preventivo al centesimo, anche quando gli acconti
  lo coprono tutto (qui una volta su cinque il saldo veniva rifiutato);
* il conto diviso somma al conto;
* un documento ricevuto e rovinato a caso produce ``ValidationError``, mai un
  ``ValueError`` o un ``InvalidOperation`` (qui il ``TipoDocumento`` sconosciuto
  e gli importi di quaranta cifre facevano esplodere i lettori).

Le prove sono deterministiche (``derandomize``): la CI rifà sempre gli stessi
esempi, e un rosso si riproduce in locale.
"""
from __future__ import annotations

import contextlib
import dataclasses
import random
from datetime import date
from decimal import Decimal
from xml.etree import ElementTree as ET

import pytest

hypothesis = pytest.importorskip("hypothesis")
from hypothesis import HealthCheck, assume, given, settings
from hypothesis import strategies as st

from einvoice import (
    Address,
    AllowanceCharge,
    Invoice,
    LineItem,
    Party,
    Quote,
    VatNature,
    WithholdingTax,
    build_fattura_xml,
    compare_declared_totals,
    parse_invoice,
    parse_invoices,
)
from einvoice.bills import split_bill
from einvoice.commerce import advance_invoice, balance_invoice
from einvoice.documents import credit_balance, credit_note_for
from einvoice.errors import ValidationError
from einvoice.formats import get_renderer
from einvoice.mock.rules import check_en16931, read_en16931
from einvoice.mock.sdi import check_sdi_file
from einvoice.notifications import parse_sdi_receipt
from einvoice.receipt import CommercialDocument

PROPERTY = settings(max_examples=60, deadline=None, derandomize=True, database=None,
                    suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large])

SELLER = Party(name="Studio Mario", vat_number="01234567897",
               address=Address("Via Roma 1", "20100", "Milano", "MI"))
BUYER = Party(name="ACME Srl", vat_number="09876543217", sdi_code="ABCDEF1",
              address=Address("Via Verdi 9", "00100", "Roma", "RM"))
CENT = Decimal("0.01")


def _decimal(low: int, high: int, places: int) -> st.SearchStrategy[Decimal]:
    return st.integers(low * 10**places, high * 10**places).map(lambda n: Decimal(n).scaleb(-places))


RATES = st.sampled_from([(Decimal("22"), None), (Decimal("10"), None), (Decimal("4"), None),
                         (Decimal("5"), None), (Decimal("0"), VatNature.NOT_SUBJECT),
                         (Decimal("0"), VatNature.EXEMPT)])


@st.composite
def lines(draw, *, discounts: bool = True) -> LineItem:
    rate, nature = draw(RATES)
    quantity = draw(st.integers(0, 3).flatmap(lambda p: _decimal(1, 50, p)))
    price = draw(st.integers(0, 6).flatmap(lambda p: _decimal(0, 2000, p)))
    line_discounts = []
    gross = quantity * price
    if discounts and gross > Decimal("0.02") and draw(st.booleans()):
        line_discounts.append(AllowanceCharge(draw(
            st.decimals(min_value=CENT, max_value=gross.quantize(CENT) - CENT, places=2))))
    return LineItem(draw(st.sampled_from(["Pizza margherita", "Coperto", "Vino rosso", "Consulenza"])),
                    quantity, price, rate, nature=nature, discounts=line_discounts)


@st.composite
def invoices(draw) -> Invoice:
    invoice = Invoice(number=f"{draw(st.integers(1, 999))}/2026", date=date(2026, 11, 5),
                      seller=SELLER, buyer=BUYER, lines=draw(st.lists(lines(), min_size=1, max_size=5)))
    if draw(st.booleans()):
        rate = draw(st.sampled_from(sorted({ln.vat_rate for ln in invoice.lines})))
        room = sum((ln.total for ln in invoice.lines if ln.vat_rate == rate), Decimal("0"))
        if room > Decimal("0.02"):
            invoice.allowances_charges = [AllowanceCharge(
                draw(st.decimals(min_value=CENT, max_value=room - CENT, places=2)),
                vat_rate=rate, is_charge=draw(st.booleans()))]
    if draw(st.booleans()):
        invoice.stamp_duty = Decimal("2.00")
    if draw(st.booleans()) and invoice.taxable_total() > 1:
        invoice.withholdings = [WithholdingTax(amount=q20(invoice.taxable_total()), rate=Decimal("20"))]
    return invoice


def q20(base: Decimal) -> Decimal:
    return (base * Decimal("0.20")).quantize(CENT)


# ── FatturaPA ──────────────────────────────────────────────────────────────


@PROPERTY
@given(invoices())
def test_every_fatturapa_is_valid_adds_up_and_comes_back_identical(invoice):
    etree = pytest.importorskip("lxml.etree")
    from test_fatturapa_schema import SCHEMA

    xml = build_fattura_xml(invoice, schema="1.2.3")
    assert SCHEMA.validate(etree.fromstring(xml)), SCHEMA.error_log
    assert compare_declared_totals(xml)["difference"] == 0
    again = parse_invoice(xml)
    assert build_fattura_xml(again, schema="1.2.3") == xml
    assert again.total_document() == invoice.total_document()
    # The bollo virtuale is in no total: the issuer pays it (until 0.12.0 it
    # was added here, and this property said so).
    assert invoice.total_document() == (invoice.taxable_total() + invoice.tax_total()
                                        + (invoice.rounding or 0))
    unstamped = build_fattura_xml(dataclasses.replace(invoice, stamp_duty=None), schema="1.2.3")
    assert compare_declared_totals(unstamped)["declared"] \
        == compare_declared_totals(xml)["declared"]
    assert (again.stamp_duty is None) == (invoice.stamp_duty is None)
    assert invoice.total_payable() == invoice.total_document() - invoice.withholding_total()


# ── UBL e CII ──────────────────────────────────────────────────────────────


@PROPERTY
@given(invoices(), st.sampled_from(["ubl", "cii"]))
def test_ubl_and_cii_read_back_to_the_same_money(invoice, standard):
    xml = get_renderer(standard).render(invoice).content
    again = parse_invoice(xml)
    assert compare_declared_totals(xml)["difference"] == 0
    assert again.tax_total() == invoice.tax_total()
    assert again.total_document() == invoice.total_document()
    assert [ln.quantity for ln in again.lines] == [ln.quantity for ln in invoice.lines]
    # The bollo comes back from its CIUS-IT mark and is no allowance or charge.
    assert again.stamp_duty == invoice.stamp_duty
    assert len(again.allowances_charges) == len(invoice.allowances_charges)
    # Every Natura comes back as it was (the AgID «Natura» item attribute), and
    # the file passes the EN 16931 rules the mock knows: one breakdown per
    # category, no "O" for an Italian seller (until 0.12.1, BR-E-08 and BR-O-08).
    assert [ln.nature for ln in again.lines] == [ln.nature for ln in invoice.lines]
    findings = [f.code for f in check_en16931(read_en16931(xml)) if f.code != "BR-CO-25"]
    assert findings == []


def test_a_quantity_keeps_every_decimal_in_ubl_and_cii():
    """2,353 kg uscivano 2,35 in UBL: riga incoerente e totale riletto diverso."""
    invoice = Invoice(number="1/2026", date=date(2026, 11, 5), seller=SELLER, buyer=BUYER,
                      lines=[LineItem("Parmigiano", Decimal("2.353"), Decimal("256.60026"), Decimal("4"),
                                      unit_of_measure="KGM", discounts=[AllowanceCharge(Decimal("21.99"))]),
                             LineItem("Olio", Decimal("1.23456"), Decimal("10"), Decimal("4"))])
    for standard in ("ubl", "cii"):
        xml = get_renderer(standard).render(invoice).content
        assert parse_invoice(xml).total_document() == invoice.total_document() == Decimal("617.91")
    ubl = get_renderer("ubl").render(invoice).content
    assert b'<cbc:InvoicedQuantity unitCode="KGM">2.353</cbc:InvoicedQuantity>' in ubl
    cii = get_renderer("cii").render(invoice).content
    assert b">1.23456</ram:BilledQuantity>" in cii and b">2.3530</ram:BilledQuantity>" in cii


# ── note di credito ────────────────────────────────────────────────────────


@PROPERTY
@given(st.lists(lines(discounts=False), min_size=1, max_size=4), st.lists(st.integers(1, 95), max_size=4))
def test_credit_notes_never_pass_the_invoice_and_the_rest_closes_it(items, percents):
    invoice = Invoice(number="1/2026", date=date(2026, 11, 5), seller=SELLER, buyer=BUYER, lines=items)
    total = invoice.total_document()
    notes: list[Invoice] = []
    for index, percent in enumerate(percents):
        amount = (total * percent / 100).quantize(CENT)
        left = total - sum((n.total_document() for n in notes), Decimal("0"))
        if amount <= 0:
            continue
        if amount > left:
            with pytest.raises(ValidationError):
                credit_note_for(invoice, number=f"NC{index}", date=date(2026, 11, 6), amount=amount,
                                already_credited=notes)
            break
        note = credit_note_for(invoice, number=f"NC{index}", date=date(2026, 11, 6), amount=amount,
                               already_credited=notes)
        assert note.total_document() == amount
        notes.append(note)
    credited = sum((n.total_document() for n in notes), Decimal("0"))
    assert credited <= total
    if credited < total:
        rest = credit_note_for(invoice, number="NC99", date=date(2026, 11, 7), already_credited=notes)
        assert credited + rest.total_document() == total
        notes.append(rest)
    assert credit_balance(invoice, notes).total == 0


# ── acconti e saldo ────────────────────────────────────────────────────────


@PROPERTY
@given(st.lists(lines(discounts=False), min_size=2, max_size=4), st.sampled_from(["0.30", "0.50", "0.333"]),
       st.sampled_from(["0", "0", "0.01", "0.02"]))
def test_advances_and_balance_give_back_the_quote_to_the_cent(items, first_share, left_open):
    quote = Quote(number="P1", date=date(2026, 10, 1), seller=SELLER, buyer=BUYER, lines=items)
    total = quote.total_document()
    assume(total >= 1)
    first = advance_invoice(quote, number="A1", date=date(2026, 10, 2),
                            amount=(total * Decimal(first_share)).quantize(CENT))
    second = advance_invoice(quote, number="A2", date=date(2026, 10, 3),
                             amount=total - first.total_document() - Decimal(left_open))
    balance = balance_invoice(quote, [first, second], number="S1", date=date(2026, 11, 1))
    assert first.total_document() + second.total_document() + balance.total_document() == total
    xml = build_fattura_xml(balance, schema="1.2.3")
    assert compare_declared_totals(xml)["difference"] == 0


def test_a_quote_paid_in_full_by_two_advances_can_be_closed():
    """Acconti del 30% e del 70%: al 10% il primo e il secondo prendevano un
    centesimo più del preventivo, e il saldo veniva rifiutato («gli acconti
    superano…»). Succedeva a un preventivo pagato tutto in anticipo su cinque."""
    quote = Quote(number="P1", date=date(2026, 10, 1), seller=SELLER, buyer=BUYER, lines=[
        LineItem("Sala", Decimal("5"), Decimal("153.29"), Decimal("0"), nature=VatNature.NOT_SUBJECT),
        LineItem("Libri", Decimal("1"), Decimal("184.29"), Decimal("4")),
        LineItem("Cena", Decimal("3"), Decimal("356.05"), Decimal("10")),
        LineItem("Vini", Decimal("2"), Decimal("415.82"), Decimal("22"))])
    total = quote.total_document()
    first = advance_invoice(quote, number="A1", date=date(2026, 10, 2), amount=(total * Decimal("0.30")).quantize(CENT))
    second = advance_invoice(quote, number="A2", date=date(2026, 10, 3), amount=total - first.total_document())
    balance = balance_invoice(quote, [first, second], number="S1", date=date(2026, 11, 1))
    assert balance.total_document() == 0
    assert all(s.taxable >= 0 for s in balance.vat_summary())


def test_advances_beyond_the_quote_at_a_rate_are_still_refused():
    """La tolleranza è il centesimo d'arrotondamento per acconto, non di più."""
    quote = Quote(number="P1", date=date(2026, 10, 1), seller=SELLER, buyer=BUYER,
                  lines=[LineItem("Cena", Decimal("1"), Decimal("100"), Decimal("10"))])
    advance = advance_invoice(quote, number="A1", date=date(2026, 10, 2), amount=Decimal("110.00"))
    with pytest.raises(ValidationError, match="superano"):
        balance_invoice(quote, [advance, dataclasses.replace(advance, number="A2")],
                        number="S1", date=date(2026, 11, 1))


# ── conto diviso ───────────────────────────────────────────────────────────


@PROPERTY
@given(st.lists(lines(discounts=False), min_size=1, max_size=5), st.integers(1, 9))
def test_a_split_bill_adds_up_to_the_bill(items, parts):
    bill = CommercialDocument(number="1", date=date(2026, 11, 5), lines=items)
    split = split_bill(bill, parts)
    assert split.total == bill.total()
    assert len(split.shares) == parts


# ── documenti ricevuti rovinati ────────────────────────────────────────────

_JUNK = ["", " ", "abc", "-", "1e999", "NaN", "Infinity", "9" * 40, "2026-13-45", "0.0.0", "1,5",
         "-1", "1E+5", "x" * 300, "ZZ", "TD99"]


def _mutate(xml: bytes, rnd: random.Random) -> bytes:
    """Cambia, toglie o duplica a caso qualche elemento di un documento valido."""
    root = ET.fromstring(xml)
    parents = {child: parent for parent in root.iter() for child in parent}
    elements = list(root.iter())
    values = [el for el in elements if len(el) == 0 and el.text and el.text.strip()]
    for _ in range(rnd.randint(1, 4)):
        roll = rnd.random()
        if roll < 0.6:
            rnd.choice(values).text = rnd.choice(_JUNK)
            continue
        element = rnd.choice(elements)
        if roll < 0.85 and element in parents and element in list(parents[element]):
            parents[element].remove(element)
        elif element in parents:
            parents[element].append(ET.fromstring(ET.tostring(element)))
    return ET.tostring(root)


def _seeds() -> dict[str, bytes]:
    from test_fatturapa import _full

    invoice = _full()
    return {"fatturapa": build_fattura_xml(invoice), "ubl": get_renderer("ubl").render(invoice).content,
            "cii": get_renderer("cii").render(invoice).content}


SEEDS = _seeds()


@settings(max_examples=150, deadline=None, derandomize=True, database=None)
@given(st.sampled_from(sorted(SEEDS)), st.randoms(use_true_random=False))
def test_a_damaged_document_is_a_validation_error_and_nothing_else(standard, rnd):
    damaged = _mutate(SEEDS[standard], rnd)
    for read in (parse_invoice, parse_invoices, compare_declared_totals):
        with contextlib.suppress(ValidationError):
            read(damaged)


def _damaged(tag: str, value: str) -> bytes:
    xml = SEEDS["fatturapa"].decode()
    start = xml.index(f"<{tag}>") + len(tag) + 2
    return (xml[:start] + value + xml[xml.index(f"</{tag}>", start):]).encode()


@pytest.mark.parametrize("change", [
    ("TipoDocumento", "TD99"), ("Data", "2026-13-45"), ("Attachment", "!!non base64!!"),
    ("PrezzoUnitario", "9" * 40),
], ids=lambda c: c[0])
def test_the_readers_promise_validation_error(change):
    with pytest.raises(ValidationError):
        parse_invoice(_damaged(*change))



@settings(max_examples=60, deadline=None, derandomize=True, database=None)
@given(st.randoms(use_true_random=False))
def test_the_sdi_simulator_answers_with_codes_never_with_an_exception(rnd):
    check_sdi_file(_mutate(SEEDS["fatturapa"], rnd), filename="IT01234567897_00001.xml")


def test_absurd_numbers_are_a_code_of_the_simulator():
    xml = SEEDS["fatturapa"].replace(b"<PrezzoTotale>90.00</PrezzoTotale>", b"<PrezzoTotale>NaN</PrezzoTotale>", 1)
    xml = xml.replace(b"<ImportoTotaleDocumento>", b"<ImportoTotaleDocumento>1e999", 1)
    check_sdi_file(xml, filename="IT01234567897_00001.xml")


@settings(max_examples=60, deadline=None, derandomize=True, database=None)
@given(st.randoms(use_true_random=False))
def test_a_damaged_receipt_is_a_validation_error(rnd):
    import datetime as dt

    from einvoice.mock.sdi import build_receipt

    receipt = build_receipt("RC", flow="b2b", sdi_id="123", invoice_filename="IT01234567897_00001.xml",
                            content=SEEDS["fatturapa"], received_at=dt.datetime(2026, 12, 1, tzinfo=dt.UTC))
    with contextlib.suppress(ValidationError):
        parse_sdi_receipt(_mutate(receipt.content, rnd))


@settings(max_examples=80, deadline=None, derandomize=True, database=None)
@given(st.randoms(use_true_random=False))
def test_a_damaged_p7m_is_a_value_error_and_nothing_else(rnd):
    pytest.importorskip("cryptography")
    from einvoice.signer import extract_p7m

    blob = bytearray(_ENVELOPE())
    for _ in range(rnd.randint(1, 6)):
        blob[rnd.randrange(len(blob))] = rnd.randrange(256)
    with contextlib.suppress(ValueError):
        extract_p7m(bytes(blob[: rnd.randint(1, len(blob))]))


_CACHE: dict[str, bytes] = {}


def _ENVELOPE() -> bytes:
    if "p7m" not in _CACHE:
        from einvoice.signer import sign_cades
        from test_xades import _p12

        _CACHE["p7m"] = sign_cades(SEEDS["fatturapa"], _p12(), "pw")
    return _CACHE["p7m"]


# ── il riferimento normativo in UBL e CII ──────────────────────────────────


@pytest.mark.parametrize("standard", ["ubl", "cii"])
def test_ubl_and_cii_cite_the_law_in_force_on_the_document_date(standard):
    """FatturaPA citava già il testo unico dal 2027; UBL e CII continuavano a
    scrivere «Esente art. 10 DPR 633/72», una norma abrogata dal 1° gennaio."""
    def render(day: date) -> bytes:
        invoice = Invoice(number="1/2027", date=day, seller=SELLER, buyer=BUYER, lines=[
            LineItem("Corso", Decimal("1"), Decimal("100"), Decimal("0"), nature=VatNature.EXEMPT),
            LineItem("Corso bis", Decimal("1"), Decimal("50"), Decimal("0"), nature=VatNature.EXEMPT,
                     exemption_reason=VatNature.EXEMPT.default_exemption_reason)])
        return get_renderer(standard).render(invoice).content

    assert b"DPR 633/72" in render(date(2026, 12, 31))
    later = render(date(2027, 1, 5))
    assert b"DPR 633/72" not in later and b"Esente art. 37 D.Lgs. 10/2026" in later

    own = Invoice(number="1/2027", date=date(2027, 1, 5), seller=SELLER, buyer=BUYER, lines=[
        LineItem("Corso", Decimal("1"), Decimal("100"), Decimal("0"), nature=VatNature.EXEMPT,
                 exemption_reason="Esente art. 10 n. 20 come da nostra lettera")])
    assert b"come da nostra lettera" in get_renderer(standard).render(own).content
