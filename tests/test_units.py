"""L'unità di misura: «PZ» sul documento, ``H87`` in UBL e in CII, «PZ» di nuovo leggendo.

Fino alla 0.12.1 «PZ» usciva com'era: lo schema lo accetta (``unitCode`` è un testo),
la regola BR-CL-23 no, e la fattura tornava indietro al primo validatore. Ora esce il
codice con accanto le parole, e chi rilegge il proprio file ritrova ciò che ha scritto.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from xml.etree import ElementTree as ET

import pytest

from einvoice import (
    Address,
    DocumentType,
    Invoice,
    LineItem,
    ManagementData,
    Party,
    VatNature,
    build_fattura_xml,
    credit_note_for,
    parse_invoice,
)
from einvoice.formats import get_renderer
from einvoice.formats.cii import FACTURX_PROFILES, build_cii_xml
from einvoice.formats.ubl import build_ubl_xml
from einvoice.units import (
    ITALIAN_UNITS,
    READ_AS_ITALIAN,
    UNECE_UNITS,
    UNKNOWN_UNIT,
    unit_code,
    unit_text,
)

ITALIAN = Party(name="Ricambi Demo S.r.l.", vat_number="07643520567",
                address=Address("Via Prova 1", "24126", "Bergamo", "BG"))
GARAGE = Party(name="Officina Beta S.r.l.", vat_number="09876543217", sdi_code="ABCDEFG",
               address=Address("Via Prova 2", "24125", "Bergamo", "BG"))
GERMAN = Party(name="Teile Demo GmbH", vat_number="136695976", country_code="DE",
               address=Address("Hauptstrasse 1", "10115", "Berlin", country="DE"))
FRENCH = Party(name="Pièces Démo SAS", vat_number="44732829320", country_code="FR",
               address=Address("1 rue de Rivoli", "75001", "Paris", country="FR"))
POLISH = Party(name="Części Demo Sp. z o.o.", vat_number="5260250274", country_code="PL",
               address=Address("Prosta 1", "00-001", "Warszawa", country="PL"))
BUILDERS = {"ubl": build_ubl_xml, "cii": build_cii_xml}


def _invoice(*units: str | None, seller: Party = ITALIAN, buyer: Party = GARAGE, **changes: object) -> Invoice:
    lines = [LineItem(f"Articolo {i}", Decimal("2"), Decimal("80"), Decimal("22"), unit_of_measure=unit)
             for i, unit in enumerate(units)]
    return Invoice(**{"number": "1/2027", "date": date(2027, 1, 11), "seller": seller, "buyer": buyer,
                      "lines": lines, **changes})


def _codes(xml: bytes) -> list[str]:
    return [el.get("unitCode") for el in ET.fromstring(xml).iter() if el.get("unitCode")]


# ── la tabella ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize(("unit", "code"), [
    ("PZ", "H87"), ("NR", "C62"), ("KG", "KGM"), ("GR", "GRM"), ("LT", "LTR"), ("MT", "MTR"),
    ("MQ", "MTK"), ("MC", "MTQ"), ("KM", "KMT"), ("ORE", "HUR"), ("H", "HUR"), ("GG", "DAY"),
    ("MESE", "MON"), ("CONF", "XPK"), ("SCATOLA", "XBX"), ("CARTONE", "XCT"), ("BANCALE", "XPX"),
    ("KIT", "KT"), ("PAIO", "PR"), ("CAD", "EA"), ("A CORPO", "LS"), ("QL", "DTN"),
    # come si scrivono davvero
    ("Pz.", "H87"), ("pezzi", "H87"), ("n°", "C62"), ("N.", "C62"), ("Nr.", "C62"), ("Unità", "C62"),
    ("m²", "MTK"), ("mq.", "MTK"), ("m3", "MTQ"), ("Q.li", "DTN"), (" kg ", "KGM"), ("a corpo", "LS"),
    ("Conf.", "XPK"), ("ore", "HUR"), ("cad.", "EA"),
    # niente, e un codice già giusto
    (None, "C62"), ("", "C62"), ("  ", "C62"), ("H87", "H87"), ("XPX", "XPX"), ("SET", "SET"),
])
def test_an_italian_unit_has_its_code(unit, code):
    assert unit_code(unit) == code


def test_the_list_is_the_official_one():
    """2162 voci: la Rec 20 e la Rec 21, come nella regola BR-CL-23."""
    assert len(UNECE_UNITS) == 2162
    assert {"C62", "H87", "KGM", "XBX", "XPK", "ZZ", "EA", "MTQ"} <= UNECE_UNITS
    assert not {"PZ", "NR", "KG", "PCE", "HAR", "BX", "ST"} & UNECE_UNITS      # tolti, o mai esistiti


def test_the_table_only_leads_to_official_codes_and_never_to_two():
    assert set(ITALIAN_UNITS) <= UNECE_UNITS
    for code, texts in ITALIAN_UNITS.items():
        for text in texts:
            assert unit_code(text) == code, text        # nessuna parola è di due unità
            assert unit_code(text.lower()) == code or text in ("PR",)
        assert unit_text(code) == texts[0]
        assert len(texts[0]) <= 10                      # UnitaMisura, String10


def test_every_code_of_a_received_file_goes_back_as_it_came():
    """Tranne quelli che in Italia sono un'altra unità, dichiarati uno per uno."""
    changed = {code for code in UNECE_UNITS if unit_code(unit_text(code)) != code}
    assert changed == READ_AS_ITALIAN
    assert all(unit_code(unit_text(code, "DE"), "DE") == code for code in UNECE_UNITS)


def test_a_code_that_means_something_else_in_italy():
    """Metri cubi, non microgrammi: nessuno in Italia fattura microgrammi."""
    for unit, code in (("MC", "MTQ"), ("HH", "HUR"), ("CMQ", "CMK"), ("KW", "KWT"), ("PQ", "FTK"),
                       ("GB", "E34"), ("PAL", "XPX"), ("HA", "H18")):
        assert unit in UNECE_UNITS and unit_code(unit) == code and unit_text(unit) == unit
        assert unit_code(unit, "DE") == unit
    # Ogni parola della tabella che è anche il codice di un'altra unità è dichiarata.
    words = {text: code for code, texts in ITALIAN_UNITS.items() for text in texts}
    assert {w for w, code in words.items() if w in UNECE_UNITS and w != code} == READ_AS_ITALIAN


def test_ml_is_not_guessed():
    """Metri lineari per chi vende tubo, millilitri per chi vende profumo."""
    assert unit_code("ML") is None and unit_code("ml") is None
    assert unit_code("MLT") == "MLT" and unit_code("metri lineari") == "MTR"
    assert unit_code("ml", "DE") == "MLT"


def test_abroad_only_what_is_the_same_everywhere():
    """«MT» per un inglese è la tonnellata metrica: vale solo per chi emette in Italia."""
    for unit, code in (("kg", "KGM"), ("l", "LTR"), ("m²", "MTK"), ("h", "HUR"), ("KWH", "KWH")):
        assert unit_code(unit, "FR") == code
    for unit in ("MT", "PZ", "LT", "STK"):
        assert unit_code(unit, "GB") in (None, unit)
    assert unit_code("MT", "GB") is None and unit_code("MT", "SM") == "MTR"


# ── nei file ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("standard", BUILDERS)
def test_the_code_goes_out_and_the_words_come_back(standard):
    units = ["PZ", "Pz.", "KG", "CONF", "ORE", "A CORPO", "mc", None, "H87", "MON"]
    xml = BUILDERS[standard](_invoice(*units))
    assert _codes(xml) == ["H87", "H87", "KGM", "XPK", "HUR", "LS", "MTQ", "C62", "H87", "MON"]
    back = parse_invoice(xml)
    assert [line.unit_of_measure for line in back.lines] == [unit or "C62" for unit in units]
    assert not any(line.management_data for line in back.lines)
    assert BUILDERS[standard](back) == xml


@pytest.mark.parametrize("standard", BUILDERS)
def test_a_foreign_supplier_gets_its_words_back_too(standard):
    xml = BUILDERS[standard](_invoice("kg", "Stk", "KGM", None, seller=GERMAN, buyer=GERMAN))
    assert _codes(xml) == ["KGM", "ZZ", "KGM", "C62"]
    assert [line.unit_of_measure for line in parse_invoice(xml).lines] == ["kg", "Stk", "KGM", "C62"]


@pytest.mark.parametrize("standard", BUILDERS)
def test_the_code_of_another_program_is_read_as_it_is(standard):
    """Come nella 0.12.1: chi lo vuole in parole chiama ``unit_text``."""
    invoice = parse_invoice(BUILDERS[standard](_invoice("H87", "KGM", "MON")))
    codes = [line.unit_of_measure for line in invoice.lines]
    assert codes == ["H87", "KGM", "MON"]
    assert [unit_text(code, invoice.issuer().country_code) for code in codes] == ["PZ", "KG", "MESE"]


def test_a_credit_note_translates_too():
    note = credit_note_for(_invoice("PZ", "BANCALE EPAL"), number="NC-1", date=date(2027, 1, 12))
    xml = build_ubl_xml(note)
    assert b"CreditedQuantity" in xml and _codes(xml) == ["H87", "ZZ"]
    assert [line.unit_of_measure for line in parse_invoice(xml).lines] == ["PZ", "BANCALE EPAL"]


def test_fatturapa_says_what_the_document_says():
    xml = build_fattura_xml(_invoice("PZ", "CONF", "Pz.", "FUSTINO"))
    assert [el.text for el in ET.fromstring(xml).iter("UnitaMisura")] == ["PZ", "CONF", "Pz.", "FUSTINO"]
    assert [line.unit_of_measure for line in parse_invoice(xml).lines] == ["PZ", "CONF", "Pz.", "FUSTINO"]


@pytest.mark.parametrize("standard", BUILDERS)
def test_a_unit_no_list_has_goes_out_valid_and_comes_back_whole(standard):
    data = [ManagementData("TARGA", "AB123CD"), ManagementData("Unit", "della serie")]
    invoice = _invoice("Bancale EPAL", "ML")
    invoice.lines[0].management_data = list(data)
    invoice.lines[1] = invoice.lines[1].with_changes(vat_rate=Decimal("0"), nature=VatNature.EXEMPT)
    xml = BUILDERS[standard](invoice)
    assert _codes(xml) == [UNKNOWN_UNIT, UNKNOWN_UNIT] and b"Bancale EPAL" in xml
    back = parse_invoice(xml)
    assert [line.unit_of_measure for line in back.lines] == ["Bancale EPAL", "ML"]
    # L'attributo che la spiegava non resta fra i dati della riga; quelli della riga sì.
    assert [(d.kind, d.text) for d in back.lines[0].management_data] == [
        ("TARGA", "AB123CD"), ("Unit", "della serie")]
    assert back.lines[1].nature is VatNature.EXEMPT and not back.lines[1].management_data
    assert BUILDERS[standard](back) == xml


@pytest.mark.parametrize("standard", BUILDERS)
def test_zz_without_an_explanation_stays_zz(standard):
    """Di un altro programma: ``ZZ`` e basta, o un attributo «Unit» accanto a un codice vero."""
    line = LineItem("Merce", Decimal("1"), Decimal("10"), Decimal("22"), unit_of_measure="ZZ")
    back = parse_invoice(BUILDERS[standard](_invoice(lines=[line])))
    assert back.lines[0].unit_of_measure == "ZZ"
    explained = line.with_changes(unit_of_measure="KGM", management_data=[ManagementData("Unit", "lordo")])
    back = parse_invoice(BUILDERS[standard](_invoice(lines=[explained])))
    assert back.lines[0].unit_of_measure == "KGM"
    assert [(d.kind, d.text) for d in back.lines[0].management_data] == [("Unit", "lordo")]


def test_the_basic_profile_has_no_place_for_the_words():
    xml = build_cii_xml(_invoice("PZ", "BANCALE EPAL"), guideline=FACTURX_PROFILES["basic"])
    assert _codes(xml) == ["H87", "ZZ"] and b"EPAL" not in xml


def test_who_issues_the_document_decides_whose_abbreviations_they_are():
    """Una TD17 per un fornitore tedesco la scrive l'italiano che ha comprato."""
    integration = _invoice("PZ", seller=GERMAN, buyer=ITALIAN, document_type=DocumentType("TD17"))
    assert _codes(build_ubl_xml(integration)) == ["H87"]
    assert _codes(build_ubl_xml(_invoice("PZ", seller=GERMAN, buyer=GERMAN))) == ["ZZ"]


# ── il rilievo ─────────────────────────────────────────────────────────────


def _findings(invoice: Invoice) -> list[str]:
    return [a.message for a in invoice.check() if a.code == "unit_code"]


@pytest.mark.parametrize(("seller", "buyer", "kind", "told"), [
    (ITALIAN, GARAGE, "TD01", False),       # FatturaPA: l'unità è un testo libero
    (ITALIAN, GERMAN, "TD01", True),        # al cliente tedesco arriva un UBL, o un CII
    (GERMAN, GERMAN, "TD01", True),
    (FRENCH, ITALIAN, "TD01", True),
    (POLISH, POLISH, "TD01", False),        # KSeF: testo libero anche lì
    (POLISH, GERMAN, "TD01", True),
    (GERMAN, ITALIAN, "TD17", False),       # l'integrazione resta in Italia
])
def test_an_unknown_unit_is_told_where_a_code_is_needed(seller, buyer, kind, told):
    invoice = _invoice("BANCALE EPAL", seller=seller, buyer=buyer, document_type=DocumentType(kind))
    assert bool(_findings(invoice)) is told


def test_the_finding_names_the_unit_and_its_lines_once():
    invoice = _invoice("FUSTINO", "PZ", None, "FUSTINO", "ML", buyer=GERMAN)
    first, second = _findings(invoice)
    assert first.startswith("Righe 1, 4: l'unità di misura «FUSTINO»") and "ZZ" in first
    assert second.startswith("Riga 5: l'unità di misura «ML»")
    assert not _findings(_invoice("PZ", "KG", None, "XPX", buyer=GERMAN))


def test_the_finding_does_not_stop_the_document():
    invoice = _invoice("FUSTINO", seller=GERMAN, buyer=GERMAN)
    invoice.validate()
    assert _codes(get_renderer("cii").render(invoice).content) == ["ZZ"]
