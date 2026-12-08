"""Le note di variazione: il motivo come dato, e i rilievi che la legge permette.

Fonte: art. 26 DPR 633/72, dal 1° gennaio 2027 art. 92 del testo unico IVA
(D.Lgs. 10/2026, art. 171), letto su Normattiva l'8 dicembre 2026.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from einvoice import (
    Address,
    DocumentReference,
    DocumentType,
    Invoice,
    LineItem,
    Party,
    VariationReason,
    VatNature,
    build_fattura_xml,
    invoice_from_json,
    invoice_to_json,
    parse_invoice,
    translate,
)
from einvoice.i18n import LOCALES
from einvoice.variations import one_year_after

SELLER = Party(name="Hotel Srl", vat_number="07643520567",
               address=Address("Via Roma 1", "20100", "Milano", "MI"))
BUYER = Party(name="Agenzia Spa", vat_number="09876543217", sdi_code="ABCDEFG",
              address=Address("Via Verdi 9", "00100", "Roma", "RM"))
ORIGINAL = date(2025, 3, 10)


def _note(reason: VariationReason | None, day: date, *, vat: bool = True,
          document_type: DocumentType = DocumentType.CREDIT_NOTE, **kw) -> Invoice:
    line = (LineItem("Riduzione prezzo", Decimal("1"), Decimal("100"), Decimal("22")) if vat
            else LineItem("Riduzione prezzo", Decimal("1"), Decimal("100"), Decimal("0"),
                          nature=VatNature.NOT_SUBJECT))
    base: dict = {
        "number": "NC-1/2026", "date": day, "seller": SELLER, "buyer": BUYER, "lines": [line],
        "document_type": document_type, "variation": reason,
        "references": [DocumentReference("invoice", "33/2025", ORIGINAL)],
    }
    base.update(kw)
    return Invoice(**base)


def _codes(invoice: Invoice) -> list[str]:
    return [a.code for a in invoice.check() if a.code.startswith("variation")]


@pytest.mark.parametrize("reason", [VariationReason.LATER_AGREEMENT,
                                    VariationReason.INVOICING_ERROR])
def test_after_one_year_the_vat_of_these_reasons_cannot_be_reduced(reason):
    assert _codes(_note(reason, date(2026, 3, 10))) == []           # l'ultimo giorno utile
    assert _codes(_note(reason, date(2026, 3, 11))) == ["variation_after_one_year"]
    # Senza IVA la nota non storna imposta: nulla da dire.
    assert _codes(_note(reason, date(2026, 3, 11), vat=False)) == []


@pytest.mark.parametrize("reason", [VariationReason.NULLITY, VariationReason.ANNULMENT,
                                    VariationReason.REVOCATION, VariationReason.TERMINATION,
                                    VariationReason.RESCISSION,
                                    VariationReason.CONTRACTUAL_DISCOUNT])
def test_the_other_reasons_have_no_one_year_limit(reason):
    assert _codes(_note(reason, date(2028, 1, 1))) == []


def test_without_a_dated_link_there_is_nothing_to_measure():
    undated = _note(VariationReason.LATER_AGREEMENT, date(2027, 1, 1),
                    references=[DocumentReference("invoice", "33/2025")])
    assert _codes(undated) == []


def test_the_most_recent_linked_invoice_sets_the_limit():
    two = _note(VariationReason.LATER_AGREEMENT, date(2026, 4, 1), references=[
        DocumentReference("invoice", "33/2025", ORIGINAL),
        DocumentReference("invoice", "40/2025", date(2025, 6, 1))])
    assert _codes(two) == []


def test_the_29th_of_february_ends_on_the_28th():
    assert one_year_after(date(2024, 2, 29)) == date(2025, 2, 28)
    assert one_year_after(date(2025, 3, 10)) == date(2026, 3, 10)


@pytest.mark.parametrize("reason", [VariationReason.INSOLVENCY,
                                    VariationReason.FAILED_ENFORCEMENT])
def test_unpaid_notes_count_from_the_procedure(reason):
    early = _note(reason, date(2026, 5, 1), variation_event_date=date(2026, 6, 15))
    assert _codes(early) == ["variation_before_event"]
    on_time = _note(reason, date(2026, 6, 15), variation_event_date=date(2026, 6, 15))
    assert _codes(on_time) == []
    # Senza la data della procedura non si può misurare.
    assert _codes(_note(reason, date(2026, 5, 1))) == []


def test_the_reason_must_agree_with_the_direction():
    debit = _note(VariationReason.TERMINATION, date(2026, 1, 5),
                  document_type=DocumentType.DEBIT_NOTE)
    assert _codes(debit) == ["variation_direction"]
    credit = _note(VariationReason.INCREASE, date(2026, 1, 5))
    assert _codes(credit) == ["variation_direction"]
    assert _codes(_note(VariationReason.INCREASE, date(2026, 1, 5),
                        document_type=DocumentType.DEBIT_NOTE)) == []


def test_a_reason_on_an_invoice_is_a_finding():
    invoice = _note(VariationReason.LATER_AGREEMENT, date(2026, 1, 5),
                    document_type=DocumentType.INVOICE, references=[])
    assert _codes(invoice) == ["variation_not_a_correction"]


def test_without_a_reason_nothing_changes():
    assert _codes(_note(None, date(2027, 1, 1))) == []


def test_the_reason_is_never_blocking():
    late = _note(VariationReason.LATER_AGREEMENT, date(2027, 1, 1))
    late.validate()
    build_fattura_xml(late)


def test_the_reason_travels_in_json_not_in_the_xml():
    """No FatturaPA element carries it: it is the issuer's knowledge, kept with
    the document (docs/PARSING.md lists it among the fields of no format)."""
    note = _note(VariationReason.INSOLVENCY, date(2026, 6, 20),
                 variation_event_date=date(2026, 6, 15))
    assert invoice_from_json(invoice_to_json(note)) == note
    assert parse_invoice(build_fattura_xml(note)).variation is None


def test_the_reason_knows_its_rule():
    assert VariationReason.INSOLVENCY.buyer_registers is False
    assert VariationReason.TERMINATION.buyer_registers is True
    assert "c.3-bis lett. a" in VariationReason.INSOLVENCY.legal_reference
    assert "art. 92 c.3" in VariationReason.LATER_AGREEMENT.legal_reference
    assert not VariationReason.INCREASE.reduces


@pytest.mark.parametrize("reason", list(VariationReason))
def test_every_reason_has_a_label_in_every_language(reason):
    key = f"variation_reason.{reason.value}"
    labels = {translate(key, locale) for locale in LOCALES}
    assert key not in labels and len(labels) > 20
