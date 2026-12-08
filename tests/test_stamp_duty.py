"""L'imposta di bollo: i criteri con cui l'Agenzia compone l'elenco B, alla lettera.

Fonte: Agenzia delle Entrate, «L'imposta di bollo sulle fatture elettroniche»,
guida aggiornata a giugno 2026, capitolo 2: somma dei PrezzoTotale oltre 77,47
euro; natura N2.1, N2.2, N3.5, N3.6 o N4; nessun codice NB1/NB2/NB3; esclusi
TD16–TD19 e TD28, i regimi RF05–RF11, i documenti con codice XXXXXXX; 2 euro
per fattura, qualunque sia ImportoBollo.
"""
from __future__ import annotations

import dataclasses
from datetime import date
from decimal import Decimal

import pytest
from lxml import etree

from einvoice import (
    STAMP_DUTY_AMOUNT,
    STAMP_DUTY_THRESHOLD,
    Address,
    DocumentReference,
    DocumentType,
    Invoice,
    LineItem,
    ManagementData,
    Party,
    StampDutyExemption,
    VatNature,
    apply_stamp_duty,
    assess_stamp_duty,
    build_fattura_xml,
    parse_invoice,
)
from test_fatturapa_schema import SCHEMA

SELLER = Party(name="Studio Medico Srl", vat_number="07643520567",
               address=Address("Via Roma 1", "20100", "Milano", "MI"))
BUYER = Party(name="Mario Rossi", tax_code="RSSMRA80A01F205X",
              address=Address("Via Verdi 9", "00100", "Roma", "RM"))
EXEMPT = VatNature.EXEMPT


def _invoice(*lines: LineItem, **kw) -> Invoice:
    base: dict = {
        "number": "5/2026", "date": date(2026, 5, 4), "seller": SELLER, "buyer": BUYER,
        "lines": list(lines) or [LineItem("Visita", Decimal("1"), Decimal("100"),
                                          Decimal("0"), nature=EXEMPT)],
    }
    base.update(kw)
    return Invoice(**base)


def _exempt(amount: str, nature: VatNature = EXEMPT) -> LineItem:
    return LineItem("Prestazione", Decimal("1"), Decimal(amount), Decimal("0"), nature=nature)


def _codes(invoice: Invoice) -> list[str]:
    return [a.code for a in invoice.check()]


def test_the_threshold_is_strictly_above_77_47():
    assert (Decimal("77.47"), Decimal("2.00")) == (STAMP_DUTY_THRESHOLD, STAMP_DUTY_AMOUNT)
    assert assess_stamp_duty(_invoice(_exempt("77.47"))).due is False
    assert assess_stamp_duty(_invoice(_exempt("77.47"))).reason == "below_threshold"
    verdict = assess_stamp_duty(_invoice(_exempt("77.48")))
    assert verdict.due is True and verdict.amount == Decimal("2.00")


@pytest.mark.parametrize("nature", [VatNature.NOT_SUBJECT_ART7, VatNature.NOT_SUBJECT,
                                    VatNature.NOT_TAXABLE_DECLARATION_INTENT,
                                    VatNature.NOT_TAXABLE_OTHER, VatNature.EXEMPT])
def test_the_natures_that_trigger_it(nature):
    assert assess_stamp_duty(_invoice(_exempt("100", nature))).due is True


@pytest.mark.parametrize("nature", [VatNature.EXCLUDED, VatNature.NOT_TAXABLE_EXPORT,
                                    VatNature.NOT_TAXABLE, VatNature.NOT_TAXABLE_SAN_MARINO,
                                    VatNature.NOT_TAXABLE_EXPORT_ASSIMILATED, VatNature.MARGIN,
                                    VatNature.REVERSE_CHARGE_CONSTRUCTION_SUB,
                                    VatNature.VAT_PAID_OTHER_EU])
def test_the_natures_the_agency_does_not_integrate(nature):
    verdict = assess_stamp_duty(_invoice(_exempt("500", nature)))
    assert verdict.due is False and verdict.reason == "no_qualifying_nature"
    assert not verdict.agency_lists


def test_a_credit_note_is_assessed_like_an_invoice():
    note = _invoice(_exempt("100"), document_type=DocumentType.CREDIT_NOTE,
                    references=[DocumentReference("invoice", "4/2026", date(2026, 5, 1))])
    assert assess_stamp_duty(note).due is True


@pytest.mark.parametrize("doc_type", ["TD16", "TD17", "TD18", "TD19", "TD28"])
def test_the_integrations_are_excluded(doc_type):
    invoice = _invoice(_exempt("500"), document_type=DocumentType(doc_type))
    assert assess_stamp_duty(invoice).reason == "excluded_document_type"


@pytest.mark.parametrize("regime", ["RF05", "RF06", "RF07", "RF08", "RF09", "RF10", "RF11"])
def test_the_excluded_regimes(regime):
    seller = dataclasses.replace(SELLER, tax_regime=regime)
    assert assess_stamp_duty(_invoice(_exempt("500"), seller=seller)).reason == "excluded_regime"


@pytest.mark.parametrize("code", list(StampDutyExemption))
def test_an_nb_code_on_a_line_says_it_is_not_due(code):
    line = _exempt("500")
    line.management_data.append(code.as_management_data())
    verdict = assess_stamp_duty(_invoice(line))
    assert verdict.due is False and verdict.reason == "exemption_code"


def test_a_foreign_recipient_is_left_to_the_caller():
    foreign = Party(name="Client GmbH", vat_number="DE136695976", country_code="DE",
                    address=Address("Hauptstr. 1", "10115", "Berlin", country="DE"))
    verdict = assess_stamp_duty(_invoice(_exempt("500", VatNature.NOT_SUBJECT_ART7),
                                         buyer=foreign))
    assert verdict.due is None and verdict.reason == "foreign_recipient"
    assert not verdict.agency_lists


def test_a_mixed_invoice_counts_every_line_as_the_agency_does():
    """«vengono considerati tutti gli importi presenti nei campi Prezzo totale»:
    50 esenti + 200 con IVA supera la soglia per l'Agenzia, non per le sole
    righe senza IVA. Lo decide il chiamante; l'Agenzia la mette in elenco B."""
    mixed = _invoice(_exempt("50"), LineItem("Certificato", Decimal("1"), Decimal("200"),
                                             Decimal("22")))
    verdict = assess_stamp_duty(mixed)
    assert verdict.due is None and verdict.reason == "mixed_below_threshold"
    assert verdict.total_base == Decimal("250.00") and verdict.exempt_base == Decimal("50.00")
    assert verdict.agency_lists
    assert "stamp_duty_listed_by_agency" in _codes(mixed)
    assert assess_stamp_duty(_invoice(_exempt("80"), LineItem(
        "Certificato", Decimal("1"), Decimal("200"), Decimal("22")))).due is True


def test_the_simplified_invoice_uses_the_vat_inclusive_amounts():
    simplified = _invoice(
        LineItem("Visita", Decimal("1"), Decimal("70"), Decimal("0"), nature=EXEMPT),
        LineItem("Referto", Decimal("1"), Decimal("10"), Decimal("22")),
        document_type=DocumentType.SIMPLIFIED_INVOICE)
    verdict = assess_stamp_duty(simplified)
    assert verdict.total_base == Decimal("82.20")      # 70 + 12,20
    assert verdict.due is None                          # 70 di righe esenti, sotto soglia


# ── applicarlo ─────────────────────────────────────────────────────────────


def test_apply_writes_the_virtual_stamp_when_due():
    stamped = apply_stamp_duty(_invoice())
    assert stamped.stamp_duty == Decimal("2.00")
    xml = build_fattura_xml(stamped)
    assert SCHEMA.validate(etree.fromstring(xml)), SCHEMA.error_log
    root = etree.fromstring(xml)
    assert root.findtext(".//DatiBollo/BolloVirtuale") == "SI"
    assert parse_invoice(xml).stamp_duty == Decimal("2.00")
    assert apply_stamp_duty(_invoice(_exempt("10"))).stamp_duty is None


def test_the_recharge_is_a_line_whose_nature_the_caller_chooses():
    stamped = apply_stamp_duty(_invoice(), recharge_nature=VatNature.EXCLUDED)
    recharge = stamped.lines[-1]
    assert (recharge.description, recharge.unit_price, recharge.vat_rate, recharge.nature) == (
        "Addebito imposta di bollo", Decimal("2.00"), Decimal("0"), VatNature.EXCLUDED)
    # 100 + 2 di riga: il bollo dichiarato non è un importo. Fino alla 0.12.0
    # questa prova diceva 104.00, i 2 euro contati due volte.
    assert stamped.total_document() == Decimal("102.00")
    xml = build_fattura_xml(stamped)
    assert SCHEMA.validate(etree.fromstring(xml)), SCHEMA.error_log
    assert parse_invoice(xml).lines[-1].nature is VatNature.EXCLUDED


def test_applying_twice_adds_nothing():
    once = apply_stamp_duty(_invoice(), recharge_nature=VatNature.EXCLUDED)
    twice = apply_stamp_duty(once, recharge_nature=VatNature.EXCLUDED)
    assert len(twice.lines) == len(once.lines)


def test_undecided_cases_are_applied_only_on_request():
    mixed = _invoice(_exempt("50"), LineItem("Certificato", Decimal("1"), Decimal("200"),
                                             Decimal("22")))
    assert apply_stamp_duty(mixed).stamp_duty is None
    assert apply_stamp_duty(mixed, undecided=True).stamp_duty == Decimal("2.00")


# ── i rilievi di check() ───────────────────────────────────────────────────


def test_missing_stamp_is_a_finding_and_a_present_one_is_not():
    assert "stamp_duty_missing" in _codes(_invoice())
    assert "stamp_duty_missing" not in _codes(apply_stamp_duty(_invoice()))


def test_a_stamp_without_a_reason_is_a_finding():
    """Elenco A is not editable: a stamp declared for nothing is 2 euro paid."""
    assert "stamp_duty_not_due" in _codes(_invoice(_exempt("50"), stamp_duty=Decimal("2")))
    taxed = _invoice(LineItem("Vino", Decimal("1"), Decimal("200"), Decimal("22")),
                     stamp_duty=Decimal("2"))
    assert "stamp_duty_not_due" in _codes(taxed)


def test_an_amount_other_than_two_euro_is_a_finding():
    assert "stamp_duty_amount" in _codes(_invoice(stamp_duty=Decimal("16")))
    assert "stamp_duty_amount" not in _codes(_invoice(stamp_duty=Decimal("2.00")))


def test_nothing_to_say_on_an_invoice_with_vat():
    taxed = _invoice(LineItem("Vino", Decimal("1"), Decimal("200"), Decimal("22")))
    assert not [c for c in _codes(taxed) if c.startswith("stamp_duty")]


def test_the_nb_codes_are_written_as_tipo_dato():
    line = _exempt("500")
    line.management_data.append(ManagementData(StampDutyExemption.THIRD_SECTOR.value))
    xml = build_fattura_xml(_invoice(line))
    assert SCHEMA.validate(etree.fromstring(xml)), SCHEMA.error_log
    assert etree.fromstring(xml).findtext(".//AltriDatiGestionali/TipoDato") == "NB2"
    assert assess_stamp_duty(parse_invoice(xml)).reason == "exemption_code"


@pytest.mark.parametrize("regime", ["RF19", "RF21"])
def test_rf21_is_assessed_like_rf19(regime):
    """RF21 (forfetario di ODV e APS, art. 86 D.Lgs. 117/2017, dall'11/01/2027)
    è il regime «ad hoc» che l'Agenzia aspettava: fino ad allora quegli enti
    usavano RF19 con natura N2.2 (FAQ «Compilazione della fattura elettronica»,
    agenziaentrate.gov.it, letta l'08/12/2026). I criteri dell'elenco B escludono
    solo RF05–RF11: RF21 resta fuori dall'esclusione come RF19, e il bollo dipende
    dalla natura e dall'importo; l'esenzione del Terzo settore (art. 82 c.5
    D.Lgs. 117/2017) si dichiara con NB2."""
    seller = dataclasses.replace(SELLER, tax_regime=regime)
    invoice = _invoice(_exempt("100", VatNature.NOT_SUBJECT), seller=seller,
                       date=date(2027, 1, 12))
    assert assess_stamp_duty(invoice).due is True
    invoice.lines[0].management_data = [ManagementData("NB2")]
    assert assess_stamp_duty(invoice).due is False
