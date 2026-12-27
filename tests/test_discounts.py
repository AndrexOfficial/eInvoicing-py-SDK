"""Lo sconto di riga in percentuale: «50+10», e che cosa ne arriva nel file.

Un distributore ragiona in percentuali e il modello tiene un importo. Le prove
che contano:

* l'importo è uno solo, arrotondato una volta per riga;
* la percentuale arriva a chi legge (PDF, FatturaPA, UBL, CII, JSON) **solo se
  porta a quell'importo**: SdI ricalcola la riga (00423), e le specifiche non
  dicono quale dei due campi conta quando ci sono tutti e due;
* nessuna conversione la perde: DDT, fattura differita, nota di credito parziale,
  integrazione in valuta.

Le regole EN 16931 e Peppol citate qui sono state eseguite il 25/12/2026, con i
file ufficiali (Peppol 2026.11, Factur-X), su documenti come questi.
"""
from __future__ import annotations

from datetime import date
from decimal import ROUND_HALF_UP, Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st
from lxml import etree

from einvoice import (
    Address,
    AllowanceCharge,
    DeliveryLine,
    DeliveryNote,
    DocumentReference,
    DocumentType,
    Invoice,
    LineItem,
    Party,
    TransportDetails,
    build_cii_xml,
    build_fattura_xml,
    build_ubl_xml,
    credit_note_for,
    deferred_invoice,
    document_from_json,
    document_pdf,
    document_to_json,
    integration_for,
    parse_invoice,
    percent_discounts,
)
from einvoice.errors import ValidationError
from einvoice.formats import FACTURX_PROFILES
from test_fatturapa_spec110 import BOTH, assert_valid
from test_pdf_branding import _pages

D = Decimal
SELLER = Party(name="Ricambi Dimostrativi S.r.l.", vat_number="07643520567",
               address=Address("Via dell'Industria 12", "24126", "Bergamo", "BG"))
BUYER = Party(name="Officina Alfa S.n.c.", vat_number="09876543217", sdi_code="ABCDEFG",
              address=Address("Via Borgo Palazzo 88", "24125", "Bergamo", "BG"))
DAY = date(2027, 1, 11)


def _line(price="214.00", quantity="3", *percentages, **kw) -> LineItem:
    kw.setdefault("discounts", percent_discounts(price, quantity, *percentages))
    return LineItem("Kit distribuzione", D(quantity), D(price), D(22), "PZ", **kw)


def _invoice(*lines: LineItem, **kw) -> Invoice:
    return Invoice(number="FT-1/2027", date=DAY, seller=SELLER, buyer=BUYER, lines=list(lines), **kw)


def _amounts(line) -> list[str]:
    return [str(d.amount) for d in line.discounts]


def _percentages(line) -> list[str | None]:
    return [None if d.percent is None else f"{d.percent.normalize():f}" for d in line.discounts]


# ── dagli sconti di listino agli euro ──────────────────────────────────────


def test_percentages_follow_one_another():
    """«50+10» lascia il 45% del prezzo, non il 40%."""
    line = _line("214.00", "3", 50, "10")
    assert _amounts(line) == ["321.00", "32.10"]
    assert line.total == D("288.90")
    assert _percentages(line) == ["50", "10"]


@pytest.mark.parametrize("price, quantity, percentages, total", [
    ("8.905", "4.5", ("12.5",), "35.06"),          # 40,0725 − 12,5% = 35,0634
    ("80.00", "2", ("5",), "152.00"),
    ("0.35", "3", ("50",), "0.53"),                # 0,525: il mezzo centesimo sale
    ("19.99", "7", ("33.333",), "93.29"),
    ("10.00", "1", ("100",), "0.00"),
    ("-8.905", "4.5", ("12.5",), "-35.06"),        # un reso, con il segno sul prezzo
    ("8.905", "-4.5", ("12.5",), "-35.06"),        # o sulla quantità
])
def test_the_line_is_rounded_once(price, quantity, percentages, total):
    assert _line(price, quantity, *percentages).total == D(total)


_PERCENT = st.decimals(min_value="0.01", max_value="99.99", places=2)


@given(price=st.decimals(min_value="0.001", max_value="99999", places=3),
       quantity=st.decimals(min_value="-999", max_value="999", places=3).filter(lambda q: q != 0),
       percentages=st.lists(_PERCENT, max_size=4))
def test_the_total_is_the_net_price_rounded_whatever_the_discounts(price, quantity, percentages):
    net = price * quantity
    for percent in percentages:
        net *= 1 - percent / 100
    line = _line(str(price), str(quantity), *percentages)
    assert line.total == net.quantize(D("0.01"), ROUND_HALF_UP)
    # E ogni percentuale è riconosciuta come quella del suo importo.
    assert line.discount_percentages() == [d.percent for d in line.discounts]


def test_an_empty_column_of_the_price_list_is_skipped():
    assert percent_discounts("10", 1, 0, "0.00") == []
    assert [d.percent for d in percent_discounts("10", 1, 20, 0, 5)] == [D(20), D(5)]


@pytest.mark.parametrize("wrong", ["-5", "100.01", "abc"])
def test_a_percentage_out_of_range_is_refused(wrong):
    with pytest.raises(ValidationError):
        percent_discounts("10.00", 1, wrong)


def test_the_reason_is_for_the_words_not_for_the_figure():
    assert [d.reason for d in percent_discounts("10.00", 1, 5, reason="Promo")] == ["Promo"]
    assert [d.reason for d in percent_discounts("10.00", 1, 5)] == [None]


# ── una percentuale che non porta all'importo ──────────────────────────────


def test_a_percentage_that_does_not_give_the_amount_is_not_used():
    line = _line(discounts=[AllowanceCharge(D("8.00"), percent=D(5)),        # 5% è 32,10
                            AllowanceCharge(D("63.40"), percent=D(10))])     # il 10% di 634,00
    assert line.discount_percentages() == [None, D(10)]


def test_a_cent_is_not_a_disagreement():
    assert _line("10.05", "1", discounts=[AllowanceCharge(D("0.51"), percent=D(5))]
                 ).discount_percentages() == [D(5)]
    assert _line("10.05", "1", discounts=[AllowanceCharge(D("0.52"), percent=D(5))]
                 ).discount_percentages() == [None]


def test_check_says_that_percentage_and_amount_disagree():
    wrong = _invoice(_line(), _line(discounts=[AllowanceCharge(D("8.00"), percent=D(5))]))
    finding, = [a for a in wrong.check() if a.code == "discount_percent"]
    assert finding.message.startswith("Riga 2: ") and "8.00" in finding.message
    assert not [a for a in _invoice(_line("214.00", "3", 50, 10)).check()
                if a.code == "discount_percent"]


def test_a_ddt_line_without_a_price_has_nothing_to_compare():
    line = DeliveryLine("Kit", D(1), discounts=[AllowanceCharge(D(1), percent=D(5))])
    assert line.discount_percentages() == [None]


# ── FatturaPA ──────────────────────────────────────────────────────────────


def _written(xml: bytes) -> list[dict[str, str]]:
    return [{etree.QName(e).localname: e.text for e in block}
            for block in etree.fromstring(xml).iter("ScontoMaggiorazione")]


def _by_percentage(xml: bytes) -> list[tuple[Decimal, Decimal]]:
    """``(atteso, scritto)`` di ogni riga, per chi legge le percentuali e non gli importi."""
    out = []
    for line in etree.fromstring(xml).iter("DettaglioLinee"):
        unit = D(line.findtext("PrezzoUnitario"))
        for block in line.iter("ScontoMaggiorazione"):
            percent = block.findtext("Percentuale")
            step = unit * D(percent) / 100 if percent else D(block.findtext("Importo"))
            unit += step if block.findtext("Tipo") == "MG" else -step
        out.append((unit * D(line.findtext("Quantita")), D(line.findtext("PrezzoTotale"))))
    return out


@pytest.mark.parametrize("schema", BOTH)
def test_the_percentage_is_written_beside_the_amount(schema):
    xml = build_fattura_xml(_invoice(_line("214.00", "3", 50, 10)), schema=schema)
    assert_valid(xml, schema)
    assert _written(xml) == [
        {"Tipo": "SC", "Percentuale": "50.00", "Importo": "107.00"},
        {"Tipo": "SC", "Percentuale": "10.00", "Importo": "10.70"}]
    assert [list(b) for b in map(dict.keys, _written(xml))] == [["Tipo", "Percentuale", "Importo"]] * 2


@given(price=st.decimals(min_value="0.01", max_value="9999", places=3),
       quantity=st.decimals(min_value="0.001", max_value="999", places=3),
       percentages=st.lists(_PERCENT, min_size=1, max_size=4))
def test_the_line_adds_up_whichever_field_is_read(price, quantity, percentages):
    """00423 è entro il centesimo sia sugli importi sia sulle percentuali."""
    xml = build_fattura_xml(_invoice(_line(str(price), str(quantity), *percentages)))
    for expected, written in _by_percentage(xml):
        assert abs(expected - written) < D("0.01")


@pytest.mark.parametrize("discounts, why", [
    ([AllowanceCharge(D("8.00"), percent=D(5))], "non è l'importo"),
    ([AllowanceCharge(D("8.00"))], "nessuno l'ha detta"),
    (percent_discounts("214.00", 3, "33.333"), "RateType ha due decimali"),
    ([AllowanceCharge(D("-32.10"), percent=D(-5))], "RateType non ha segno"),
    ([AllowanceCharge(D("963.00"), is_charge=True, percent=D(150))], "RateType arriva a 100"),
])
def test_otherwise_the_amount_goes_alone(discounts, why):
    xml = build_fattura_xml(_invoice(_line(discounts=discounts)))
    assert [sorted(block) for block in _written(xml)] == [["Importo", "Tipo"]], why


def test_a_line_that_drifts_with_the_percentages_keeps_the_amounts():
    """«50+10+5» su 1,13 arrotondato a ogni passaggio, come fa chi non usa
    ``percent_discounts``: ogni sconto è giusto al centesimo e la riga vale 0,47,
    ma le percentuali portano a 0,4831. Chi leggesse quelle la scarterebbe."""
    amounts, left = [], D("1.13")
    for percent in (50, 10, 5):
        cut = (left * percent / 100).quantize(D("0.01"), ROUND_HALF_UP)
        amounts.append(AllowanceCharge(cut, percent=D(percent)))
        left -= cut
    line = _line("1.13", "1", discounts=amounts)
    assert (line.total, line.discount_percentages()) == (D("0.47"), [D(50), D(10), D(5)])
    assert [sorted(b) for b in _written(build_fattura_xml(_invoice(line)))] == [["Importo", "Tipo"]] * 3
    assert _line("1.13", "1", 50, 10, 5).total == D("0.48")


def test_a_surcharge_has_its_percentage_too():
    line = _line("100.00", "2", discounts=[AllowanceCharge(D("20.00"), is_charge=True, percent=D(10))])
    assert _written(build_fattura_xml(_invoice(line))) == [
        {"Tipo": "MG", "Percentuale": "10.00", "Importo": "10.00"}]


# ── e ritorno ──────────────────────────────────────────────────────────────

BUILDERS = [pytest.param(build_fattura_xml, id="FatturaPA"), pytest.param(build_ubl_xml, id="UBL"),
            pytest.param(build_cii_xml, id="CII")]


@pytest.mark.parametrize("build", BUILDERS)
def test_the_percentage_comes_back(build):
    invoice = _invoice(_line("214.00", "3", 50, 10), _line("8.905", "4.5", "12.5"), _line("5", "1"))
    read = parse_invoice(build(invoice))
    assert [line.discounts for line in read.lines] == [line.discounts for line in invoice.lines]
    assert build(read) == build(invoice)


def test_a_discount_received_with_the_percentage_alone():
    xml = build_fattura_xml(_invoice(_line("214.00", "3", 50, 10)))
    bare = xml.replace(b"<Importo>107.00</Importo>", b"").replace(b"<Importo>10.70</Importo>", b"")
    assert bare.count(b"<Importo>") == 0
    line, = parse_invoice(bare).lines
    assert (_amounts(line), _percentages(line)) == (["321.00", "32.10"], ["50", "10"])


@pytest.mark.parametrize("build, old, new", [
    # Il 10% del fornitore è sul prezzo di listino, non su quello già scontato.
    (build_fattura_xml, b"<Importo>10.70</Importo>", b"<Importo>21.40</Importo>"),
    # La percentuale scritta come fattore: 0,10 per dire 10%.
    (build_ubl_xml, b">10</cbc:MultiplierFactorNumeric>", b">0.10</cbc:MultiplierFactorNumeric>"),
    (build_cii_xml, b">10</ram:CalculationPercent>", b">0.10</ram:CalculationPercent>"),
])
def test_a_received_percentage_that_is_not_the_amount_is_dropped(build, old, new):
    xml = build(_invoice(_line("214.00", "3", 50, 10)))
    assert xml.count(old) == 1
    read = parse_invoice(xml.replace(old, new))
    assert _percentages(read.lines[0]) == ["50", None]
    # Il documento di un altro non diventa un errore da segnalare.
    assert not [a for a in read.check() if a.code == "discount_percent"]


# ── EN 16931 ───────────────────────────────────────────────────────────────


def _blocks(xml: bytes, name: str) -> list[dict[str, str]]:
    return [{etree.QName(e).localname: (e.text or "").strip() for e in block}
            for block in etree.fromstring(xml).iter("{*}" + name)]


def test_ubl_writes_the_percentage_with_its_base():
    """BT-137 e BT-138, tutti e due o nessuno (Peppol R041 e R042)."""
    first, second = _blocks(build_ubl_xml(_invoice(_line("214.00", "3", 50, 10))), "AllowanceCharge")
    assert list(first) == ["ChargeIndicator", "AllowanceChargeReasonCode", "MultiplierFactorNumeric",
                           "Amount", "BaseAmount"]
    assert (first["MultiplierFactorNumeric"], first["BaseAmount"], first["Amount"]) == \
        ("50", "642.00", "321.00")
    assert (second["MultiplierFactorNumeric"], second["BaseAmount"], second["Amount"]) == \
        ("10", "321.00", "32.10")


def test_cii_writes_the_percentage_with_its_base():
    xml = build_cii_xml(_invoice(_line("214.00", "3", 50, 10)))
    first, second = _blocks(xml, "SpecifiedTradeAllowanceCharge")
    # Senza CategoryTradeTax: le regole di Factur-X la danno come non usata qui.
    assert list(first) == ["ChargeIndicator", "CalculationPercent", "BasisAmount", "ActualAmount",
                           "ReasonCode"]
    assert (second["CalculationPercent"], second["BasisAmount"], second["ActualAmount"]) == \
        ("10", "321.00", "32.10")
    basic = build_cii_xml(_invoice(_line("214.00", "3", 50, 10)), guideline=FACTURX_PROFILES["basic"])
    assert [list(b) for b in _blocks(basic, "SpecifiedTradeAllowanceCharge")] == \
        [["ChargeIndicator", "ActualAmount", "ReasonCode"]] * 2


@given(price=st.decimals(min_value="0.01", max_value="99999", places=3),
       quantity=st.decimals(min_value="0.001", max_value="999", places=3),
       percentages=st.lists(st.decimals(min_value="0.001", max_value="100", places=3),
                            min_size=1, max_size=4))
def test_peppol_r040_holds(price, quantity, percentages):
    """L'importo è la percentuale della base, entro due centesimi."""
    invoice = _invoice(_line(str(price), str(quantity), *percentages))
    for block in _blocks(build_ubl_xml(invoice), "AllowanceCharge"):
        expected = D(block["BaseAmount"]) * D(block["MultiplierFactorNumeric"]) / 100
        assert abs(D(block["Amount"]) - expected) <= D("0.02")


@pytest.mark.parametrize("build, name, code", [
    (build_ubl_xml, "AllowanceCharge", "AllowanceChargeReasonCode"),
    (build_cii_xml, "SpecifiedTradeAllowanceCharge", "ReasonCode")])
def test_a_discount_without_a_reason_says_what_it_is(build, name, code):
    """BR-42 e BR-44 sulla riga, BR-33 e BR-38 sul documento: un testo o un codice.

    Fino alla 0.12.1 non c'era né l'uno né l'altro, e il file era respinto.
    """
    xml = build(_invoice(
        _line(discounts=[AllowanceCharge(D(8)), AllowanceCharge(D(2), is_charge=True),
                         AllowanceCharge(D(1), reason="Promo")]),
        allowances_charges=[AllowanceCharge(D(5)), AllowanceCharge(D(3), is_charge=True)]))
    codes = sorted(str(block.get(code)) for block in _blocks(xml, name))
    assert codes == ["95", "95", "None", "ZZZ", "ZZZ"]
    read = parse_invoice(xml)
    assert [d.reason for d in read.lines[0].discounts] == [None, None, "Promo"]
    assert [a.reason for a in read.allowances_charges] == [None, None]
    assert read.stamp_duty is None                      # 95 da solo non è il segno del bollo


# ── la data della fattura stornata ─────────────────────────────────────────


def test_a_cii_credit_note_dates_its_invoice_as_the_schema_wants():
    """``FormattedIssueDateTime`` è un tipo ``qdt:``: con ``udt:`` lo schema la rifiuta."""
    note = _invoice(_line(), document_type=DocumentType.CREDIT_NOTE,
                    references=[DocumentReference("invoice", "FT-9/2026", date(2026, 12, 1))])
    xml = build_cii_xml(note)
    stamp, = etree.fromstring(xml).iter("{*}FormattedIssueDateTime")
    assert etree.QName(stamp[0]).namespace == \
        "urn:un:unece:uncefact:data:standard:QualifiedDataType:100"
    assert parse_invoice(xml).references == note.references
    # Anche una scritta con la 0.12.1 conserva la sua data.
    old = xml.replace(b"qdt:DateTimeString", b"udt:DateTimeString")
    assert old != xml and parse_invoice(old).references == note.references


# ── le conversioni ─────────────────────────────────────────────────────────


def _ddt() -> DeliveryNote:
    return DeliveryNote("1050", date(2026, 12, 10), SELLER, BUYER, [DeliveryLine(
        "Kit distribuzione", D(3), "PZ", "KD-104", unit_price=D("214.00"), vat_rate=D(22),
        discounts=percent_discounts("214.00", 3, 50, 10))], TransportDetails())


def test_the_percentages_travel_from_the_ddt_to_the_partial_credit_note():
    invoice = deferred_invoice([_ddt()], number="FT-1/2027", date=DAY)
    assert _percentages(invoice.lines[0]) == ["50", "10"]
    note = credit_note_for(invoice, number="NC-1/2027", date=DAY, lines={0: 1})
    assert (_amounts(note.lines[0]), _percentages(note.lines[0])) == (["107.00", "10.70"], ["50", "10"])
    assert [block.get("Percentuale") for block in _written(build_fattura_xml(note))] == ["50.00", "10.00"]


def test_an_integration_in_another_currency_keeps_them():
    supplier = Party(name="Teile GmbH", vat_number="123456788", country_code="DE",
                     address=Address("Musterstr. 5", "10115", "Berlin", None, "DE"))
    received = Invoice(number="D-1", date=DAY, seller=supplier, buyer=BUYER, currency="USD",
                       lines=[LineItem("Kit", D(3), D("214.00"), D(0), "PZ",
                                       discounts=percent_discounts("214.00", 3, 50, 10))])
    mine = integration_for(received, "TD18", number="INT-1", received_on=DAY, vat_rate=D(22),
                           exchange_rate=D("0.9"))
    assert _percentages(mine.lines[0]) == ["50", "10"]
    assert mine.lines[0].discount_percentages() == [D(50), D(10)]


def test_json_carries_it():
    invoice = _invoice(_line("8.905", "4.5", "12.5"))
    text = document_to_json(invoice)
    assert '"percent": "12.5"' in text
    assert document_from_json(text) == invoice
    assert "percent" not in document_to_json(_invoice(_line(discounts=[AllowanceCharge(D(1))])))


# ── il PDF ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("discount, printed", [
    (AllowanceCharge(D("80.25"), percent=D("12.5")), "— Sconto 12.5%"),
    (AllowanceCharge(D("80.25"), percent=D("12.5"), reason="Listino B"), "— Sconto 12.5% Listino B"),
    (AllowanceCharge(D("80.25"), percent=D("12.5"), reason="12,5% fedeltà"), "— Sconto 12,5% fedeltà"),
    (AllowanceCharge(D("8.00"), percent=D("12.5")), "— Sconto"),
    (AllowanceCharge(D("80.25"), is_charge=True, percent=D("12.5")), "— Maggiorazione 12.5%"),
])
def test_the_pdf_prints_the_percentage_the_line_bears_out(discount, printed):
    page, = _pages(document_pdf(_invoice(_line(discounts=[discount]))))
    assert printed in [t.text for t in page.texts]


def test_the_distributor_prints_its_cascade():
    page, = _pages(document_pdf(_ddt()))
    rows = [t.text for t in page.texts if t.text.startswith("— ")]
    assert rows == ["— Sconto 50%", "— Sconto 10%"]
