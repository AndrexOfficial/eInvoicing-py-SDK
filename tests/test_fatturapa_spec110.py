"""Specifiche tecniche 1.10 (schema 1.2.4) e testi unici dal 2027.

Due cambi che arrivano a dieci giorni l'uno dall'altro e che non vanno confusi:

* dal **1° gennaio 2027** il DPR 633/72 è sostituito dal testo unico IVA
  (D.Lgs. 10/2026, art. 171): i riferimenti normativi scritti in un documento
  seguono la **data del documento**;
* dall'**11 gennaio 2027** SdI accetta le specifiche 1.10, schema 1.2.4 (e FSM10
  1.0.3), che aggiungono il regime RF21: lo schema segue la **data di
  trasmissione**, perché SdI controlla il formato quando riceve il file.

Ogni file qui è validato contro lo schema ufficiale della sua versione, tutte e
due vendorizzate in ``tests/schemas/fatturapa`` — e le liste del pacchetto
(regimi, nature, tipi documento) sono confrontate con le enumerazioni lette
dagli XSD, non ricopiate a mano.

Nessuna prova dipende dal giorno in cui gira: le date di trasmissione sono
sempre esplicite (una prova che usa «oggi» cambia esito l'11 gennaio 2027).
"""
from __future__ import annotations

import dataclasses
import re
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from lxml import etree

from einvoice import (
    REGIMI_FISCALI,
    REGIMI_FISCALI_1_2_3,
    TESTO_UNICO_IVA_FROM,
    DocumentReference,
    DocumentType,
    FatturaPARenderer,
    FatturaPASchema,
    Invoice,
    LineItem,
    VatNature,
    build_fattura_xml,
    credit_note_for,
    fatturapa_schema_for,
    parse_invoice,
)
from einvoice.errors import RenderError, ValidationError
from einvoice.formats.latin import to_latin
from einvoice.mock import MockClock, MockEnvironment, check_sdi_file
from test_fatturapa import _full
from test_fatturapa_schema import BUYER, SELLER, SIMPLIFIED, _invoice, _parties_for
from test_parsing import _maximal

SCHEMAS = Path(__file__).parent / "schemas" / "fatturapa"
_XS = "{http://www.w3.org/2001/XMLSchema}"

#: The two sides of 11 January 2027.
BEFORE = date(2027, 1, 10)
FROM = date(2027, 1, 11)


def _load(name: str) -> etree.XMLSchema:
    source = (SCHEMAS / name).read_text(encoding="utf-8-sig")
    source = source.replace(
        "http://www.w3.org/TR/2002/REC-xmldsig-core-20020212/xmldsig-core-schema.xsd",
        (SCHEMAS / "xmldsig-core-schema.xsd").as_uri(),
    )
    parser = etree.XMLParser(load_dtd=False, no_network=True, resolve_entities=False)
    return etree.XMLSchema(etree.fromstring(source.encode("utf-8"), parser,
                                            base_url=SCHEMAS.as_uri() + "/"))


ORDINARY = {FatturaPASchema.V1_2_3: _load("Schema_VFPR12_v1.2.3.xsd"),
            FatturaPASchema.V1_2_4: _load("Schema_VFPR12_v1.2.4.xsd")}
SEMPLIFICATA = {FatturaPASchema.V1_2_3: _load("Schema_VFSM10_v1.0.2.xsd"),
                FatturaPASchema.V1_2_4: _load("Schema_VFSM10_v1.0.3.xsd")}
_FILES = {FatturaPASchema.V1_2_3: ("Schema_VFPR12_v1.2.3.xsd", "Schema_VFSM10_v1.0.2.xsd"),
          FatturaPASchema.V1_2_4: ("Schema_VFPR12_v1.2.4.xsd", "Schema_VFSM10_v1.0.3.xsd")}
BOTH = list(FatturaPASchema)


def _enumeration(filename: str, type_name: str) -> dict[str, str]:
    """``value → documentation`` of a simpleType, read from the official XSD."""
    tree = etree.parse(str(SCHEMAS / filename))
    node = tree.find(f".//{_XS}simpleType[@name='{type_name}']")
    assert node is not None, f"{type_name} non trovato in {filename}"
    return {e.get("value"): " ".join(e.findtext(f".//{_XS}documentation", "").split())
            for e in node.iter(f"{_XS}enumeration")}


def assert_valid(xml: bytes, schema: FatturaPASchema) -> etree._Element:
    document = etree.fromstring(xml)
    simplified = etree.QName(document).localname == "FatturaElettronicaSemplificata"
    judge = (SEMPLIFICATA if simplified else ORDINARY)[schema]
    if not judge.validate(document):
        errors = "\n".join(f"  riga {e.line}: {e.message}" for e in judge.error_log)
        pytest.fail(f"Non conforme allo schema {schema.value} ({'FSM10' if simplified else 'FPR12'}):"
                    f"\n{errors}")
    return document


def _render(invoice: Invoice, schema: FatturaPASchema) -> bytes:
    xml = build_fattura_xml(invoice, schema=schema)
    assert_valid(xml, schema)
    return xml


def _rf21(**kw) -> Invoice:
    return _invoice(seller=dataclasses.replace(SELLER, tax_regime="RF21"), **kw)


def _simplified(**kw) -> Invoice:
    fields: dict = {"document_type": DocumentType.SIMPLIFIED_INVOICE,
                    "lines": [LineItem("Pranzo", Decimal("1"), Decimal("100"), Decimal("10"))]}
    fields.update(kw)
    return _invoice(**fields)


# ── the package's lists are the schema's lists ────────────────────────────


@pytest.mark.parametrize("schema", BOTH)
def test_the_tax_regimes_of_each_schema_are_read_from_its_xsd(schema):
    """`FatturaPASchema.tax_regimes` is the `RegimeFiscaleType` enumeration of the
    XSD itself, for the ordinary and the simplified invoice alike."""
    ordinary, simplified = _FILES[schema]
    assert set(_enumeration(ordinary, "RegimeFiscaleType")) == schema.tax_regimes
    assert set(_enumeration(simplified, "RegimeFiscaleType")) == schema.tax_regimes


def test_rf21_is_the_only_regime_schema_1_2_4_adds():
    added = REGIMI_FISCALI - REGIMI_FISCALI_1_2_3
    assert added == {"RF21"}
    assert FatturaPASchema.V1_2_4.tax_regimes == REGIMI_FISCALI
    doc = _enumeration("Schema_VFPR12_v1.2.4.xsd", "RegimeFiscaleType")["RF21"]
    assert "art. 86" in doc and "117" in doc


@pytest.mark.parametrize("type_name", ["TipoDocumentoType", "NaturaType", "FormatoTrasmissioneType",
                                       "ModalitaPagamentoType", "TipoRitenutaType"])
def test_schema_1_2_4_changes_no_other_code_list(type_name):
    """1.10 rewrites the descriptions, not the codes: a type, nature or payment means added
    in a future schema must show up here, not in a scarto."""
    old = _enumeration("Schema_VFPR12_v1.2.3.xsd", type_name)
    new = _enumeration("Schema_VFPR12_v1.2.4.xsd", type_name)
    assert set(old) == set(new)


def test_every_nature_the_package_writes_is_in_both_schemas():
    for schema in BOTH:
        codes = set(_enumeration(_FILES[schema][0], "NaturaType"))
        assert {n.value for n in VatNature} <= codes


def test_the_schemas_are_told_apart_by_the_day_sdi_receives_the_file():
    assert FatturaPASchema.for_transmission(BEFORE) is FatturaPASchema.V1_2_3
    assert FatturaPASchema.for_transmission(FROM) is FatturaPASchema.V1_2_4
    assert FatturaPASchema.V1_2_4.usable_from == FROM
    assert FatturaPASchema.V1_2_4.specifications == "1.10"
    assert FatturaPASchema.V1_2_4.simplified_version == "1.0.3"
    assert fatturapa_schema_for(date(2030, 1, 1)) is FatturaPASchema.V1_2_4


# ── a matrix of documents, against both schemas ──────────────────────────


@pytest.mark.parametrize("schema", BOTH)
@pytest.mark.parametrize("doc_type", [t for t in DocumentType if t.value not in SIMPLIFIED])
def test_every_document_type_is_valid_in_both_schemas(doc_type, schema):
    lines = [LineItem("Voce", Decimal("1"), Decimal("100"), Decimal("22"))]
    refs = [DocumentReference("invoice", "7/2026", date(2026, 9, 1))] \
        if doc_type.corrects_an_earlier_document else []
    _render(_invoice(document_type=doc_type, lines=lines, references=refs,
                     **_parties_for(doc_type)), schema)


@pytest.mark.parametrize("schema", BOTH)
@pytest.mark.parametrize("day", [date(2026, 12, 31), TESTO_UNICO_IVA_FROM])
@pytest.mark.parametrize("nature", list(VatNature))
def test_every_nature_and_its_reference_is_valid_in_both_schemas(nature, day, schema):
    """Both texts of every nature — DPR 633/72 and testo unico — fit
    `RiferimentoNormativo` (String100Latin) in both schemas."""
    xml = _render(_invoice(date=day, lines=[
        LineItem("Voce", Decimal("1"), Decimal("50"), Decimal("0"), nature=nature)]), schema)
    written = etree.fromstring(xml).findtext(".//DatiRiepilogo/RiferimentoNormativo")
    assert written == to_latin(nature.exemption_reason_on(day), field="x")


@pytest.mark.parametrize("schema", BOTH)
@pytest.mark.parametrize("regime", sorted(REGIMI_FISCALI_1_2_3))
def test_every_regime_of_schema_1_2_3_is_valid_in_both(regime, schema):
    _render(_invoice(seller=dataclasses.replace(SELLER, tax_regime=regime)), schema)


@pytest.mark.parametrize("schema", BOTH)
def test_the_richest_documents_are_valid_in_both_schemas(schema):
    _render(_full(), schema)
    _render(_maximal(), schema)
    _render(credit_note_for(_full(), number="NC-1", date=date(2027, 2, 1)), schema)


@pytest.mark.parametrize("schema", BOTH)
@pytest.mark.parametrize("code", sorted(SIMPLIFIED))
def test_the_simplified_types_are_valid_in_both_fsm10_versions(code, schema):
    refs = [DocumentReference("invoice", "7/2026", date(2026, 9, 1))]
    document = assert_valid(build_fattura_xml(
        _simplified(document_type=DocumentType(code), references=refs), schema=schema), schema)
    assert etree.QName(document).localname == "FatturaElettronicaSemplificata"


# ── RF21: only in the schema that has it ─────────────────────────────────


def test_rf21_is_written_for_schema_1_2_4_and_is_valid_there():
    document = assert_valid(build_fattura_xml(_rf21(), transmission_date=FROM),
                            FatturaPASchema.V1_2_4)
    assert document.findtext(".//CedentePrestatore/DatiAnagrafici/RegimeFiscale") == "RF21"


def test_rf21_for_schema_1_2_3_is_refused_with_the_date_it_becomes_usable():
    with pytest.raises(ValidationError, match=r"RF21.*1\.2\.3.*1\.2\.4.*11/01/2027.*00200"):
        build_fattura_xml(_rf21(), transmission_date=BEFORE)


def test_the_refusal_is_what_the_official_schema_would_say():
    """The guard is not the package's opinion: the same file, written for 1.2.4,
    fails the official 1.2.3 schema (00200) and passes 1.2.4."""
    document = etree.fromstring(build_fattura_xml(_rf21(), schema="1.2.4"))
    assert not ORDINARY[FatturaPASchema.V1_2_3].validate(document)
    assert ORDINARY[FatturaPASchema.V1_2_4].validate(document)
    simplified = etree.fromstring(build_fattura_xml(
        _simplified(seller=dataclasses.replace(SELLER, tax_regime="RF21")), schema="1.2.4"))
    assert not SEMPLIFICATA[FatturaPASchema.V1_2_3].validate(simplified)
    assert SEMPLIFICATA[FatturaPASchema.V1_2_4].validate(simplified)


def test_it_is_the_transmission_date_that_counts_not_the_document_date():
    """A document of 30 December 2026 sent on 11 January may say RF21; one dated
    5 January 2027 and sent the same day may not (SdI is still on 1.2.3)."""
    old_document = _rf21(date=date(2026, 12, 30))
    assert_valid(build_fattura_xml(old_document, transmission_date=FROM), FatturaPASchema.V1_2_4)
    with pytest.raises(ValidationError, match="RF21"):
        build_fattura_xml(_rf21(date=date(2027, 1, 5)), transmission_date=date(2027, 1, 5))


def _today_is(monkeypatch, day: date) -> None:
    """Stop the renderer's clock: «today» is the default transmission date."""
    class _Frozen(date):
        @classmethod
        def today(cls) -> date:
            return day

    monkeypatch.setattr("einvoice.formats.fatturapa.date", _Frozen)


def test_without_a_date_the_file_is_for_the_schema_of_today(monkeypatch):
    """No date given: the file is sent today, whatever the date of the document.
    A document dated February 2027 prepared on 10 January is still for 1.2.3."""
    _today_is(monkeypatch, BEFORE)
    assert fatturapa_schema_for() is FatturaPASchema.V1_2_3
    with pytest.raises(ValidationError, match="RF21"):
        build_fattura_xml(_rf21(date=date(2027, 2, 1)))
    _today_is(monkeypatch, FROM)
    assert fatturapa_schema_for() is FatturaPASchema.V1_2_4
    assert_valid(build_fattura_xml(_rf21(date=date(2026, 12, 30))), FatturaPASchema.V1_2_4)
    assert_valid(FatturaPARenderer().render(_rf21()).content, FatturaPASchema.V1_2_4)


def test_an_explicit_schema_wins_over_the_date():
    xml = build_fattura_xml(_rf21(), schema=FatturaPASchema.V1_2_4, transmission_date=BEFORE)
    assert_valid(xml, FatturaPASchema.V1_2_4)
    with pytest.raises(ValidationError, match="RF21"):
        build_fattura_xml(_rf21(), schema="1.2.3", transmission_date=FROM)


def test_an_unknown_schema_is_an_error_that_lists_the_known_ones():
    with pytest.raises(RenderError, match=r"1\.2\.3, 1\.2\.4"):
        build_fattura_xml(_invoice(), schema="1.2.5")


def test_the_renderer_carries_schema_and_transmission_date():
    rendered = FatturaPARenderer(transmission_date=FROM).render(_rf21())
    assert_valid(rendered.content, FatturaPASchema.V1_2_4)
    with pytest.raises(ValidationError, match="RF21"):
        FatturaPARenderer(schema="1.2.3").render(_rf21())


def test_rf21_on_the_simplified_invoice_follows_the_same_rule():
    seller = dataclasses.replace(SELLER, tax_regime="RF21")
    assert_valid(build_fattura_xml(_simplified(seller=seller), transmission_date=FROM),
                 FatturaPASchema.V1_2_4)
    with pytest.raises(ValidationError, match="RF21"):
        build_fattura_xml(_simplified(seller=seller), transmission_date=BEFORE)


def test_rf21_does_not_lift_the_400_euro_cap_of_the_simplified_invoice():
    """00460 in the specifiche 1.10 still exempts RF19 and RF20 only."""
    over = [LineItem("Corso", Decimal("1"), Decimal("400"), Decimal("10"))]
    with pytest.raises(ValidationError, match="00460"):
        build_fattura_xml(_simplified(seller=dataclasses.replace(SELLER, tax_regime="RF21"),
                                      lines=over), transmission_date=FROM)
    xml = build_fattura_xml(_simplified(seller=dataclasses.replace(SELLER, tax_regime="RF19"),
                                        lines=over), transmission_date=FROM)
    assert_valid(xml, FatturaPASchema.V1_2_4)


# ── the references follow the document's date ───────────────────────────


def _reference(invoice: Invoice) -> str | None:
    return etree.fromstring(build_fattura_xml(invoice, schema="1.2.4")).findtext(
        ".//DatiRiepilogo/RiferimentoNormativo")


def _exempt(day: date, **line) -> Invoice:
    return _invoice(date=day, lines=[LineItem("Corso di nuoto", Decimal("1"), Decimal("80"),
                                              Decimal("0"), nature=VatNature.EXEMPT, **line)])


def test_up_to_31_december_2026_the_reference_cites_the_dpr_633():
    assert _reference(_exempt(date(2026, 12, 31))) == "Esente art. 10 DPR 633/72"


def test_from_1_january_2027_the_reference_cites_the_testo_unico():
    assert _reference(_exempt(date(2027, 1, 1))) == "Esente art. 37 D.Lgs. 10/2026"


def test_a_default_copied_onto_the_line_follows_the_date_too():
    """`credit_note_for(amount=…)` and the balance invoice copy the summary's
    text onto their lines: a note of 2027 for an invoice of 2026 cites the
    testo unico."""
    invoice = _exempt(date(2026, 12, 15))
    note = credit_note_for(invoice, number="NC-1", date=date(2027, 1, 20), amount=Decimal("30"))
    assert note.lines[0].exemption_reason == VatNature.EXEMPT.default_exemption_reason
    assert _reference(note) == "Esente art. 37 D.Lgs. 10/2026"


def test_a_reference_the_caller_wrote_is_written_as_it_is():
    text = "Esente art. 10 c.1 n. 20 DPR 633/72"
    assert _reference(_exempt(date(2027, 3, 1), exemption_reason=text)) == text


def test_the_testo_unico_texts_agree_with_the_agenzia_s_own_descriptions():
    """Where schema 1.2.4 cites the testo unico in a nature's description, the
    package cites the same articles. The rest come from the headings of the
    testo unico's articles, which name the provision each one takes over."""
    docs = _enumeration("Schema_VFPR12_v1.2.4.xsd", "NaturaType")
    expected = {
        "N1": ["art. 29"], "N2.1": ["art.15", "17-20", "art.22"], "N3.3": ["art. 50"],
        "N3.5": ["artt. 45, comma 1, lett. d)"], "N6.2": ["art. 64, comma 5"],
        "N7": ["art. 23", "149-151"],
    }
    for code, pieces in expected.items():
        for piece in pieces:
            assert piece in docs[code], (code, piece)
    tu = {n.value: n.testo_unico_reason for n in VatNature}
    assert "art. 29 " in tu["N1"]
    assert "art. 15, artt. 17-20 e 22" in tu["N2.1"]
    assert "art. 50 " in tu["N3.3"]
    assert "art. 45 c.1 lett. d " in tu["N3.5"]
    assert "art. 64 c.5 " in tu["N6.2"]


def test_every_testo_unico_text_cites_the_testo_unico_or_nothing():
    for nature in VatNature:
        old, new = nature.default_exemption_reason, nature.testo_unico_reason
        assert "633" not in new and "331" not in new and "41/95" not in new
        cites_a_law = bool(re.search(r"\bart", old))
        assert ("D.Lgs. 10/2026" in new) == cites_a_law, nature
        assert len(to_latin(new, field="RiferimentoNormativo")) <= 100
        assert "—" not in new


# ── the round trip, in both schemas ──────────────────────────────────────


@pytest.mark.parametrize("schema", BOTH)
@pytest.mark.parametrize("day", [date(2026, 12, 31), date(2027, 1, 11)])
def test_write_read_write_is_identical_in_both_schemas(schema, day):
    regime = "RF21" if schema is FatturaPASchema.V1_2_4 else "RF19"
    original = _invoice(
        date=day, seller=dataclasses.replace(SELLER, tax_regime=regime),
        lines=[LineItem("Abbonamento", Decimal("1"), Decimal("100"), Decimal("22")),
               LineItem("Corso", Decimal("1"), Decimal("80"), Decimal("0"),
                        nature=VatNature.EXEMPT),
               LineItem("Quota associativa", Decimal("1"), Decimal("20"), Decimal("0"),
                        nature=VatNature.EXCLUDED,
                        exemption_reason="Esclusa art. 29 c.1 lett. a D.Lgs. 10/2026")])
    xml = build_fattura_xml(original, schema=schema)
    assert_valid(xml, schema)
    restored = parse_invoice(xml)
    assert restored.seller.tax_regime == regime
    assert restored.date == day
    assert [ln.nature for ln in restored.lines] == [ln.nature for ln in original.lines]
    # The package's default stays a default; the caller's text comes back as written.
    assert [ln.exemption_reason for ln in restored.lines] == [
        None, None, "Esclusa art. 29 c.1 lett. a D.Lgs. 10/2026"]
    assert build_fattura_xml(restored, schema=schema) == xml


@pytest.mark.parametrize("schema", BOTH)
def test_the_maximal_invoice_survives_the_round_trip_in_both_schemas(schema):
    original = _maximal()
    xml = build_fattura_xml(original, schema=schema)
    assert_valid(xml, schema)
    restored = parse_invoice(xml)
    assert build_fattura_xml(restored, schema=schema) == xml


def test_a_custom_reference_is_no_longer_lost_on_the_way_back():
    """Before 0.12.0 the parser did not read `RiferimentoNormativo`: re-issuing a
    received invoice replaced «Esente art. 10 n. 18» with the default text."""
    text = "Esente art. 10 n. 18 DPR 633/72"
    xml = build_fattura_xml(_exempt(date(2026, 11, 2), exemption_reason=text), schema="1.2.3")
    restored = parse_invoice(xml)
    assert restored.lines[0].exemption_reason == text
    assert build_fattura_xml(restored, schema="1.2.3") == xml


# ── the advisory for texts a host stored ─────────────────────────────────


def _codes(invoice: Invoice) -> list[str]:
    return [a.code for a in invoice.check()]


def test_a_stored_text_citing_the_dpr_633_on_a_2027_document_is_flagged():
    flagged = _exempt(date(2027, 1, 4), exemption_reason="Esente art. 10 n. 20 DPR 633/72")
    advisories = [a for a in flagged.check() if a.code == "legal_reference_repealed"]
    assert len(advisories) == 1
    assert "Esente art. 37 D.Lgs. 10/2026" in advisories[0].message


@pytest.mark.parametrize(("text", "named", "now"), [
    ("Operazione effettuata ai sensi dell'art. 1, commi da 54 a 89, L. 190/2014",
     "L. 190/2014", "D.Lgs. 117/2026, artt. 232-243"),
    ("Art. 1 commi 54-89 legge 23 dicembre 2014, n. 190", "L. 190/2014", "D.Lgs. 117/2026"),
    ("Non imponibile art. 41 DL 331/1993", "DL 331/93", "D.Lgs. 10/2026"),
    ("Regime del margine art. 36 D.L. 41/95", "DL 41/95", "D.Lgs. 10/2026"),
])
def test_the_other_repealed_laws_are_flagged_with_their_replacement(text, named, now):
    """Il testo dei forfettari sta su ogni loro fattura: dal 2027 la L. 190/2014
    è abrogata per quei commi (D.Lgs. 117/2026, artt. 376 e 377)."""
    flagged = _exempt(date(2027, 1, 4), exemption_reason=text)
    message = next(a.message for a in flagged.check() if a.code == "legal_reference_repealed")
    assert named in message and now in message
    assert "legal_reference_repealed" not in _codes(_exempt(date(2026, 12, 31),
                                                            exemption_reason=text))


@pytest.mark.parametrize("text", [
    "Regime forfetario, artt. 232-243 D.Lgs. 117/2026 (ex art. 1 c. 54-89 L. 190/2014)",
    "Art. 86 D.Lgs. 117/2017",
])
def test_the_new_reference_and_the_third_sector_code_are_left_alone(text):
    assert "legal_reference_repealed" not in _codes(_exempt(date(2027, 1, 4),
                                                            exemption_reason=text))


@pytest.mark.parametrize("invoice", [
    _exempt(date(2026, 12, 31), exemption_reason="Esente art. 10 n. 20 DPR 633/72"),
    _exempt(date(2027, 1, 4)),
    _exempt(date(2027, 1, 4), exemption_reason=VatNature.EXEMPT.default_exemption_reason),
    _exempt(date(2027, 1, 4), exemption_reason="Esente art. 37 D.Lgs. 10/2026 (ex art. 10 DPR "
                                               "633/72)"),
    _exempt(date(2027, 1, 4), exemption_reason="Esente art. 37 n. 20 testo unico IVA"),
], ids=["2026", "default", "default-copied", "tu-with-ex", "testo-unico"])
def test_the_advisory_stays_quiet_where_there_is_nothing_to_change(invoice):
    assert "legal_reference_repealed" not in _codes(invoice)


# ── the simulated SdI knows the schema of the day ────────────────────────


def test_the_mock_discards_rf21_received_before_11_january():
    xml = build_fattura_xml(_rf21(), schema="1.2.4")
    before = check_sdi_file(xml, received_on=BEFORE, record=False)
    assert "00200" in [f.code for f in before.findings]
    assert any("RF21" in f.message for f in before.findings if f.code == "00200")
    after = check_sdi_file(xml, received_on=FROM, record=False)
    assert "00200" not in [f.code for f in after.findings]


def test_the_mock_writes_and_checks_for_the_day_of_its_own_clock():
    invoice = _rf21(date=date(2027, 1, 20), buyer=BUYER)
    later = MockEnvironment(clock=MockClock(datetime(2027, 2, 1, 9, tzinfo=UTC)), step=None)
    assert later.simulate(invoice).accepted
    earlier = MockEnvironment(clock=MockClock(datetime(2027, 1, 10, 9, tzinfo=UTC)), step=None)
    run = earlier.simulate(_rf21(date=date(2027, 1, 8)))
    assert [f.code for f in run.findings] == ["MOCK-NOT-RENDERED"]
    assert "RF21" in run.findings[0].message
