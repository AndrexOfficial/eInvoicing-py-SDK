"""Le note di credito di una fattura non la superano mai, e dicono la cifra chiesta.

Fino alla 0.11 ``credit_note_for(amount=…)`` diceva «il valore più vicino»: su
una fattura a due aliquote uno storno su quattro usciva di un centesimo diverso
(100,00 chiesti, 100,01 nella nota) e, quando il centesimo cadeva dalla parte
sbagliata sull'ultimo storno, la nota superava il residuo. I due prodotti lo
aggiravano ciascuno per conto suo. Qui si prova che l'SDK lo fa da sé, e che con
la storia delle note la somma non supera la fattura in soldi, per aliquota
(imponibile e imposta) e per riga.
"""
from __future__ import annotations

import random
from datetime import date
from decimal import Decimal

import pytest
from lxml import etree

from einvoice import (
    Address,
    AllowanceCharge,
    CommercialDocument,
    DocumentReference,
    DocumentType,
    Invoice,
    LineItem,
    Party,
    ReceiptPayment,
    ValidationError,
    advance_invoice,
    balance_invoice,
    build_fattura_xml,
    credit_balance,
    credit_note_for,
    debit_note_for,
    invoice_from_receipt,
    parse_invoice,
)
from einvoice.mock import check_sdi_file
from test_fatturapa_schema import SCHEMA, SIMPLIFIED_SCHEMA

SELLER = Party(name="Trattoria Da Mario Srl", vat_number="07643520567",
               address=Address("Via Roma 1", "20100", "Milano", "MI"))
BUYER = Party(name="Cliente Spa", vat_number="09876543217", sdi_code="ABCDEFG",
              address=Address("Via Verdi 9", "00100", "Roma", "RM"))
DAY = date(2026, 12, 1)
LATER = date(2026, 12, 15)


def _invoice(**overrides) -> Invoice:
    fields = {
        "number": "10/2026", "date": DAY, "seller": SELLER, "buyer": BUYER,
        "lines": [LineItem("Menu degustazione", 3, Decimal("45.45"), 10),
                  LineItem("Vino", 2, Decimal("18.03"), 22),
                  LineItem("Caffè", 3, Decimal("0.335"), 22)],
    }
    fields.update(overrides)
    return Invoice(**fields)


def _clean(note: Invoice) -> None:
    """Passa lo schema ufficiale e i controlli di SdI rifatti sul file."""
    xml = build_fattura_xml(note)
    schema = SIMPLIFIED_SCHEMA if note.document_type.is_simplified else SCHEMA
    assert schema.validate(etree.fromstring(xml)), schema.error_log
    findings = check_sdi_file(xml, received_on=date(2026, 12, 31)).findings
    assert findings == [], [str(f) for f in findings]


def _never_past(invoice: Invoice, notes: list[Invoice]) -> None:
    """La somma delle note non supera la fattura: soldi, imponibile e IVA per aliquota."""
    assert sum((n.total_document() for n in notes), Decimal("0")) <= invoice.total_document()
    invoiced = {(s.vat_rate, s.nature): s for s in invoice.vat_summary()}
    credited: dict = {}
    for note in notes:
        for s in note.vat_summary():
            t, x = credited.get((s.vat_rate, s.nature), (Decimal("0"), Decimal("0")))
            credited[(s.vat_rate, s.nature)] = (t + s.taxable, x + s.tax)
    for key, (taxable, tax) in credited.items():
        assert taxable <= invoiced[key].taxable, (key, taxable, invoiced[key].taxable)
        assert tax <= invoiced[key].tax, (key, tax, invoiced[key].tax)


# ── la cifra chiesta, al centesimo ─────────────────────────────────────────


def test_a_credit_by_amount_says_the_amount_asked_to_the_cent():
    """Il difetto della 0.11: su due aliquote una cifra su quattro usciva diversa."""
    invoice = _invoice()
    asked = [Decimal(c) / 100 for c in range(1, int(invoice.total_document() * 100) + 1, 7)]
    missed = [a for a in asked
              if credit_note_for(invoice, number="NC-1", date=LATER, amount=a).total_document() != a]
    assert missed == []


def test_the_cent_goes_into_the_rounding_and_the_file_still_passes():
    invoice = _invoice()
    note = credit_note_for(invoice, number="NC-1", date=LATER, amount="100.00")
    assert note.total_document() == Decimal("100.00")
    _clean(note)
    restored = parse_invoice(build_fattura_xml(note))
    assert restored.rounding == note.rounding
    assert restored.total_document() == Decimal("100.00")


def test_partial_credits_by_amount_end_exactly_on_the_invoice():
    invoice = _invoice()
    notes: list[Invoice] = []
    for i, amount in enumerate(["40.00", "33.33", "50.01"], start=1):
        notes.append(credit_note_for(invoice, number=f"NC-{i}", date=LATER, amount=amount,
                                     already_credited=notes))
        assert notes[-1].total_document() == Decimal(amount)
    rest = credit_note_for(invoice, number="NC-9", date=LATER, already_credited=notes)
    notes.append(rest)
    assert sum(n.total_document() for n in notes) == invoice.total_document()
    _never_past(invoice, notes)
    _clean(rest)
    assert credit_balance(invoice, notes).fully_credited
    with pytest.raises(ValidationError, match="già stornata per intero"):
        credit_note_for(invoice, number="NC-10", date=LATER, amount="0.01", already_credited=notes)


def test_a_credit_past_what_is_left_is_refused():
    invoice = _invoice()
    first = credit_note_for(invoice, number="NC-1", date=LATER, amount="150.00")
    left = credit_balance(invoice, [first]).total
    assert left == invoice.total_document() - Decimal("150.00")
    with pytest.raises(ValidationError, match="supera il residuo"):
        credit_note_for(invoice, number="NC-2", date=LATER, amount=left + Decimal("0.01"),
                        already_credited=[first])
    exact = credit_note_for(invoice, number="NC-2", date=LATER, amount=left, already_credited=[first])
    assert exact.total_document() == left
    _never_past(invoice, [first, exact])


@pytest.mark.parametrize("seed", range(25))
def test_any_sequence_of_credits_never_passes_the_invoice(seed):
    """Note per importo, per righe e «il resto», in un ordine qualunque."""
    rng = random.Random(seed)
    invoice = _invoice(lines=[
        LineItem("Piatto", rng.randint(1, 6), Decimal(rng.randint(100, 9999)) / 100, 10),
        LineItem("Vino", rng.randint(1, 4), Decimal(rng.randint(100, 9999)) / 1000, 22),
        LineItem("Libro", rng.randint(1, 3), Decimal(rng.randint(100, 9999)) / 100, 4,
                 discounts=[AllowanceCharge(Decimal("0.07"))]),
    ])
    notes: list[Invoice] = []
    for step in range(rng.randint(1, 6)):
        balance = credit_balance(invoice, notes)
        if balance.fully_credited:
            break
        number = f"NC-{step + 1}"
        choice = rng.random()
        try:
            if choice < 0.45:
                cents = rng.randint(1, int(balance.total * 100))
                amount = Decimal(cents) / 100
                note = credit_note_for(invoice, number=number, date=LATER, amount=amount,
                                       already_credited=notes)
                assert note.total_document() == amount
            elif choice < 0.85:
                index = rng.randrange(len(invoice.lines))
                left = balance.lines[index].remaining_quantity
                if left <= 0:
                    continue
                qty = min(left, Decimal(rng.randint(1, 3)) / rng.choice([1, 2]))
                note = credit_note_for(invoice, number=number, date=LATER, lines={index: qty},
                                       already_credited=notes)
            else:
                note = credit_note_for(invoice, number=number, date=LATER, already_credited=notes)
        except ValidationError as exc:
            # Un rifiuto è ammesso solo per una ragione che si può dire.
            assert "restano stornabili" in str(exc) or "supera" in str(exc), exc
            continue
        notes.append(note)
        _never_past(invoice, notes)
    if notes:
        _clean(notes[-1])


# ── per righe ──────────────────────────────────────────────────────────────


def test_the_credits_of_a_line_add_up_to_the_line_and_no_more():
    """3 × 0,335 è 1,01 in fattura; tre note da un pezzo davano 0,34 + 0,34 + 0,34."""
    invoice = _invoice()
    notes: list[Invoice] = []
    for i in range(3):
        notes.append(credit_note_for(invoice, number=f"NC-{i + 1}", date=LATER, lines={2: 1},
                                     already_credited=notes))
    assert sum(n.lines[0].total for n in notes) == invoice.lines[2].total == Decimal("1.01")
    for note in notes:
        _clean(note)
        assert note.lines[0].unit_price == invoice.lines[2].unit_price
    with pytest.raises(ValidationError, match="fuori da"):
        credit_note_for(invoice, number="NC-4", date=LATER, lines={2: 1}, already_credited=notes)
    _never_past(invoice, notes)


def test_a_line_discount_is_shared_to_the_cent_over_partial_credits():
    invoice = _invoice(lines=[LineItem("Bottiglia", 3, Decimal("10"), 22,
                                       discounts=[AllowanceCharge(Decimal("1.00"))])])
    notes: list[Invoice] = []
    for i in range(3):
        notes.append(credit_note_for(invoice, number=f"NC-{i + 1}", date=LATER, lines={0: 1},
                                     already_credited=notes))
    # Ogni nota calcola la sua IVA: 9,67 + 9,66 + 9,67 d'imponibile al 22% fanno
    # 2,13 × 3 = 6,39 d'imposta su 6,38 addebitati. L'ultima scende di due
    # centesimi d'imponibile (uno sconto di riga) e i soldi restano esatti.
    assert sum(n.total_document() for n in notes) == invoice.total_document()
    assert sum(n.lines[0].total for n in notes) <= invoice.lines[0].total == Decimal("29.00")
    _never_past(invoice, notes)
    assert credit_balance(invoice, notes).fully_credited
    for note in notes:
        _clean(note)


def test_after_credits_by_lines_the_rest_is_credited_by_lines():
    invoice = _invoice()
    first = credit_note_for(invoice, number="NC-1", date=LATER, lines={0: 1, 1: 2})
    rest = credit_note_for(invoice, number="NC-2", date=LATER, already_credited=[first])
    assert [(ln.description, ln.quantity) for ln in rest.lines] == [
        ("Menu degustazione", Decimal("2")), ("Caffè", Decimal("3"))]
    assert first.total_document() + rest.total_document() == invoice.total_document()
    balance = credit_balance(invoice, [first, rest])
    assert all(ln.remaining_quantity == 0 for ln in balance.lines)
    assert balance.fully_credited


def test_a_credit_by_amount_takes_the_rates_that_are_left():
    """Il vino al 22% è già tornato: un rimborso per importo non tocca più il 22%."""
    invoice = _invoice()
    wine = credit_note_for(invoice, number="NC-1", date=LATER, lines={1: 2, 2: 3})
    note = credit_note_for(invoice, number="NC-2", date=LATER, amount="50.00",
                           already_credited=[wine])
    assert {s.vat_rate for s in note.vat_summary()} == {Decimal("10.00")}
    assert note.total_document() == Decimal("50.00")
    _never_past(invoice, [wine, note])


def test_lines_already_consumed_by_amount_are_refused_with_the_reason():
    invoice = _invoice(lines=[LineItem("Abbonamento", 1, Decimal("100"), 22)])
    by_amount = credit_note_for(invoice, number="NC-1", date=LATER, amount="100.00")
    with pytest.raises(ValidationError, match="restano stornabili"):
        credit_note_for(invoice, number="NC-2", date=LATER, lines={0: 1},
                        already_credited=[by_amount])


# ── storia, tipi, arrotondamenti ───────────────────────────────────────────


def test_the_history_must_belong_to_the_invoice():
    invoice = _invoice()
    other = _invoice(number="11/2026")
    foreign = credit_note_for(other, number="NC-1", date=LATER, amount="10")
    with pytest.raises(ValidationError, match="non cita la fattura"):
        credit_balance(invoice, [foreign])
    mine = credit_note_for(invoice, number="NC-1", date=LATER, amount="10")
    with pytest.raises(ValidationError, match="compare due volte"):
        credit_balance(invoice, [mine, mine])
    with pytest.raises(ValidationError, match="non è una nota"):
        credit_balance(invoice, [other])
    with pytest.raises(ValidationError, match="non una nota di credito"):
        credit_balance(mine)


def test_a_debit_note_raises_what_can_be_credited():
    invoice = _invoice()
    debit = debit_note_for(invoice, number="ND-1", date=LATER, amount="20.00")
    balance = credit_balance(invoice, [debit])
    assert balance.total == invoice.total_document() + Decimal("20.00")
    note = credit_note_for(invoice, number="NC-1", date=LATER, amount=balance.total,
                           already_credited=[debit])
    assert note.total_document() == balance.total


def test_a_simplified_invoice_gets_a_simplified_note_by_default():
    simplified = Invoice(number="FS-1", date=DAY, seller=SELLER,
                         buyer=Party(tax_code="RSSMRA80A01H501U"),
                         lines=[LineItem("Pranzo", 2, Decimal("13.64"), 10)],
                         document_type=DocumentType.SIMPLIFIED_INVOICE)
    note = credit_note_for(simplified, number="NC-1", date=LATER, amount="10")
    assert note.document_type is DocumentType.SIMPLIFIED_CREDIT_NOTE
    _clean(note)
    explicit = credit_note_for(_invoice(), number="NC-2", date=LATER,
                               document_type=DocumentType.CREDIT_NOTE)
    assert explicit.document_type is DocumentType.CREDIT_NOTE


def test_a_whole_note_copies_the_rounding_of_the_invoice():
    """La fattura da scontrino porta il centesimo della cassa nell'arrotondamento:
    la nota intera che non lo copiava restituiva un centesimo in più."""
    receipt = CommercialDocument(number="0012-0003", date=DAY, lines=[
        LineItem.from_gross("Pizza margherita", 3, "9.99", 10),
        LineItem.from_gross("Birra media", 2, "5.55", 22)],
        payments=[ReceiptPayment("card", "41.07")])
    invoice = invoice_from_receipt(receipt, seller=SELLER, buyer=BUYER, number="12/2026", date=DAY,
                                   simplified=False)
    assert invoice.rounding
    note = credit_note_for(invoice, number="NC-1", date=LATER)
    assert note.total_document() == invoice.total_document() == receipt.total()


def test_the_balance_is_json_safe():
    invoice = _invoice()
    first = credit_note_for(invoice, number="NC-1", date=LATER, lines={0: 1})
    data = credit_balance(invoice, [first]).to_dict()
    assert data["lines"][0]["remaining_quantity"] == "2"
    assert data["total"] == f"{invoice.total_document() - first.total_document():.2f}"
    assert all(isinstance(v, (str, int, bool, list, type(None))) for v in data.values())


# ── acconti stornati e saldo ───────────────────────────────────────────────


def test_a_refunded_advance_is_deducted_only_for_what_is_left():
    invoice = _invoice()
    advance = advance_invoice(invoice, number="40/2026", date=DAY, amount="100")
    back = credit_note_for(advance, number="41/2026", date=LATER, amount="40")
    balance = balance_invoice(invoice, [advance], number="51/2026", date=date(2026, 12, 20),
                              advance_credits=[back])
    assert balance.total_document() == invoice.total_document() - Decimal("60.00")
    full_back = credit_note_for(advance, number="42/2026", date=LATER, already_credited=[back])
    untouched = balance_invoice(invoice, [advance], number="52/2026", date=date(2026, 12, 20),
                                advance_credits=[back, full_back])
    assert untouched.total_document() == invoice.total_document()
    assert untouched.references == []
    stray = credit_note_for(invoice, number="43/2026", date=LATER, amount="1")
    with pytest.raises(ValidationError, match="non cita nessuno"):
        balance_invoice(invoice, [advance], number="53/2026", date=date(2026, 12, 20),
                        advance_credits=[stray])


def test_the_reference_carries_the_invoice_date():
    note = credit_note_for(_invoice(), number="NC-1", date=LATER, amount="5")
    assert note.references == [DocumentReference("invoice", "10/2026", DAY)]
