"""Un distributore di ricambi, dai DDT di dicembre alla nota di credito di gennaio.

Le singole funzioni hanno le loro prove; qui passa il giro intero, come lo fa chi
vende a due officine e fattura a fine mese, l'11 gennaio 2027: il giorno in cui SdI
passa allo schema 1.2.4 e il testo unico IVA è in vigore da dieci giorni.

DDT valorizzati con sconti in percentuale → una fattura differita per cliente →
file FatturaPA valido contro l'XSD ufficiale → controlli di SdI → consegna in un
SdI simulato con l'orologio fermo → un reso parziale → lo storno di ciò che resta.
Clienti, articoli e codici sono inventati.
"""
from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from einvoice import (
    Address,
    ArticleCode,
    DeliveryLine,
    DeliveryNote,
    DocumentReference,
    DocumentType,
    FatturaPARenderer,
    FatturaPASchema,
    Invoice,
    InvoiceState,
    Party,
    Payment,
    PaymentMeans,
    TransportBy,
    TransportDetails,
    TransportReason,
    credit_balance,
    credit_note_for,
    group_for_deferred,
    parse_invoice,
    percent_discounts,
)
from einvoice.mock import MockClock, MockEnvironment, check_sdi_file
from test_fatturapa_spec110 import assert_valid

D = Decimal
TODAY = date(2027, 1, 11)
SELLER = Party(name="Ricambi Dimostrativi S.r.l.", vat_number="07643520567", tax_regime="RF01",
               address=Address("Via dell'Industria 12", "24126", "Bergamo", "BG"))
ALFA = Party(name="Officina Alfa S.n.c.", vat_number="09876543217", sdi_code="ABCDEFG",
             address=Address("Via Borgo Palazzo 88", "24125", "Bergamo", "BG"))
BETA = Party(name="Carrozzeria Beta S.r.l.", vat_number="00743110157", pec="beta@example.com",
             address=Address("Via Po 2", "24121", "Bergamo", "BG"))

#: codice interno: descrizione, unità, listino, sconti, codici del produttore ed EAN
CATALOGUE = {
    "PASTIGLIE": ("Pastiglie freno anteriori", "PZ", "80.00", ("5",),
                  [ArticleCode("PRODUTTORE", "DEMO-BRK-85020"), ArticleCode("EAN", "0000000000017")]),
    "OLIO": ("Olio motore 5W-30 C3", "LT", "8.905", ("12.5",), [ArticleCode("PRODUTTORE", "DEMO-5W30")]),
    "KIT": ("Kit distribuzione con pompa acqua", "PZ", "214.00", ("50", "10"),
            [ArticleCode("PRODUTTORE", "DEMO-TIM-K015"), ArticleCode("OE", "DEMO 109 119")]),
    "LAMPADA": ("Lampada H7 55W", "PZ", "3.333", (), []),
}


def _goods(sku: str, quantity: str) -> DeliveryLine:
    name, unit, price, percentages, codes = CATALOGUE[sku]
    return DeliveryLine(name, D(quantity), unit, sku, unit_price=D(price), vat_rate=D(22),
                        discounts=percent_discounts(price, quantity, *percentages),
                        article_codes=list(codes))


def _ddt(number: str, day: date, buyer: Party, *lines: DeliveryLine,
         order: str | None = None) -> DeliveryNote:
    return DeliveryNote(
        number, day, SELLER, buyer, list(lines),
        TransportDetails(reason=TransportReason.SALE, by=TransportBy.SENDER, packages=1,
                         goods_appearance="Scatola", start=datetime(day.year, day.month, day.day, 8, 30)),
        references=[DocumentReference("order", order, day)] if order else [])


def _december() -> list[DeliveryNote]:
    return [
        _ddt("1050", date(2026, 12, 10), ALFA, _goods("PASTIGLIE", "2"), _goods("OLIO", "4.5"),
             order="OC-900"),
        _ddt("1055", date(2026, 12, 14), BETA, _goods("KIT", "3"), _goods("LAMPADA", "10")),
        _ddt("1061", date(2026, 12, 17), ALFA, _goods("KIT", "1"), order="OC-931"),
        _ddt("1072", date(2026, 12, 22), ALFA, _goods("LAMPADA", "7"), _goods("PASTIGLIE", "1")),
    ]


def _bill(day: date = TODAY) -> dict[str, Invoice]:
    """Una fattura differita per cliente, con il numero che le spetta."""
    return {group.buyer.name: group.to_invoice(
                number=f"FT-{n}/2027", date=day,
                payments=[Payment(PaymentMeans.BANK_TRANSFER, due_date=date(2027, 2, 28))])
            for n, group in enumerate(group_for_deferred(_december()), start=1)}


@pytest.fixture
def invoices() -> dict[str, Invoice]:
    return _bill()


def _file(invoice: Invoice, progressive: str = "00001"):
    return FatturaPARenderer(progressivo_invio=progressive, transmission_date=TODAY).render(invoice)


def _sdi() -> MockEnvironment:
    return MockEnvironment(clock=MockClock(datetime(2027, 1, 11, 9, tzinfo=UTC)), step=None)


# ── dai DDT alle fatture ───────────────────────────────────────────────────


def test_the_month_becomes_one_group_per_customer():
    groups = group_for_deferred(_december())
    assert [(g.buyer.name, [n.number for n in g.notes]) for g in groups] == [
        ("Carrozzeria Beta S.r.l.", ["1055"]), ("Officina Alfa S.n.c.", ["1050", "1061", "1072"])]
    for group in groups:
        assert (group.period_start, group.period_end) == (date(2026, 12, 1), date(2026, 12, 31))
        assert group.issue_by == date(2027, 1, 15)
        assert group.priced


def test_the_amounts_are_the_ones_of_the_ddts(invoices):
    alfa, beta = invoices["Officina Alfa S.n.c."], invoices["Carrozzeria Beta S.r.l."]
    assert [str(line.total) for line in beta.lines] == ["288.90", "33.33"]
    assert [str(line.total) for line in alfa.lines] == ["152.00", "35.06", "96.30", "23.33", "76.00"]
    totals = [(i.taxable_total(), i.tax_total(), i.total_document()) for i in (beta, alfa)]
    assert totals == [(D("322.23"), D("70.89"), D("393.12")), (D("382.69"), D("84.19"), D("466.88"))]
    delivered = [line for note in _december() if note.buyer is ALFA for line in note.lines]
    assert [(ln.all_article_codes(), ln.discounts, ln.unit_price) for ln in alfa.lines] == \
        [(ln.all_article_codes(), ln.discounts, ln.unit_price) for ln in delivered]


# ── il file ────────────────────────────────────────────────────────────────


def test_every_file_is_valid_and_passes_the_checks_of_sdi(invoices):
    for invoice in invoices.values():
        assert invoice.document_type is DocumentType.DEFERRED_INVOICE
        assert invoice.check() == []
        file = _file(invoice)
        root = assert_valid(file.content, FatturaPASchema.V1_2_4)
        assert root.findtext(".//TipoDocumento") == "TD24"
        assert check_sdi_file(file.content, filename=file.filename, received_on=TODAY).findings == []


def test_the_file_says_which_delivery_and_which_order_each_line_comes_from(invoices):
    root = assert_valid(_file(invoices["Officina Alfa S.n.c."]).content, FatturaPASchema.V1_2_4)
    assert [(ddt.findtext("NumeroDDT"), ddt.findtext("DataDDT"),
             [n.text for n in ddt.iter("RiferimentoNumeroLinea")]) for ddt in root.iter("DatiDDT")] == [
        ("1050", "2026-12-10", ["1", "2"]), ("1061", "2026-12-17", ["3"]),
        ("1072", "2026-12-22", ["4", "5"])]
    assert [(order.findtext("IdDocumento"), [n.text for n in order.iter("RiferimentoNumeroLinea")])
            for order in root.iter("DatiOrdineAcquisto")] == [("OC-900", ["1", "2"]), ("OC-931", ["3"])]
    kit = next(line for line in root.iter("DettaglioLinee") if line.findtext("NumeroLinea") == "3")
    assert [(c.findtext("CodiceTipo"), c.findtext("CodiceValore")) for c in kit.iter("CodiceArticolo")] \
        == [("INTERNO", "KIT"), ("PRODUTTORE", "DEMO-TIM-K015"), ("OE", "DEMO 109 119")]
    assert [(s.findtext("Percentuale"), s.findtext("Importo")) for s in kit.iter("ScontoMaggiorazione")] \
        == [("50.00", "107.00"), ("10.00", "10.70")]


def test_who_receives_the_file_reads_the_same_invoice(invoices):
    def by_kind(invoice: Invoice) -> list[DocumentReference]:      # il file li raggruppa per tipo
        return sorted(invoice.references, key=lambda ref: (ref.kind, ref.doc_id))

    for invoice in invoices.values():
        read = parse_invoice(_file(invoice).content)
        assert read.lines == invoice.lines
        assert read.total_document() == invoice.total_document()
        assert by_kind(read) == by_kind(invoice)


# ── il Sistema di Interscambio ─────────────────────────────────────────────


def test_sdi_delivers_every_document_of_the_day(invoices):
    sdi = _sdi()
    for progressive, invoice in enumerate(invoices.values(), start=1):
        run = sdi.simulate(invoice, progressivo_invio=f"{progressive:05d}")
        assert run.findings == []
        assert run.state is InvoiceState.DELIVERED
        assert run.submission.submitted_at.date() == TODAY


def test_two_files_need_two_progressives(invoices):
    """Il nome del file viene dal progressivo: lo stesso due volte è lo scarto 00002."""
    sdi = _sdi()
    runs = [sdi.simulate(invoice, progressivo_invio="00001") for invoice in invoices.values()]
    assert [run.state for run in runs] == [InvoiceState.DELIVERED, InvoiceState.REJECTED]
    assert [finding.code for finding in runs[1].findings] == ["00002"]


# ── il termine ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("day, late", [(date(2027, 1, 15), False), (date(2027, 1, 16), True)])
def test_the_fifteenth_is_the_last_day(day, late):
    for invoice in _bill(day).values():
        findings = [a for a in invoice.check() if a.code == "deferred_late"]
        assert bool(findings) is late
        if late:
            assert "15/01/2027" in findings[0].message
            assert "art. 72 c.4" in findings[0].message       # del testo unico: siamo nel 2027


# ── il reso ────────────────────────────────────────────────────────────────


def test_a_return_and_then_the_rest(invoices):
    """Torna una confezione di pastiglie su due; poi si storna ciò che resta."""
    invoice, sdi = invoices["Officina Alfa S.n.c."], _sdi()
    returned = credit_note_for(invoice, number="NC-1/2027", date=TODAY, lines={0: 1},
                               reason="Reso di una confezione")
    line, = returned.lines
    assert (line.quantity, line.total) == (D(1), D("76.00"))
    assert [(d.percent, d.amount) for d in line.discounts] == [(D(5), D("4.00"))]
    assert line.all_article_codes() == invoice.lines[0].all_article_codes()
    assert returned.total_document() == D("92.72")

    rest = credit_note_for(invoice, number="NC-2/2027", date=TODAY, already_credited=[returned])
    assert rest.total_document() == D("374.16")
    assert returned.total_document() + rest.total_document() == invoice.total_document()
    assert credit_balance(invoice, [returned, rest]).fully_credited

    for progressive, note in enumerate((returned, rest), start=10):
        assert note.check() == []
        file = _file(note, f"{progressive:05d}")
        root = assert_valid(file.content, FatturaPASchema.V1_2_4)
        assert root.findtext(".//TipoDocumento") == "TD04"
        assert root.findtext(".//DatiFattureCollegate/IdDocumento") == invoice.number
        assert check_sdi_file(file.content, filename=file.filename, received_on=TODAY).findings == []
        assert sdi.simulate(note, progressivo_invio=f"{progressive:05d}").state is InvoiceState.DELIVERED
