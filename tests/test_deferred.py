"""Fatturazione differita: quali DDT vanno insieme, ed entro quando.

La norma è l'art. 72 c.4 del testo unico IVA (D.Lgs. 10/2026), che dal 2027
riprende l'art. 21 c.4 del DPR 633/72. Ogni data attesa qui è scritta a mano,
non ricavata con lo stesso conto che si sta provando.
"""
from __future__ import annotations

import dataclasses
import random
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from einvoice import (
    Address,
    DeferredGroup,
    DeliveryLine,
    DeliveryNote,
    DocumentReference,
    DocumentType,
    Invoice,
    Party,
    build_fattura_xml,
    deferred_invoice,
    deferred_invoice_deadline,
    group_for_deferred,
    immediate_invoice_deadline,
    parse_invoice,
    takings_transmission_deadline,
    triangular_invoice_deadline,
)
from einvoice.deadlines import (
    deferred_invoice_law,
    fifteenth_of_next_month,
    immediate_invoice_law,
    takings_transmission_law,
    triangular_invoice_law,
)
from einvoice.errors import ValidationError

SELLER = Party(name="Ricambi Dimostrativi S.r.l.", vat_number="07643520567",
               address=Address("Via dell'Industria 12", "24126", "Bergamo", "BG"))
OTHER_SELLER = dataclasses.replace(SELLER, name="Ricambi Dimostrativi Due S.r.l.",
                                   vat_number="12345678903")
ALFA = Party(name="Officina Alfa S.n.c.", vat_number="09876543217", sdi_code="ABCDEFG",
             address=Address("Via Borgo Palazzo 88", "24125", "Bergamo", "BG"))
BETA = Party(name="carrozzeria Beta", vat_number="00743110157", sdi_code="ABCDEFG",
             address=Address("Via Po 2", "24121", "Bergamo", "BG"))


def _ddt(number: str, day: date, buyer: Party = ALFA, *, seller: Party = SELLER,
         priced: bool = True, lines: int = 1, **kw: object) -> DeliveryNote:
    return DeliveryNote(number, day, seller, buyer, [
        DeliveryLine(f"Articolo {number}-{i}", Decimal("2"), "PZ", f"SKU-{number}-{i}",
                     unit_price=Decimal("10") if priced else None,
                     vat_rate=Decimal("22") if priced else None)
        for i in range(1, lines + 1)], **kw)


# ── i termini ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize(("delivered", "deadline"), [
    (date(2027, 1, 11), date(2027, 2, 15)),
    (date(2027, 1, 1), date(2027, 2, 15)),
    (date(2027, 1, 31), date(2027, 2, 15)),
    (date(2026, 12, 31), date(2027, 1, 15)),       # a cavallo d'anno
    (date(2028, 1, 31), date(2028, 2, 15)),        # anno bisestile
    (date(2028, 2, 29), date(2028, 3, 15)),
])
def test_a_deferred_invoice_is_due_on_the_fifteenth_of_the_next_month(delivered, deadline):
    assert deferred_invoice_deadline(delivered) == deadline
    assert fifteenth_of_next_month(delivered) == deadline


@pytest.mark.parametrize(("delivered", "deadline"), [
    (date(2027, 1, 11), date(2027, 2, 28)),
    (date(2028, 1, 31), date(2028, 2, 29)),
    (date(2026, 12, 1), date(2027, 1, 31)),
    (date(2027, 3, 31), date(2027, 4, 30)),
])
def test_a_triangular_one_has_the_whole_next_month(delivered, deadline):
    assert triangular_invoice_deadline(delivered) == deadline


@pytest.mark.parametrize(("performed", "deadline"), [
    (date(2027, 1, 11), date(2027, 1, 23)),
    (date(2026, 12, 28), date(2027, 1, 9)),
    (date(2028, 2, 20), date(2028, 3, 3)),
])
def test_an_immediate_invoice_has_twelve_days(performed, deadline):
    assert immediate_invoice_deadline(performed) == deadline


@pytest.mark.parametrize(("day", "deadline"), [
    (date(2026, 12, 23), date(2027, 1, 4)),
    (date(2027, 2, 27), date(2027, 3, 11)),
    (datetime(2026, 12, 23, 19, 40, tzinfo=UTC), date(2027, 1, 4)),
])
def test_the_takings_of_a_day_are_sent_within_twelve_days(day, deadline):
    """Il registratore li tiene in memoria quando manca la rete: dopo dodici giorni
    l'invio è tardivo."""
    assert takings_transmission_deadline(day) == deadline
    assert type(takings_transmission_deadline(day)) is date


def test_the_law_of_the_takings_moves_into_the_new_code_in_2027():
    assert takings_transmission_law(date(2026, 12, 31)) == "art. 2 c.6-ter D.Lgs. 127/2015"
    assert takings_transmission_law(date(2027, 1, 1)) == "art. 82 c.9 D.Lgs. 10/2026"


def test_a_timestamp_is_the_day_it_falls_on():
    """L'ora di partenza del trasporto è un ``datetime``, ed è un ``date`` per Python."""
    left = datetime(2027, 1, 31, 23, 59, tzinfo=UTC)
    assert deferred_invoice_deadline(left) == date(2027, 2, 15)
    assert immediate_invoice_deadline(left) == date(2027, 2, 12)
    assert type(immediate_invoice_deadline(left)) is date


def test_the_law_cited_is_the_one_in_force_on_the_date_of_the_document():
    before, after = date(2026, 12, 31), date(2027, 1, 1)
    assert immediate_invoice_law(before) == "art. 21 c.4 DPR 633/72"
    assert immediate_invoice_law(after) == "art. 72 c.4 D.Lgs. 10/2026"
    assert deferred_invoice_law(before) == "art. 21 c.4 lett. a DPR 633/72"
    assert deferred_invoice_law(after) == "art. 72 c.4 lett. a D.Lgs. 10/2026"
    assert triangular_invoice_law(before) == "art. 21 c.4 lett. b DPR 633/72"
    assert triangular_invoice_law(after) == "art. 72 c.4 lett. b D.Lgs. 10/2026"


# ── i rilievi di check() ───────────────────────────────────────────────────


def _codes(invoice: Invoice) -> set[str]:
    return {a.code for a in invoice.check()}


def test_the_last_day_is_still_on_time():
    notes = [_ddt("1", date(2027, 1, 11))]
    assert "deferred_late" not in _codes(deferred_invoice(notes, number="1", date=date(2027, 2, 15)))
    late = deferred_invoice(notes, number="1", date=date(2027, 2, 16))
    message = next(a.message for a in late.check() if a.code == "deferred_late")
    assert "15/02/2027" in message and "art. 72 c.4 lett. a D.Lgs. 10/2026" in message


def test_a_triangular_invoice_is_not_late_on_the_sixteenth():
    """Fino a 0.12.1 una TD25 era misurata sul 15, che è il termine della TD24:
    una fattura del 20 risultava in ritardo e non lo era."""
    notes = [_ddt("1", date(2027, 1, 11))]

    def dated(day: date) -> Invoice:
        return deferred_invoice(notes, number="1", date=day,
                                document_type=DocumentType.DEFERRED_INVOICE_TRIANGULAR)

    assert "deferred_late" not in _codes(dated(date(2027, 2, 20)))
    assert "deferred_late" not in _codes(dated(date(2027, 2, 28)))
    message = next(a.message for a in dated(date(2027, 3, 1)).check() if a.code == "deferred_late")
    assert "28/02/2027" in message and "lett. b" in message


def _immediate(day: date, *, seller: Party = SELLER) -> Invoice:
    invoice = deferred_invoice([_ddt("7/A", date(2027, 1, 11), seller=seller)], number="1", date=day)
    invoice.document_type = DocumentType.INVOICE
    return invoice


def test_month_end_billing_as_an_ordinary_invoice_is_pointed_out():
    assert "immediate_late" not in _codes(_immediate(date(2027, 1, 23)))
    message = next(a.message for a in _immediate(date(2027, 1, 31)).check()
                   if a.code == "immediate_late")
    for piece in ("TD01", "7/A", "11/01/2027", "23/01/2027", "art. 72 c.4 D.Lgs. 10/2026", "TD24"):
        assert piece in message
    # La stessa data, come differita, è in regola.
    group = group_for_deferred([_ddt("7/A", date(2027, 1, 11))])[0]
    assert not {"immediate_late", "deferred_late"} & _codes(
        group.to_invoice(number="1", date=date(2027, 1, 31)))


def test_the_twelve_days_are_an_italian_rule():
    german = Party(name="Teile GmbH", vat_number="DE136695976", country_code="DE",
                   address=Address("Hauptstr. 1", "10115", "Berlin", country="DE"))
    assert "immediate_late" not in _codes(_immediate(date(2027, 1, 31), seller=german))


# ── quali DDT vanno insieme ────────────────────────────────────────────────


def _month() -> list[DeliveryNote]:
    return [
        _ddt("9", date(2027, 1, 8)), _ddt("10", date(2027, 1, 8)), _ddt("2", date(2027, 1, 4)),
        _ddt("3", date(2027, 1, 5), BETA), _ddt("20", date(2027, 2, 1)),
        _ddt("4", date(2026, 12, 30)), _ddt("5", date(2027, 1, 5), currency="CHF"),
        _ddt("6", date(2027, 1, 5), seller=OTHER_SELLER),
    ]


def _shape(groups: list[DeferredGroup]) -> list[tuple]:
    return [(g.period_start, g.buyer.name, g.seller.name[-10:], g.currency,
             [n.number for n in g.notes]) for g in groups]


def test_one_group_per_seller_buyer_currency_and_month():
    january = date(2027, 1, 1)
    assert _shape(group_for_deferred(_month())) == [
        (date(2026, 12, 1), "Officina Alfa S.n.c.", "ivi S.r.l.", "EUR", ["4"]),
        # Il mese più vecchio, poi il cliente per nome, senza badare alle maiuscole.
        (january, "carrozzeria Beta", "ivi S.r.l.", "EUR", ["3"]),
        (january, "Officina Alfa S.n.c.", "ivi S.r.l.", "CHF", ["5"]),
        # Dentro il gruppo per data, poi il 9 prima del 10.
        (january, "Officina Alfa S.n.c.", "ivi S.r.l.", "EUR", ["2", "9", "10"]),
        (january, "Officina Alfa S.n.c.", "Due S.r.l.", "EUR", ["6"]),
        (date(2027, 2, 1), "Officina Alfa S.n.c.", "ivi S.r.l.", "EUR", ["20"]),
    ]


def test_the_order_does_not_depend_on_the_order_of_arrival():
    expected = _shape(group_for_deferred(_month()))
    shuffled = _month()
    for seed in range(20):
        random.Random(seed).shuffle(shuffled)
        assert _shape(group_for_deferred(shuffled)) == expected


def test_a_group_says_its_month_and_its_deadline():
    group = group_for_deferred([_ddt("1", date(2028, 2, 10)), _ddt("2", date(2028, 2, 29))])[0]
    assert (group.period_start, group.period_end) == (date(2028, 2, 1), date(2028, 2, 29))
    assert group.issue_by == date(2028, 3, 15)
    assert group.buyer is group.notes[0].buyer
    with pytest.raises(dataclasses.FrozenInstanceError):
        group.issue_by = date(2030, 1, 1)


def test_every_group_is_accepted_as_it_is():
    for group in group_for_deferred(_month()):
        invoice = deferred_invoice(group.notes, number="1", date=group.issue_by)
        assert not {"deferred_late", "deferred_mixed_months", "deferred_before_delivery"} \
            & _codes(invoice)
        assert [r.doc_id for r in invoice.references] == [n.number for n in group.notes]
        assert invoice == group.to_invoice(number="1", date=group.issue_by)


def test_the_customer_is_its_vat_number_not_its_spelling():
    renamed = dataclasses.replace(ALFA, name="OFFICINA ALFA SNC", vat_number="IT 09876543217")
    person = Party(name="Mario Rossi", tax_code="RSSMRA80A01F205X", address=ALFA.address)
    same_person = dataclasses.replace(person, name="Rossi Mario", tax_code="rssmra80a01f205x")
    groups = group_for_deferred([
        _ddt("1", date(2027, 1, 4)), _ddt("2", date(2027, 1, 5), renamed),
        _ddt("3", date(2027, 1, 4), person), _ddt("4", date(2027, 1, 5), same_person)])
    assert sorted([n.number for n in g.notes] for g in groups) == [["1", "2"], ["3", "4"]]


def test_a_group_knows_whether_it_can_be_billed_without_a_price_list():
    notes = [_ddt("1", date(2027, 1, 4)), _ddt("2", date(2027, 1, 5), priced=False)]
    group = group_for_deferred(notes)[0]
    assert not group.priced and group_for_deferred(notes[:1])[0].priced
    with pytest.raises(ValidationError, match="DDT 2, riga 1"):
        group.to_invoice(number="1", date=date(2027, 1, 31))
    invoice = group.to_invoice(number="1", date=date(2027, 1, 31),
                               pricing=lambda line: (Decimal("5"), Decimal("22")))
    assert invoice.taxable_total() == Decimal("30.00")


def test_nothing_in_nothing_out():
    assert group_for_deferred([]) == []
    assert group_for_deferred(iter([])) == []


def test_the_same_note_twice_is_refused():
    with pytest.raises(ValidationError, match="DDT 1 del 04/01/2027 compare due volte"):
        group_for_deferred([_ddt("1", date(2027, 1, 4)), _ddt("1", date(2027, 1, 4))])
    # Lo stesso numero di un'altra serie, o di un altro anno, è un altro DDT.
    assert len(group_for_deferred([_ddt("1", date(2026, 1, 4)), _ddt("1", date(2027, 1, 4))])) == 2


def test_only_the_calendar_month_is_a_period_the_law_knows():
    with pytest.raises(ValidationError, match="mese solare"):
        group_for_deferred([_ddt("1", date(2027, 1, 4))], by="week")


# ── ciò che la fattura cita ────────────────────────────────────────────────


def _order(number: str, day: date | None = None, lines: list[int] | None = None) -> DocumentReference:
    return DocumentReference("order", number, day, lines or [])


def test_the_order_of_a_delivery_note_cites_the_lines_of_that_note():
    """Fino a 0.12.1 l'ordine portato da un DDT finiva sulla fattura senza numeri
    di riga, che in FatturaPA vuol dire «tutto il documento»: due ordini diversi
    risultavano tutti e due riferiti a ogni riga."""
    invoice = deferred_invoice([
        _ddt("1", date(2027, 1, 4), lines=2, references=[_order("OC-1", date(2027, 1, 2))]),
        _ddt("2", date(2027, 1, 5), lines=1, references=[_order("OC-2")]),
        _ddt("3", date(2027, 1, 6), lines=2, references=[_order("OC-1")]),
    ], number="1", date=date(2027, 1, 31))
    cited = {r.doc_id: (r.kind, r.date, r.line_numbers) for r in invoice.references}
    assert cited == {
        "1": ("ddt", date(2027, 1, 4), [1, 2]), "2": ("ddt", date(2027, 1, 5), [3]),
        "3": ("ddt", date(2027, 1, 6), [4, 5]),
        "OC-1": ("order", date(2027, 1, 2), [1, 2, 4, 5]), "OC-2": ("order", None, [3])}
    read = parse_invoice(build_fattura_xml(invoice))
    assert {(r.kind, r.doc_id, tuple(r.line_numbers)) for r in read.references} == {
        (r.kind, r.doc_id, tuple(r.line_numbers)) for r in invoice.references}


def test_an_order_for_one_line_of_the_note_cites_that_line_of_the_invoice():
    invoice = deferred_invoice([
        _ddt("1", date(2027, 1, 4), lines=3),
        _ddt("2", date(2027, 1, 5), lines=3, references=[_order("OC-9", lines=[2, 7])]),
    ], number="1", date=date(2027, 1, 31))
    assert next(r for r in invoice.references if r.kind == "order").line_numbers == [5]


def test_an_order_that_covers_everything_has_no_line_numbers():
    invoice = deferred_invoice([
        _ddt(str(n), date(2027, 1, 4), references=[_order("OC-1")]) for n in (1, 2)
    ], number="1", date=date(2027, 1, 31))
    assert next(r for r in invoice.references if r.kind == "order").line_numbers == []


def test_the_notes_are_listed_as_a_person_counts():
    invoice = deferred_invoice([_ddt(n, date(2027, 1, 4)) for n in ("A/10", "A/9", "A/100")],
                               number="1", date=date(2027, 1, 31))
    assert [r.doc_id for r in invoice.references] == ["A/9", "A/10", "A/100"]
    assert [ln.article_code for ln in invoice.lines] == ["SKU-A/9-1", "SKU-A/10-1", "SKU-A/100-1"]


def test_grouping_leaves_the_notes_as_they_were():
    notes = _month()
    before = [dataclasses.asdict(n) for n in notes]
    for group in group_for_deferred(notes):
        group.to_invoice(number="1", date=group.issue_by).lines.clear()
    assert [dataclasses.asdict(n) for n in notes] == before
