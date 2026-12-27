"""Più codici sulla stessa riga: interno, del produttore, EAN, originale.

Un distributore di ricambi vende un articolo che ha un codice suo, uno del
produttore, uno del costruttore dell'auto e un EAN; FatturaPA li ammette tutti
(``CodiceArticolo`` è 0..N) e il pacchetto ne portava uno. Le prove che contano:

* ogni codice esce nel posto che il formato gli dà, e torna indietro uguale;
* **nessuna conversione ne perde uno per strada**: la riga con ogni campo
  compilato passa da tutte le funzioni che copiano righe, e ciò che cambia è
  dichiarato qui, campo per campo;
* una riga con un codice solo si scrive come prima.

L'ordine degli elementi UBL e CII provato qui è quello degli schemi ufficiali
(UBL 2.1, CII D16B, Factur-X EN 16931 e BASIC): documenti con tutti questi codici
sono stati validati contro quegli XSD e contro le regole EN 16931, Peppol (rilascio
2026.11) e Factur-X il 25/12/2026. Quelli FatturaPA e FA(3) si validano a ogni giro.
"""
from __future__ import annotations

import dataclasses
import json
import re
from datetime import date
from decimal import Decimal

import pytest
from lxml import etree

from einvoice import (
    Address,
    AllowanceCharge,
    ArticleCode,
    CommercialDocument,
    DeliveryLine,
    DeliveryNote,
    FatturaPASchema,
    Invoice,
    LineItem,
    ManagementData,
    Party,
    ProductCategory,
    Quote,
    SplitPart,
    VatNature,
    build_cii_xml,
    build_fattura_xml,
    build_ubl_xml,
    credit_balance,
    credit_note_for,
    deferred_invoice,
    document_from_dict,
    document_from_json,
    document_to_dict,
    document_to_json,
    integration_for,
    parse_invoice,
    regularization_self_invoice,
    split_bill,
)
from einvoice.errors import RenderError, ValidationError
from einvoice.formats import FACTURX_PROFILES, build_facturae_xml
from einvoice.formats.en16931 import UNTDID_7143, article_codes_from, is_gtin, item_codes
from test_facturae import _invoice as facturae_invoice
from test_fatturapa_spec110 import BOTH, assert_valid
from test_ksef_schema import assert_valid as assert_valid_fa3
from test_ksef_schema import invoice as ksef_invoice
from test_ksef_schema import render as render_fa3
from test_ksef_schema import text as fa3_text

SELLER = Party(name="Ricambi Dimostrativi S.r.l.", vat_number="07643520567",
               address=Address("Via dell'Industria 12", "24126", "Bergamo", "BG"))
BUYER = Party(name="Officina Alfa S.n.c.", vat_number="09876543217", sdi_code="ABCDEFG",
              address=Address("Via Borgo Palazzo 88", "24125", "Bergamo", "BG"))
DAY = date(2027, 1, 11)

#: EAN dimostrativi: prefisso 000, cifra di controllo giusta.
EAN, OTHER_EAN = "0000000000017", "0000000000024"
CODES = [ArticleCode("PRODUTTORE", "DEMO-85020"), ArticleCode("EAN", EAN),
         ArticleCode("OE", "1K0 698 151 E")]


def _line(**changes: object) -> LineItem:
    base: dict = {"description": "Pastiglie freno anteriori", "quantity": Decimal("2"),
                  "unit_price": Decimal("80"), "vat_rate": Decimal("22"),
                  "article_code": "DEM-FR-001", "article_codes": list(CODES)}
    return LineItem(**{**base, **changes})


def _invoice(*lines: LineItem) -> Invoice:
    return Invoice("FT-1/2027", DAY, SELLER, BUYER, list(lines) or [_line()])


def _pairs(line) -> list[tuple[str, str]]:
    return [(code.kind, code.value) for code in line.all_article_codes()]


# ── il codice e la riga ────────────────────────────────────────────────────


def test_a_code_is_trimmed_and_never_half_empty():
    assert ArticleCode("  EAN ", f" {EAN}\n") == ArticleCode("EAN", EAN)
    for kind, value in (("", "X"), ("EAN", "   "), (None, "X"), ("EAN", None), ("EAN", 17)):
        with pytest.raises(ValidationError, match="servono il tipo e il valore"):
            ArticleCode(kind, value)


def test_the_main_code_comes_first_and_a_repeated_one_counts_once():
    line = _line(article_codes=[ArticleCode("EAN", EAN), ArticleCode("INTERNO", "DEM-FR-001"),
                                ArticleCode("EAN", EAN), ArticleCode("EAN", OTHER_EAN)])
    assert _pairs(line) == [("INTERNO", "DEM-FR-001"), ("EAN", EAN), ("EAN", OTHER_EAN)]
    assert line.main_article_code() == "DEM-FR-001"
    assert _line(article_code=None).main_article_code() == "DEMO-85020"
    assert _line(article_code="  ", article_codes=[]).main_article_code() is None


def test_the_new_fields_come_last_so_a_positional_call_still_means_the_same():
    """Un ospite che costruisce la riga per posizione non deve accorgersi di nulla."""
    names = [f.name for f in dataclasses.fields(LineItem)]
    assert names[:4] == ["description", "quantity", "unit_price", "vat_rate"]
    assert names[-1] == "article_codes"
    old = ["description", "quantity", "unit_of_measure", "article_code", "unit_price",
           "vat_rate", "nature", "discounts"]
    assert [f.name for f in dataclasses.fields(DeliveryLine)][:8] == old


# ── FatturaPA ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize("schema", BOTH)
def test_fatturapa_repeats_codice_articolo_and_reads_it_back(schema):
    invoice = _invoice(_line(), _line(article_codes=[]), _line(article_code=None))
    xml = build_fattura_xml(invoice, schema=schema)
    root = assert_valid(xml, schema)
    first, second, third = root.iterfind(".//DettaglioLinee")
    written = [(c.findtext("CodiceTipo"), c.findtext("CodiceValore"))
               for c in first.iterfind("CodiceArticolo")]
    assert written == [("INTERNO", "DEM-FR-001"), ("PRODUTTORE", "DEMO-85020"), ("EAN", EAN),
                       ("OE", "1K0 698 151 E")]
    assert len(second.findall("CodiceArticolo")) == 1
    assert len(third.findall("CodiceArticolo")) == 3
    read = parse_invoice(xml)
    assert [_pairs(ln) for ln in read.lines] == [_pairs(ln) for ln in invoice.lines]
    assert build_fattura_xml(read, schema=schema) == xml


def test_a_line_with_one_code_is_written_as_before():
    """Lo stesso file di 0.12.1, che conosceva solo ``article_code``."""
    xml = build_fattura_xml(_invoice(_line(article_codes=[], article_code_type="EAN",
                                           article_code=EAN)), schema=FatturaPASchema.V1_2_4)
    block = re.search(rb"<CodiceArticolo>.*?</CodiceArticolo>", xml, re.S).group()
    assert re.sub(rb"\s", b"", block) == (
        b"<CodiceArticolo><CodiceTipo>EAN</CodiceTipo><CodiceValore>" + EAN.encode()
        + b"</CodiceValore></CodiceArticolo>")
    assert xml.count(b"<CodiceArticolo>") == 1


def test_a_code_longer_than_the_schema_names_its_line_and_type():
    with pytest.raises((RenderError, ValidationError), match="Riga 1: codice articolo PRODUTTORE"):
        build_fattura_xml(_invoice(_line(article_codes=[ArticleCode("PRODUTTORE", "X" * 36)])))


# ── EN 16931: UBL e CII ────────────────────────────────────────────────────


def test_a_gtin_is_recognised_by_its_check_digit():
    assert is_gtin(EAN) and is_gtin("96385074") and is_gtin("036000291452")
    assert not is_gtin("0000000000018")           # cifra di controllo sbagliata
    assert not is_gtin("123") and not is_gtin("") and not is_gtin("٠٠٠٠٠٠٠٠٠٠٠١٧")


@pytest.mark.parametrize(("codes", "field", "expected"), [
    ([("CLIENTE", "OFF-77")], "buyer", "OFF-77"),
    ([("EAN", EAN)], "standard", ("0160", EAN)),
    ([("0088", "9501101020016")], "standard", ("0088", "9501101020016")),
    ([("OE", "1K0 698 151 E")], "classifications", [("BZ", "1K0 698 151 E")]),
    ([("produttore", "P 85 020")], "classifications", [("MF", "P 85 020")]),
    ([("CPV", "34330000-9")], "classifications", [("STI", "34330000-9")]),
    ([("TSP", "87083010")], "classifications", [("TSP", "87083010")]),
    ([("EAN", EAN), ("EAN", OTHER_EAN)], "classifications", [("SRV", OTHER_EAN)]),
    ([("CLIENTE", "A"), ("CLIENTE", "B")], "classifications", [("IN", "B")]),
    ([("SCAFFALE", "A-12")], "attributes", [("SCAFFALE", "A-12")]),
    # Dichiarato EAN e non lo è: BT-157 dice a chi riceve di cercarlo a catalogo.
    ([("EAN", "123")], "attributes", [("EAN", "123")]),
])
def test_each_kind_of_code_has_its_place_in_en16931(codes, field, expected):
    found = item_codes(_line(article_codes=[ArticleCode(k, v) for k, v in codes]))
    assert found.seller == "DEM-FR-001"
    assert getattr(found, field) == expected


def test_a_line_without_an_internal_code_does_not_pass_another_off_as_the_sellers():
    found = item_codes(_line(article_code=None, article_codes=[ArticleCode("EAN", EAN)]))
    assert found.seller is None and found.gtin == EAN
    typed = item_codes(_line(article_code=None, article_codes=[ArticleCode("SKU", "IMB")]))
    assert typed.seller == "IMB"


RICH = [*CODES, ArticleCode("CLIENTE", "OFF-77"), ArticleCode("EAN", OTHER_EAN),
        ArticleCode("CLIENTE", "OFF-78")]


def test_ubl_writes_the_codes_in_schema_order():
    root = etree.fromstring(build_ubl_xml(_invoice(_line(article_codes=RICH))))
    item = root.find(".//{*}InvoiceLine/{*}Item")
    names = [etree.QName(el).localname for el in item]
    assert names == ["Name", "BuyersItemIdentification", "SellersItemIdentification",
                     "StandardItemIdentification", *["CommodityClassification"] * 4,
                     "ClassifiedTaxCategory"]
    standard = item.find("{*}StandardItemIdentification/{*}ID")
    assert (standard.get("schemeID"), standard.text) == ("0160", EAN)
    lists = [(el.get("listID"), el.text)
             for el in item.iterfind("{*}CommodityClassification/{*}ItemClassificationCode")]
    assert lists == [("MF", "DEMO-85020"), ("BZ", "1K0 698 151 E"), ("SRV", OTHER_EAN),
                     ("IN", "OFF-78")]
    assert {code for code, _ in lists} <= UNTDID_7143


def test_cii_writes_the_codes_in_schema_order():
    root = etree.fromstring(build_cii_xml(_invoice(_line(article_codes=[
        *RICH, ArticleCode("SCAFFALE", "A-12")]))))
    product = root.find(".//{*}SpecifiedTradeProduct")
    names = [etree.QName(el).localname for el in product]
    assert names == ["GlobalID", "SellerAssignedID", "BuyerAssignedID", "Name",
                     "ApplicableProductCharacteristic", *["DesignatedProductClassification"] * 4]
    assert product.find("{*}GlobalID").get("schemeID") == "0160"


@pytest.mark.parametrize("build", [build_ubl_xml, build_cii_xml])
def test_the_codes_survive_the_european_formats_and_a_second_writing(build):
    invoice = _invoice(_line(article_codes=RICH))
    xml = build(invoice)
    read = parse_invoice(xml)
    assert sorted(_pairs(read.lines[0])) == sorted(_pairs(invoice.lines[0]))
    # Due codici del cliente si scambiavano di posto a ogni riscrittura.
    assert build(read) == xml


def test_a_kind_no_list_knows_reads_back_as_management_data():
    """BG-32 è «attributo dell'articolo»: chi legge non sa che era un codice."""
    read = parse_invoice(build_ubl_xml(_invoice(_line(article_codes=[
        ArticleCode("SCAFFALE", "A-12")]))))
    assert read.lines[0].article_codes == []
    assert [(m.kind, m.text) for m in read.lines[0].management_data] == [("SCAFFALE", "A-12")]


def test_the_basic_profile_carries_only_what_it_admits():
    """Lo schema BASIC di Factur-X ha il GTIN e il nome: con ``SellerAssignedID``,
    come si scriveva fino alla 0.12.1, il file era da buttare."""
    xml = build_cii_xml(_invoice(_line(article_codes=RICH)), guideline=FACTURX_PROFILES["basic"])
    product = etree.fromstring(xml).find(".//{*}SpecifiedTradeProduct")
    assert [etree.QName(el).localname for el in product] == ["GlobalID", "Name"]


def test_a_received_list_code_keeps_its_list():
    codes = article_codes_from(standard=("0160", EAN), buyer="OFF-77",
                               classifications=[("srv", "036000291452"), ("HS", "870830"),
                                                (None, "libero"), ("MF", " ")])
    assert [(c.kind, c.value) for c in codes] == [
        ("EAN", EAN), ("CLIENTE", "OFF-77"), ("UPC", "036000291452"), ("HS", "870830"),
        ("ZZZ", "libero")]


# ── KSeF, Facturae ─────────────────────────────────────────────────────────


def test_ksef_writes_the_gtin_beside_the_index():
    line = LineItem("Klocki hamulcowe", 1, Decimal("80.00"), 23, article_code="DEM-FR-001",
                    article_codes=[ArticleCode("EAN", EAN), ArticleCode("PRODUTTORE", "DEMO-1")])
    root = assert_valid_fa3(render_fa3(ksef_invoice(lines=[line])))
    row = "f:Fa/f:FaWiersz/f:"
    assert fa3_text(root, row + "Indeks") == "DEM-FR-001"
    assert fa3_text(root, row + "GTIN") == EAN
    read = parse_invoice(etree.tostring(root))
    assert _pairs(read.lines[0]) == [("INTERNO", "DEM-FR-001"), ("EAN", EAN)]


def test_facturae_has_room_for_one_code_and_takes_the_main_one():
    document = facturae_invoice()
    document.lines[0].article_code = None
    document.lines[0].article_codes = [ArticleCode("PRODUTTORE", "DEMO-85020"),
                                       ArticleCode("EAN", EAN)]
    codes = etree.fromstring(build_facturae_xml(document)).findall(".//{*}ArticleCode")
    assert [c.text for c in codes[:1]] == ["DEMO-85020"]


# ── nessuna copia ne perde uno ─────────────────────────────────────────────


#: Una riga con ogni campo diverso dal suo predefinito.
FULL = LineItem(
    description="Pastiglie freno anteriori", quantity=Decimal("4"), unit_price=Decimal("80"),
    vat_rate=Decimal("0"), unit_of_measure="PZ", nature=VatNature.EXEMPT,
    discounts=[AllowanceCharge(Decimal("16"), reason="Listino", percent=Decimal("5"))],
    article_code="DEM-FR-001",
    article_code_type="SKU", period_start=date(2027, 1, 1), period_end=date(2027, 1, 31),
    exemption_reason="Operazione esente", category=ProductCategory.STANDARD_GOODS,
    management_data=[ManagementData("LOTTO", text="L-7")], article_codes=list(CODES))


def _differing(before: LineItem, after: LineItem) -> set[str]:
    return {f.name for f in dataclasses.fields(LineItem)
            if getattr(before, f.name) != getattr(after, f.name)}


def test_the_full_line_really_sets_every_field():
    """Un campo nuovo di ``LineItem`` fa fallire qui finché non entra in ``FULL``,
    e da lì in ogni conversione provata sotto."""
    plain = LineItem("x", Decimal("1"), Decimal("1"), Decimal("1"))
    assert _differing(plain, FULL) == {f.name for f in dataclasses.fields(LineItem)}


def _quote() -> Quote:
    return Quote("P-1", date(2027, 1, 4), SELLER, BUYER, [dataclasses.replace(FULL)])


def _delivered() -> LineItem:
    note = _quote().to_delivery_note(number="1", date=date(2027, 1, 7), include_prices=True)
    return note.to_invoice(number="1", date=DAY).lines[0]


def _received(**changes: object) -> Invoice:
    german = Party(name="Teile GmbH", vat_number="DE136695976", country_code="DE",
                   address=Address("Hauptstr. 1", "10115", "Berlin", country="DE"))
    return Invoice("RE-1", date(2027, 1, 4), german, BUYER, [dataclasses.replace(FULL)], **changes)


def _split() -> LineItem:
    bill = CommercialDocument("1", DAY, [dataclasses.replace(FULL)])
    return split_bill(bill, [SplitPart(items={0: 1}), SplitPart()]).shares[0].lines[0]


CONVERSIONS = {
    "preventivo → fattura": (
        lambda: _quote().to_invoice(number="1", date=DAY).lines[0], set()),
    "preventivo → pro forma → fattura": (
        lambda: _quote().to_proforma(number="1", date=DAY).to_invoice(number="1", date=DAY).lines[0],
        set()),
    # Un DDT descrive beni: il periodo è dei servizi e non c'è.
    "preventivo → DDT → fattura differita": (_delivered, {"period_start", "period_end"}),
    "nota di credito totale": (
        lambda: credit_note_for(_quote().to_invoice(number="1", date=DAY), number="N",
                                date=DAY).lines[0], set()),
    # Parte della quantità, e la parte di sconto che le spetta.
    "nota di credito parziale": (
        lambda: credit_note_for(_quote().to_invoice(number="1", date=DAY), number="N", date=DAY,
                                lines={0: Decimal("1")}).lines[0], {"quantity", "discounts"}),
    # L'imposta la mette chi integra; i dati gestionali parlano della fattura altrui.
    "integrazione TD18": (
        lambda: integration_for(_received(), "TD18", number="I-1", received_on=DAY,
                                vat_rate="22").lines[0],
        {"vat_rate", "nature", "exemption_reason", "management_data"}),
    "autofattura TD20": (
        lambda: regularization_self_invoice(
            SELLER, BUYER, [dataclasses.replace(FULL)], number="A-1", operation_date=DAY,
            nature=VatNature.REVERSE_CHARGE_OTHER).lines[0],
        {"nature", "exemption_reason", "management_data"}),
    # Una parte della riga, al netto dello sconto che le spetta: il prezzo è quello scontato.
    "conto diviso": (_split, {"quantity", "discounts", "unit_price"}),
}


@pytest.mark.parametrize("name", CONVERSIONS)
def test_a_conversion_changes_only_what_it_declares(name):
    convert, declared = CONVERSIONS[name]
    assert _differing(FULL, convert()) == declared


def test_the_delivery_line_has_every_field_a_good_can_have():
    """Un campo aggiunto a ``LineItem`` e non al DDT si perderebbe fra il
    magazzino e la fattura: qui si decide, non si scopre."""
    invoice_line = {f.name for f in dataclasses.fields(LineItem)}
    delivery_line = {f.name for f in dataclasses.fields(DeliveryLine)}
    assert invoice_line - delivery_line == {"period_start", "period_end"}
    assert delivery_line <= invoice_line


def test_a_copy_shares_nothing_with_the_original():
    """Correggere uno sconto sulla fattura non deve riscrivere il DDT."""
    note = _quote().to_delivery_note(number="1", date=date(2027, 1, 7), include_prices=True)
    invoice = note.to_invoice(number="1", date=DAY)
    invoice.lines[0].article_codes.clear()
    invoice.lines[0].discounts[0].amount = Decimal("1")
    invoice.lines[0].management_data[0].text = "altro"
    assert note.lines[0].article_codes == CODES
    assert note.lines[0].discounts == FULL.discounts
    assert note.lines[0].management_data == FULL.management_data


def test_a_delivery_note_without_prices_keeps_the_codes():
    note = _quote().to_delivery_note(number="1", date=date(2027, 1, 7), include_prices=False)
    assert not note.priced and _pairs(note.lines[0]) == _pairs(FULL)
    invoice = deferred_invoice([note], number="1", date=DAY,
                               pricing=lambda dl: (Decimal("80"), Decimal("22")))
    assert _pairs(invoice.lines[0]) == _pairs(FULL)


def test_two_articles_with_the_same_name_are_credited_by_their_own_code():
    """Stessa descrizione e stesso prezzo, codici diversi (e nessun
    ``article_code``): la nota riguarda il secondo articolo."""
    twins = [_line(article_code=None, article_codes=[ArticleCode("EAN", code)])
             for code in (EAN, OTHER_EAN)]
    invoice = _invoice(*twins)
    note = Invoice("NC-1", DAY, SELLER, BUYER, [dataclasses.replace(twins[1])],
                   document_type=credit_note_for(invoice, number="x", date=DAY).document_type)
    note.references = credit_note_for(invoice, number="x", date=DAY).references
    remaining = [line.remaining_quantity for line in credit_balance(invoice, [note]).lines]
    assert remaining == [Decimal("2"), Decimal("0")]


# ── JSON ───────────────────────────────────────────────────────────────────


def test_the_codes_travel_in_json_on_invoices_and_delivery_notes():
    note = DeliveryNote("1", date(2027, 1, 7), SELLER, BUYER, [DeliveryLine.from_line(FULL)])
    for document in (_invoice(dataclasses.replace(FULL)), note):
        data = json.loads(document_to_json(document))
        assert data["lines"][0]["article_codes"] == [
            {"kind": code.kind, "value": code.value} for code in CODES]
        assert document_from_json(document_to_json(document)) == document


def test_json_written_by_an_older_version_still_reads():
    note = DeliveryNote("1", date(2027, 1, 7), SELLER, BUYER, [DeliveryLine.from_line(FULL)])
    for document in (_invoice(), note):
        data = document_to_dict(document)
        for name in ("article_codes", "article_code_type", "exemption_reason", "category",
                     "management_data"):
            data["lines"][0].pop(name, None)
        line = document_from_dict(data).lines[0]
        assert line.article_codes == [] and line.article_code_type == "INTERNO"


@pytest.mark.parametrize("wrong", [[{"kind": "EAN"}], [{"kind": "", "value": "1"}], ["EAN"]])
def test_a_malformed_code_is_refused_with_its_place(wrong):
    data = document_to_dict(_invoice())
    data["lines"][0]["article_codes"] = wrong
    with pytest.raises(ValidationError, match=r"lines\[0\].*article_codes"):
        document_from_dict(data)
