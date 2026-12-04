"""Ciò che un'attività emette oltre alla fattura semplice.

Acconto e saldo, la fattura dopo lo scontrino, la semplificata, la nota di
debito, resi e annulli, numerazione, incassi di giornata. Ogni prova chiude su
un numero che qualcuno controllerebbe: un totale, un'imposta, un centesimo — e,
per ciò che va a SdI, sul verificatore dei controlli ufficiali.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from einvoice import (
    Address,
    AllowanceCharge,
    CommercialDocument,
    DocumentType,
    Invoice,
    LineItem,
    NumberFormat,
    Party,
    PaymentMeans,
    PosPaymentMethod,
    Quote,
    ReceiptKind,
    ReceiptPayment,
    ValidationError,
    VatNature,
    advance_invoice,
    balance_invoice,
    build_fattura_xml,
    check_receipt,
    check_sequence,
    daily_takings,
    debit_note_for,
    get_renderer,
    invoice_from_dict,
    invoice_from_receipt,
    invoice_pdf,
    invoice_to_dict,
    parse_invoice,
    receipt_from_dict,
    receipt_lines,
    receipt_to_dict,
    refund,
    returned_quantities,
    simplified_eligibility,
    translate,
)
from einvoice.i18n import LOCALES
from einvoice.mock import check_sdi_file
from einvoice.pdf import PdfFontUnavailable

SELLER = Party(name="Trattoria Da Mario Srl", vat_number="07643520567",
               address=Address("Via Roma 1", "20100", "Milano", "MI"))
BUYER = Party(name="Cliente Spa", vat_number="09876543217", sdi_code="ABCDEFG",
              address=Address("Via Verdi 9", "00100", "Roma", "RM"))
DAY = date(2026, 12, 1)


def _clean(invoice: Invoice) -> None:
    """Passa i controlli di SdI rifatti sul file."""
    findings = check_sdi_file(build_fattura_xml(invoice), received_on=date(2026, 12, 31)).findings
    assert findings == [], [str(f) for f in findings]


def _quote() -> Quote:
    return Quote(number="P-7", date=date(2026, 11, 20), seller=SELLER, buyer=BUYER, lines=[
        LineItem("Banchetto, 40 coperti", Decimal("40"), Decimal("45"), Decimal("10")),
        LineItem("Vini", Decimal("12"), Decimal("25"), Decimal("22")),
    ])


def _receipt(**overrides) -> CommercialDocument:
    fields = {
        "number": "0012-0003", "date": DAY, "rt_serial": "99MEX000001",
        "lines": [LineItem.from_gross("Pizza margherita", 3, "9.99", 10),
                  LineItem.from_gross("Birra media", 2, "5.55", 22)],
        "payments": [ReceiptPayment("card", "41.07")],
    }
    fields.update(overrides)
    return CommercialDocument(**fields)


# ── acconto e saldo ───────────────────────────────────────────────────────


def test_an_advance_is_spread_over_the_rates_of_what_it_pays_for():
    quote = _quote()                       # 1980 al 10% + 366 al 22% = 2346
    assert quote.total_document() == Decimal("2346.00")
    advance = advance_invoice(quote, number="40/2026", date=DAY, percent=30)
    assert advance.document_type is DocumentType.ADVANCE
    assert advance.total_document() == Decimal("703.80")
    by_rate = {s.vat_rate: s.taxable + s.tax for s in advance.vat_summary()}
    # In proporzione al peso di ogni aliquota, al centesimo.
    assert by_rate == {Decimal("10"): Decimal("594.00"), Decimal("22"): Decimal("109.80")}
    assert "P-7" in advance.causale and "20/11/2026" in advance.causale
    _clean(advance)


def test_the_balance_is_exactly_what_was_not_yet_invoiced():
    quote = _quote()
    first = advance_invoice(quote, number="40/2026", date=DAY, percent=30)
    second = advance_invoice(quote, number="44/2026", date=date(2026, 12, 10), amount="500")
    balance = balance_invoice(quote, [first, second], number="51/2026",
                              date=date(2026, 12, 20))
    assert balance.document_type is DocumentType.INVOICE
    assert balance.total_document() == Decimal("2346.00") - Decimal("703.80") - Decimal("500")
    # Imposta per imposta: acconti più saldo ridanno il preventivo.
    for rate in (Decimal("10"), Decimal("22")):
        parts = [s for doc in (first, second, balance) for s in doc.vat_summary()
                 if s.vat_rate == rate]
        whole = next(s for s in quote.vat_summary() if s.vat_rate == rate)
        assert sum(s.taxable for s in parts) == whole.taxable
        assert sum(s.tax for s in parts) == whole.tax
    assert [(r.kind, r.doc_id) for r in balance.references] == [
        ("invoice", "40/2026"), ("invoice", "44/2026")]
    assert sum(1 for line in balance.lines if line.quantity < 0) == 4
    _clean(balance)
    # Vale anche in EN 16931: quantità negativa, prezzo positivo.
    assert all(line.unit_price >= 0 for line in balance.lines)
    assert b"<cbc:InvoicedQuantity" in get_renderer("ubl").render(balance).content


def test_advances_and_balance_add_up_to_the_document_to_the_cent():
    """Il caso in cui l'imposta ricalcolata sul residuo si scosta di un
    centesimo: 40 coperti a 49,50 lordi al 10%, vino scontato al 22%, un
    acconto del 30% e uno di 500. Il cliente paga ciò che ha letto."""
    quote = Quote(number="P-9", date=date(2026, 11, 20), seller=SELLER, buyer=BUYER, lines=[
        LineItem.from_gross("Menu evento", 40, "49.50", 10),
        LineItem.from_gross("Barolo DOCG", 12, "46.36", 22),
    ])
    quote.lines[1].discounts = [AllowanceCharge(Decimal("22.80"))]
    total = quote.total_document()
    first = advance_invoice(quote, number="1/2026", date=DAY, percent=30)
    second = advance_invoice(quote, number="2/2026", date=DAY, amount="500")
    # Chi versa cinquecento euro legge cinquecento euro, anche dove 500,00 non
    # ha una scomposizione esatta in netto più imposta su due aliquote.
    assert second.total_document() == Decimal("500.00")
    assert debit_note_for(quote.to_invoice(number="9/2026", date=DAY), number="10/2026",
                          date=DAY, amount="500").total_document() == Decimal("500.00")
    _clean(second)
    balance = balance_invoice(quote, [first, second], number="3/2026", date=DAY)
    assert first.total_document() + second.total_document() + balance.total_document() == total
    assert abs(balance.rounding or 0) <= Decimal("0.02")
    _clean(balance)
    assert parse_invoice(build_fattura_xml(balance)).total_document() == balance.total_document()


def test_advance_and_balance_refuse_what_cannot_add_up():
    quote = _quote()
    with pytest.raises(ValidationError, match="OPPURE"):
        advance_invoice(quote, number="1/2026", date=DAY)
    with pytest.raises(ValidationError, match="OPPURE"):
        advance_invoice(quote, number="1/2026", date=DAY, amount=10, percent=10)
    with pytest.raises(ValidationError, match="supera"):
        advance_invoice(quote, number="1/2026", date=DAY, amount="2346.01")
    with pytest.raises(ValidationError, match="positivo"):
        advance_invoice(quote, number="1/2026", date=DAY, amount=0)

    plain = quote.to_invoice(number="2/2026", date=DAY)
    with pytest.raises(ValidationError, match="non una fattura d'acconto"):
        balance_invoice(quote, [plain], number="3/2026", date=DAY)
    advance = advance_invoice(quote, number="1/2026", date=date(2026, 12, 5), percent=10)
    with pytest.raises(ValidationError, match="successivo"):
        balance_invoice(quote, [advance], number="3/2026", date=DAY)
    whole = advance_invoice(quote, number="1/2026", date=DAY, percent=100)
    too_much = advance_invoice(quote, number="2/2026", date=DAY, amount=100)
    with pytest.raises(ValidationError, match="saldo sarebbe negativo"):
        balance_invoice(quote, [whole, too_much], number="3/2026", date=DAY)


def test_an_advance_on_an_invoice_keeps_its_routing():
    draft = Invoice(number="bozza", date=DAY, seller=SELLER, buyer=BUYER,
                    lines=[LineItem("Lavori", Decimal("1"), Decimal("1000"), Decimal("22"))],
                    recipient_code="ABCDEFG", buyer_reference="ORD-9")
    advance = advance_invoice(draft, number="9/2026", date=DAY, amount="244")
    assert advance.recipient_code == "ABCDEFG" and advance.buyer_reference == "ORD-9"
    assert advance.taxable_total() == Decimal("200.00")
    balance = balance_invoice(draft, [advance], number="12/2026", date=DAY)
    assert balance.total_document() == Decimal("976.00")
    assert balance.number == "12/2026" and draft.number == "bozza"      # l'originale resta


# ── nota di debito ────────────────────────────────────────────────────────


def test_a_debit_note_adds_what_the_invoice_missed():
    invoice = _quote().to_invoice(number="30/2026", date=date(2026, 11, 25))
    by_lines = debit_note_for(invoice, number="33/2026", date=DAY, lines=[
        LineItem("Trasporto", Decimal("1"), Decimal("50"), Decimal("22"))])
    assert by_lines.document_type is DocumentType.DEBIT_NOTE
    assert by_lines.total_document() == Decimal("61.00")
    assert by_lines.references[0].doc_id == "30/2026"
    assert "30/2026" in by_lines.causale
    _clean(by_lines)

    by_amount = debit_note_for(invoice, number="34/2026", date=DAY, amount="100",
                               reason="Interessi di mora")
    assert by_amount.total_document() == Decimal("100.00")
    assert {s.vat_rate for s in by_amount.vat_summary()} == {Decimal("10"), Decimal("22")}
    assert by_amount.causale == "Interessi di mora"
    _clean(by_amount)
    # Resta una fattura in UBL, col suo codice: non è una nota di credito al contrario.
    ubl = get_renderer("ubl").render(by_amount).text()
    assert "<cbc:InvoiceTypeCode>383</cbc:InvoiceTypeCode>" in ubl


def test_a_debit_note_refuses_the_wrong_things():
    invoice = _quote().to_invoice(number="30/2026", date=date(2026, 11, 25))
    with pytest.raises(ValidationError, match="OPPURE"):
        debit_note_for(invoice, number="1/2026", date=DAY)
    with pytest.raises(ValidationError, match="anteriore"):
        debit_note_for(invoice, number="1/2026", date=date(2026, 11, 1), amount=10)
    with pytest.raises(ValidationError, match="non è un tipo di nota di debito"):
        debit_note_for(invoice, number="1/2026", date=DAY, amount=10,
                       document_type=DocumentType.CREDIT_NOTE)
    note = debit_note_for(invoice, number="1/2026", date=DAY, amount=10)
    with pytest.raises(ValidationError, match="non su una nota"):
        debit_note_for(note, number="2/2026", date=DAY, amount=10)


# ── la fattura semplificata ───────────────────────────────────────────────


def _simplified(**overrides) -> Invoice:
    fields = {
        "number": "FS-1", "date": DAY, "seller": SELLER,
        "buyer": Party(tax_code="RSSMRA80A01H501U"),
        "lines": [LineItem("Menu degustazione", Decimal("2"), Decimal("31.82"), Decimal("10")),
                  LineItem("Vino", Decimal("1"), Decimal("18.03"), Decimal("22"))],
        "document_type": DocumentType.SIMPLIFIED_INVOICE,
    }
    fields.update(overrides)
    return Invoice(**fields)


def test_the_simplified_invoice_identifies_the_buyer_by_a_number_alone():
    invoice = _simplified()
    invoice.validate()
    xml = build_fattura_xml(invoice)
    assert b"<CodiceFiscale>RSSMRA80A01H501U</CodiceFiscale>" in xml
    assert b"AltriDatiIdentificativi" not in xml
    back = parse_invoice(xml)
    assert back.document_type is DocumentType.SIMPLIFIED_INVOICE
    assert back.buyer.tax_code == "RSSMRA80A01H501U" and back.buyer.address is None
    assert back.total_document() == invoice.total_document() == Decimal("92.00")
    assert check_sdi_file(xml).findings == []
    # La stessa cosa con la partita IVA, e con nome e indirizzo quando ci sono.
    full = _simplified(buyer=BUYER)
    assert b"AltriDatiIdentificativi" in build_fattura_xml(full)
    assert parse_invoice(build_fattura_xml(full)).buyer.name == "Cliente Spa"


def test_the_amounts_of_a_simplified_invoice_add_up_to_its_total():
    """Tre righe da un terzo di euro: ogni lordo arrotondato per conto suo
    darebbe un totale diverso da quello della fattura."""
    invoice = _simplified(lines=[
        LineItem("A", Decimal("1"), Decimal("0.333"), Decimal("22")),
        LineItem("B", Decimal("3"), Decimal("3.335"), Decimal("22")),
        LineItem("C", Decimal("1"), Decimal("7.777"), Decimal("10")),
    ])
    from xml.etree import ElementTree as ET

    root = ET.fromstring(build_fattura_xml(invoice))
    amounts = [Decimal(el.findtext("Importo"))
               for el in root.findall("FatturaElettronicaBody/DatiBeniServizi")]
    assert sum(amounts) == invoice.total_document()


def test_the_cap_and_what_lifts_it():
    over = _simplified(lines=[LineItem("Cena", Decimal("1"), Decimal("400"), Decimal("10"))])
    with pytest.raises(ValidationError, match="00460"):
        over.validate()
    forfettario = _simplified(
        seller=Party(name="Mario Rossi", vat_number="07643520567", tax_regime="RF19",
                     address=Address("Via Roma 1", "20100", "Milano", "MI")),
        lines=[LineItem("Consulenza", Decimal("1"), Decimal("900"), Decimal("0"),
                        nature=VatNature("N2.2"))])
    forfettario.validate()
    assert check_sdi_file(build_fattura_xml(forfettario)).findings == []
    assert [a.code for a in simplified_eligibility("400.01", seller=SELLER)] == [
        "simplified_over_limit"]
    assert simplified_eligibility("400", seller=SELLER, buyer=Party(tax_code="X")) == []
    assert [a.code for a in simplified_eligibility("10", buyer=Party(name="Tizio"))] == [
        "simplified_buyer_unidentified"]


def test_what_the_simplified_invoice_cannot_say_is_refused_not_dropped():
    from einvoice import SocialSecurityFund, TransmissionFormat, WithholdingTax

    with pytest.raises(ValidationError, match=r"P\.IVA oppure Codice Fiscale"):
        _simplified(buyer=Party(name="Senza numero")).validate()
    with pytest.raises(ValidationError, match="ritenuta"):
        _simplified(withholdings=[WithholdingTax(Decimal("10"), Decimal("20"))]).validate()
    with pytest.raises(ValidationError, match="cassa"):
        _simplified(funds=[SocialSecurityFund(kind="TC22", rate=Decimal("4"),
                                              amount=Decimal("2"))]).validate()
    with pytest.raises(ValidationError, match="pubblica amministrazione"):
        _simplified(transmission_format=TransmissionFormat.PA,
                    recipient_code="UFABCD").validate()
    with pytest.raises(ValidationError, match="rettifica UNA fattura"):
        _simplified(document_type=DocumentType.SIMPLIFIED_CREDIT_NOTE).validate()


def test_simplified_notes_cite_the_invoice_they_rectify():
    invoice = _simplified()
    credit = refund(invoice, number="FS-2", date=DAY, lines={1: 1})
    assert credit.document_type is DocumentType.SIMPLIFIED_CREDIT_NOTE
    xml = build_fattura_xml(credit)
    assert b"<NumeroFR>FS-1</NumeroFR>" in xml and b"<TipoDocumento>TD08</TipoDocumento>" in xml
    assert check_sdi_file(xml).findings == []
    assert parse_invoice(xml).references[0].doc_id == "FS-1"

    debit = debit_note_for(invoice, number="FS-3", date=DAY, amount="5")
    assert debit.document_type is DocumentType.SIMPLIFIED_DEBIT_NOTE
    assert check_sdi_file(build_fattura_xml(debit)).findings == []


def test_simplified_and_advance_invoices_are_titled_for_what_they_are():
    for locale in ("it", "en", "de"):
        title = translate("doc.kind.simplified_invoice", locale)
        assert title and title != translate("doc.invoice", locale)
    try:
        assert invoice_pdf(_simplified()).startswith(b"%PDF")
        assert invoice_pdf(advance_invoice(_quote(), number="1/2026", date=DAY,
                                           percent=10)).startswith(b"%PDF")
    except PdfFontUnavailable:      # nessun font sul sistema: non è ciò che si prova qui
        pass
    data = invoice_to_dict(_simplified())
    assert invoice_from_dict(data).buyer.address is None


# ── la fattura dopo lo scontrino ──────────────────────────────────────────


def test_an_invoice_for_a_sale_already_rung_up_matches_the_receipt_to_the_cent():
    receipt = _receipt()
    assert receipt.total() == Decimal("41.07")
    simplified = invoice_from_receipt(receipt, seller=SELLER,
                                      buyer=Party(vat_number="09876543217"),
                                      number="12/2026", date=DAY)
    assert simplified.document_type is DocumentType.SIMPLIFIED_INVOICE
    assert simplified.total_document() == Decimal("41.07")
    assert "0012-0003" in simplified.causale and "99MEX000001" in simplified.causale
    _clean(simplified)
    assert parse_invoice(build_fattura_xml(simplified)).total_document() == Decimal("41.07")

    ordinary = invoice_from_receipt(receipt, seller=SELLER, buyer=BUYER,
                                    number="13/2026", date=DAY)
    assert ordinary.document_type is DocumentType.INVOICE
    assert ordinary.total_document() == Decimal("41.07")
    assert [(p.means, p.amount) for p in ordinary.payments] == [
        (PaymentMeans.CARD, Decimal("41.07"))]
    _clean(ordinary)


def test_the_kind_of_invoice_can_be_forced_and_the_impossible_is_refused():
    receipt = _receipt()
    forced = invoice_from_receipt(receipt, seller=SELLER, buyer=BUYER, number="1/2026",
                                  date=DAY, simplified=True)
    assert forced.document_type is DocumentType.SIMPLIFIED_INVOICE
    big = _receipt(lines=[LineItem.from_gross("Cena di gruppo", 1, "620", 10)],
                   payments=[ReceiptPayment("cash", "620")])
    assert invoice_from_receipt(big, seller=SELLER, buyer=BUYER, number="2/2026",
                                date=DAY).document_type is DocumentType.INVOICE
    with pytest.raises(ValidationError, match="non ammessa"):
        invoice_from_receipt(big, seller=SELLER, buyer=BUYER, number="2/2026", date=DAY,
                             simplified=True)
    with pytest.raises(ValidationError, match="non un reso"):
        invoice_from_receipt(receipt.void_document(number="0012-0004", date=DAY),
                             seller=SELLER, buyer=BUYER, number="3/2026", date=DAY)


def test_uncollected_and_unmapped_payments_do_not_become_a_payment_means():
    receipt = _receipt(payments=[ReceiptPayment("not_collected", "20"),
                                 ReceiptPayment("other", "10"), ReceiptPayment("cash", "11.07")])
    invoice = invoice_from_receipt(receipt, seller=SELLER, buyer=BUYER, number="1/2026", date=DAY)
    assert [(p.means, p.amount) for p in invoice.payments] == [
        (PaymentMeans.CASH, Decimal("11.07"))]


# ── resi, annulli, rimborsi ───────────────────────────────────────────────


def test_a_return_takes_back_part_of_a_sale_and_no_more_than_was_sold():
    sale = _receipt()
    first = sale.return_document(number="0012-0005", date=DAY, lines={0: 1})
    assert first.kind is ReceiptKind.RETURN
    assert first.total() == Decimal("9.99") and first.signed_total() == Decimal("-9.99")
    assert first.refers_to.number == "0012-0003" and first.refers_to.rt_serial == "99MEX000001"
    assert returned_quantities(sale, [first]) == [Decimal("1"), Decimal("0")]

    with pytest.raises(ValidationError, match="fuori da"):
        sale.return_document(number="0012-0006", date=DAY, lines={0: 3},
                             already_returned=[first])
    rest = sale.return_document(number="0012-0006", date=DAY, already_returned=[first])
    assert [line.quantity for line in rest.lines] == [Decimal("2"), Decimal("2")]
    assert first.total() + rest.total() == sale.total()
    with pytest.raises(ValidationError, match="non resta niente"):
        sale.return_document(number="0012-0007", date=DAY, already_returned=[first, rest])
    with pytest.raises(ValidationError, match="non esiste"):
        sale.return_document(number="0012-0007", date=DAY, lines={9: 1})
    with pytest.raises(ValidationError, match="non può precedere"):
        sale.return_document(number="0012-0007", date=date(2026, 11, 30))
    with pytest.raises(ValidationError, match="solo un documento di vendita"):
        first.return_document(number="0012-0008", date=DAY)


def test_a_void_undoes_the_whole_document_and_the_money_goes_back_the_way_it_came():
    sale = _receipt()
    void = sale.void_document(number="0012-0004", date=DAY)
    assert void.kind is ReceiptKind.VOID and void.total() == sale.total()
    assert [(p.method, p.amount) for p in void.payments] == [
        (PosPaymentMethod.CARD, Decimal("41.07"))]
    assert void.change() == Decimal("0.00")
    assert returned_quantities(sale, [void]) == [Decimal("3"), Decimal("2")]
    assert check_receipt(void) == [] or all(
        a.code != "receipt_reversal_without_reference" for a in check_receipt(void))
    orphan = CommercialDocument(number="1", date=DAY, lines=sale.lines, kind="void")
    assert "receipt_reversal_without_reference" in [a.code for a in check_receipt(orphan)]
    greedy = sale.return_document(number="2", date=DAY, lines={0: 1},
                                  payments=[ReceiptPayment("cash", "50")])
    assert "receipt_refund_exceeds_total" in [a.code for a in check_receipt(greedy)]


@pytest.mark.parametrize("locale", sorted(LOCALES))
def test_a_return_says_what_it_is_in_every_language(locale):
    sale = _receipt(locale=locale, customer_tax_id="RSSMRA80A01H501U")
    printed = receipt_lines(sale.return_document(number="0012-0005", date=DAY, lines={0: 1},
                                                 payments=[ReceiptPayment("card", "9.99")]))
    text = "\n".join(printed)
    assert translate("receipt.return_title", locale) in text
    assert "0012-0003" in text and "01/12/2026" in text
    assert translate("receipt.refund", locale) in text
    # Il codice è intero in ogni lingua: l'etichetta si accorcia, il dato no.
    assert "RSSMRA80A01H501U" in text
    assert all(len(line) <= 42 for line in printed)
    narrow = receipt_lines(sale.return_document(number="0012-0005", date=DAY, lines={0: 1}),
                           width=32)
    assert any(line.endswith("RSSMRA80A01H501U") for line in narrow)
    assert all(len(line) <= 32 for line in narrow)
    voided = "\n".join(receipt_lines(sale.void_document(number="0012-0006", date=DAY)))
    assert translate("receipt.void_title", locale) in voided


def test_refund_picks_the_document_the_original_calls_for():
    invoice = _quote().to_invoice(number="30/2026", date=date(2026, 11, 25))
    note = refund(invoice, number="31/2026", date=DAY, amount="100")
    assert isinstance(note, Invoice) and note.document_type is DocumentType.CREDIT_NOTE
    assert note.total_document() == Decimal("100.00")
    _clean(note)

    sale = _receipt()
    back = refund(sale, number="0012-0005", date=DAY, lines={1: 2}, method="cash")
    assert isinstance(back, CommercialDocument) and back.kind is ReceiptKind.RETURN
    assert [(p.method, p.amount) for p in back.payments] == [
        (PosPaymentMethod.CASH, Decimal("11.10"))]
    assert refund(sale, number="0012-0006", date=DAY, void=True).kind is ReceiptKind.VOID
    with pytest.raises(ValidationError, match="per importo"):
        refund(sale, number="0012-0007", date=DAY, amount="5")


def test_receipts_round_trip_through_json():
    sale = _receipt(lottery_code="ABCD1234", customer_tax_id="RSSMRA80A01H501U",
                    merchant="Trattoria Da Mario", merchant_details=["Via Roma 1"], fiscal=True)
    back = receipt_from_dict(receipt_to_dict(sale))
    assert back == sale
    returned = sale.return_document(number="0012-0005", date=DAY, lines={0: 1})
    data = receipt_to_dict(returned)
    assert data["kind"] == "return" and data["refers_to"]["number"] == "0012-0003"
    assert receipt_from_dict(data) == returned
    assert receipt_from_dict({"number": "1", "date": "2026-12-01"}).kind is ReceiptKind.SALE
    with pytest.raises(ValidationError):
        receipt_from_dict({"number": "1"})


# ── numerazione ───────────────────────────────────────────────────────────


def test_numbers_have_a_shape_that_can_be_written_and_read_back():
    plain = NumberFormat()
    assert plain.format(12, 2026) == "12/2026"
    assert plain.parse("12/2026") == (12, 2026)
    assert plain.next("12/2026", 2026) == "13/2026"
    assert plain.next("12/2026", 2027) == "1/2027"          # l'anno nuovo riparte
    assert plain.next(None, 2026) == "1/2026"

    padded = NumberFormat("{prefix}-{seq:4}/{yy}", prefix="FT")
    assert padded.format(7, 2026) == "FT-0007/26"
    assert padded.parse("FT-0007/26") == (7, 2026)
    assert padded.parse("NC-0007/26") is None
    assert NumberFormat("DDT {seq}").parse("DDT 41") == (41, None)
    with pytest.raises(ValidationError, match="20 caratteri"):
        NumberFormat("{prefix}{seq}/{year}", prefix="FATTURA-DIFFERITA-").format(1, 2026)
    with pytest.raises(ValidationError, match="parte da 1"):
        plain.format(0, 2026)


def test_gaps_duplicates_and_dates_that_go_back_are_noticed():
    series = [("1/2026", date(2026, 1, 5)), ("2/2026", date(2026, 1, 9)),
              ("4/2026", date(2026, 1, 8)), ("4/2026", date(2026, 1, 12)),
              ("1/2027", date(2027, 1, 3)), ("ABC", date(2026, 2, 1))]
    codes = [a.code for a in check_sequence(series)]
    assert sorted(codes) == ["numbering_date_goes_back", "numbering_duplicate",
                             "numbering_gap", "numbering_unreadable"]
    assert check_sequence([("1/2026", date(2026, 1, 5)), ("2/2026", date(2026, 1, 5)),
                           ("3/2026", date(2026, 2, 1))]) == []
    assert check_sequence([]) == []


# ── incassi di giornata ───────────────────────────────────────────────────


def test_the_day_adds_up_from_its_own_documents():
    sale = _receipt()
    cash = _receipt(number="0012-0004",
                    lines=[LineItem.from_gross("Caffè", 2, "1.20", 10)],
                    payments=[ReceiptPayment("cash", "5.00")])
    assert cash.change() == Decimal("2.60")
    back = sale.return_document(number="0012-0005", date=DAY, lines={1: 1},
                                payments=[ReceiptPayment("card", "5.55")])
    wrong = _receipt(number="0012-0006", lines=[LineItem.from_gross("Dolce", 1, "6", 10)],
                     payments=[ReceiptPayment("cash", "6")])
    void = wrong.void_document(number="0012-0007", date=DAY)

    day = daily_takings([sale, cash, back, wrong, void])
    assert (day.sales, day.returns, day.voids) == (3, 1, 1)
    assert day.gross_sales == Decimal("49.47")
    assert day.returned == Decimal("5.55") and day.voided == Decimal("6.00")
    assert day.total == Decimal("37.92")
    # Imponibile più imposta ridanno il totale, aliquota per aliquota.
    assert day.taxable + day.tax == day.total
    assert {v.vat_rate: v.taxable + v.tax for v in day.vat} == {
        Decimal("10"): Decimal("32.37"), Decimal("22"): Decimal("5.55")}
    # Il resto esce dal contante; il rimborso dalla carta.
    assert day.payments == {"card": Decimal("35.52"), "cash": Decimal("2.40")}
    assert day.cash == Decimal("2.40") and day.not_collected == Decimal("0.00")
    assert sum(day.payments.values()) == day.total
    assert day.to_dict()["total"] == "37.92"
    assert daily_takings([]).total == Decimal("0.00")
