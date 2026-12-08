"""Il bollo virtuale non è un debito del cliente (0.12.1).

Fino alla 0.12.0 ``total_document`` sommava ``stamp_duty`` sempre: una fattura
esente da 100 euro col bollo non riaddebitato chiedeva al cliente 102,00
(``ImportoTotaleDocumento`` e ``ImportoPagamento``), e con la riga di
riaddebito di :func:`apply_stamp_duty` ne chiedeva 104,00, i 2 euro contati
due volte. Lo stesso nel PDF, negli incassi, in UBL e CII (una maggiorazione di
2,00 a carico del compratore), nelle note di credito e nel saldo dopo gli
acconti.

Fonti (rilette l'8 dicembre 2026): specifiche tecniche FatturaPA 1.10,
Allegato A («DatiBollo [...] va valorizzato BolloVirtuale, mentre ImportoBollo è
opzionale»; «ImportoTotaleDocumento: importo totale del documento comprensivo di
imposta a debito del cessionario/committente»); Agenzia delle Entrate, «L'imposta
di bollo sulle fatture elettroniche», giugno 2026 (il bollo lo versa chi emette,
2 euro qualunque sia ImportoBollo); Agenzia delle Entrate, Regole tecniche
fatturazione europea v2.7 del 20 novembre 2026, BR-IT-DC-480 e mappatura
2.1.1.6.1–2.1.1.6.2 (in EN 16931 il bollo è una maggiorazione di importo zero,
codice SAE, motivo BOLLO, categoria Z; zero «in caso di mancato addebito»).
"""
from __future__ import annotations

import base64
import dataclasses
import re
import zlib
from datetime import date
from decimal import Decimal

import pytest
from lxml import etree

from einvoice import (
    STAMP_DUTY_AMOUNT,
    Address,
    AllowanceCharge,
    Collection,
    DocumentType,
    Invoice,
    LineItem,
    Party,
    Payment,
    PaymentMeans,
    PaymentStatus,
    Quote,
    VatNature,
    amount_due,
    apply_stamp_duty,
    build_fattura_xml,
    compare_declared_totals,
    credit_balance,
    credit_note_for,
    invoice_balance,
    parse_invoice,
)
from einvoice.commerce import advance_invoice, balance_invoice
from einvoice.formats import get_renderer
from einvoice.mock.rules import check_en16931, read_en16931
from test_fatturapa_schema import SCHEMA

DAY = date(2026, 12, 7)
SELLER = Party(name="Studio Medico Srl", vat_number="07643520567",
               address=Address("Via Roma 1", "20100", "Milano", "MI"))
BUYER = Party(name="Mario Rossi", tax_code="RSSMRA80A01F205X",
              address=Address("Via Verdi 9", "00100", "Roma", "RM"))
UBL = {"cac": "urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2",
       "cbc": "urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2"}
CII = {"ram": "urn:un:unece:uncefact:data:standard:ReusableAggregateBusinessInformationEntity:100",
       "udt": "urn:un:unece:uncefact:data:standard:UnqualifiedDataType:100"}


def _exempt(amount: str = "100", nature: VatNature = VatNature.EXEMPT) -> LineItem:
    return LineItem("Visita specialistica", Decimal("1"), Decimal(amount), Decimal("0"),
                    nature=nature)


def _invoice(*lines: LineItem, **kw) -> Invoice:
    base: dict = {
        "number": "12/2026", "date": DAY, "seller": SELLER, "buyer": BUYER,
        "lines": list(lines) or [_exempt()],
        "payments": [Payment(PaymentMeans.CASH, due_date=DAY)],
    }
    base.update(kw)
    return Invoice(**base)


def _stamped(**kw) -> Invoice:
    """Fattura esente da 100 euro, bollo dichiarato e pagato da chi emette."""
    stamped = apply_stamp_duty(_invoice(**kw))
    assert stamped.stamp_duty == STAMP_DUTY_AMOUNT, "positive control: the bollo is due"
    return stamped


def _recharged(nature: VatNature = VatNature.EXEMPT) -> Invoice:
    """La stessa, col bollo riaddebitato al cliente da una riga."""
    return apply_stamp_duty(_invoice(), recharge_nature=nature)


def _fatturapa(invoice: Invoice) -> etree._Element:
    xml = build_fattura_xml(invoice)
    root = etree.fromstring(xml)
    assert SCHEMA.validate(root), SCHEMA.error_log
    return root


def _pdf_text(pdf: bytes) -> bytes:
    """The decoded page streams: ReportLab writes them ASCII85 over Flate."""
    out = []
    for stream in re.findall(rb"stream\r?\n(.*?)\r?\n?endstream", pdf, re.S):
        data = stream.strip()
        try:
            if data.endswith(b"~>"):
                data = base64.a85decode(data[:-2])
            out.append(zlib.decompress(data))
        except (ValueError, zlib.error):
            out.append(stream)
    return b"\n".join(out)


def _new_findings(invoice: Invoice, standard: str) -> list[str]:
    """The EN 16931 findings the bollo adds to the same document without it."""
    def codes(doc: Invoice) -> list[str]:
        xml = get_renderer(standard).render(doc).content
        return sorted(f.code for f in check_en16931(read_en16931(xml)))

    without = codes(dataclasses.replace(invoice, stamp_duty=None))
    return [code for code in codes(invoice) if code not in without]


def _payable(xml: bytes, standard: str) -> str:
    root = etree.fromstring(xml)
    if standard == "ubl":
        return root.findtext("cac:LegalMonetaryTotal/cbc:PayableAmount", namespaces=UBL)
    return root.findtext(".//ram:DuePayableAmount", namespaces=CII)


# ── il bollo non riaddebitato non è in nessun totale ──────────────────────


def test_an_exempt_invoice_with_the_bollo_asks_the_buyer_for_the_lines_only():
    invoice = _stamped()

    assert invoice.total_document() == invoice.total_payable() == Decimal("100.00")
    root = _fatturapa(invoice)
    assert root.findtext(".//DatiBollo/BolloVirtuale") == "SI"
    assert root.findtext(".//DatiBollo/ImportoBollo") == "2.00"
    assert root.findtext(".//ImportoTotaleDocumento") == "100.00"
    assert root.findtext(".//DettaglioPagamento/ImportoPagamento") == "100.00"
    assert [r.findtext("ImponibileImporto") for r in root.iter("DatiRiepilogo")] == ["100.00"]
    assert compare_declared_totals(build_fattura_xml(invoice))["difference"] == 0


def test_the_simplified_invoice_leaves_it_out_of_its_amounts_too():
    simplified = _stamped(document_type=DocumentType.SIMPLIFIED_INVOICE)
    xml = build_fattura_xml(simplified)
    root = etree.fromstring(xml)

    assert root.findtext(".//BolloVirtuale") == "SI"
    assert [d.findtext("Importo") for d in root.iter("DatiBeniServizi")] == ["100.00"]
    assert simplified.total_document() == Decimal("100.00")


@pytest.mark.parametrize("standard", ["ubl", "cii"])
def test_en16931_marks_the_bollo_with_a_zero_charge_as_the_cius_it_wants(standard):
    """BR-IT-DC-480: reason code SAE, reason BOLLO, amount 0, category Z. Up to
    0.12.0 it was a 2.00 charge in «O», which every total included."""
    invoice = _stamped()
    xml = get_renderer(standard).render(invoice).content
    root = etree.fromstring(xml)

    assert _payable(xml, standard) == "100.00"
    if standard == "ubl":
        marks = root.findall("cac:AllowanceCharge", UBL)
        assert [(m.findtext("cbc:ChargeIndicator", namespaces=UBL),
                 m.findtext("cbc:AllowanceChargeReasonCode", namespaces=UBL),
                 m.findtext("cbc:AllowanceChargeReason", namespaces=UBL),
                 m.findtext("cbc:Amount", namespaces=UBL),
                 m.findtext("cac:TaxCategory/cbc:ID", namespaces=UBL),
                 m.findtext("cac:TaxCategory/cbc:Percent", namespaces=UBL)) for m in marks] == [
            ("true", "SAE", "BOLLO", "0.00", "Z", "0.00")]
        money = root.find("cac:LegalMonetaryTotal", UBL)
        assert money.findtext("cbc:TaxExclusiveAmount", namespaces=UBL) == "100.00"
        assert money.findtext("cbc:ChargeTotalAmount", namespaces=UBL) == "0.00"   # BR-CO-12
        breakdown = {s.findtext("cac:TaxCategory/cbc:ID", namespaces=UBL):
                     s.findtext("cbc:TaxableAmount", namespaces=UBL)
                     for s in root.iterfind("cac:TaxTotal/cac:TaxSubtotal", UBL)}
    else:
        marks = root.findall(".//ram:ApplicableHeaderTradeSettlement/"
                             "ram:SpecifiedTradeAllowanceCharge", CII)
        assert [[child.tag.split("}")[1] for child in m] for m in marks] == [
            ["ChargeIndicator", "ActualAmount", "ReasonCode", "Reason", "CategoryTradeTax"]]
        assert [(m.findtext("ram:ChargeIndicator/udt:Indicator", namespaces=CII),
                 m.findtext("ram:ReasonCode", namespaces=CII),
                 m.findtext("ram:Reason", namespaces=CII),
                 m.findtext("ram:ActualAmount", namespaces=CII),
                 m.findtext("ram:CategoryTradeTax/ram:CategoryCode", namespaces=CII))
                for m in marks] == [("true", "SAE", "BOLLO", "0.00", "Z")]
        assert root.findtext(".//ram:TaxBasisTotalAmount", namespaces=CII) == "100.00"
        assert root.findtext(".//ram:ChargeTotalAmount", namespaces=CII) == "0.00"
        breakdown = {t.findtext("ram:CategoryCode", namespaces=CII):
                     t.findtext("ram:BasisAmount", namespaces=CII)
                     for t in root.iterfind(".//ram:ApplicableHeaderTradeSettlement/"
                                            "ram:ApplicableTradeTax", CII)}
    assert breakdown == {"E": "100.00", "Z": "0.00"}                    # BR-Z-01
    assert check_en16931(read_en16931(xml)) == []


@pytest.mark.parametrize("standard", ["ubl", "cii"])
def test_a_flat_rate_invoice_is_e_and_the_mark_is_z(standard):
    """N2.2 (forfettari), the most common bollo, is "E" in the AgID mapping
    (Appendice 5.1), not "O" as up to 0.12.0. No nature is "O" any more, so the
    mark is always "Z", beside a "Z" breakdown of zero, and the recharge line
    with N1 is "Z" too."""
    invoice = apply_stamp_duty(_invoice(_exempt("100", VatNature.NOT_SUBJECT),
                                        seller=dataclasses.replace(SELLER, tax_regime="RF19")),
                               recharge_nature=VatNature.EXCLUDED)
    assert invoice.stamp_duty, "positive control: the bollo is due"
    xml = get_renderer(standard).render(invoice).content
    root = etree.fromstring(xml)

    if standard == "ubl":
        mark = root.find("cac:AllowanceCharge", UBL)
        assert mark.findtext("cac:TaxCategory/cbc:ID", namespaces=UBL) == "Z"
        breakdown = {s.findtext("cac:TaxCategory/cbc:ID", namespaces=UBL):
                     s.findtext("cbc:TaxableAmount", namespaces=UBL)
                     for s in root.iterfind("cac:TaxTotal/cac:TaxSubtotal", UBL)}
    else:
        mark = root.find(".//ram:ApplicableHeaderTradeSettlement/"
                         "ram:SpecifiedTradeAllowanceCharge", CII)
        assert mark.findtext("ram:CategoryTradeTax/ram:CategoryCode", namespaces=CII) == "Z"
        breakdown = {t.findtext("ram:CategoryCode", namespaces=CII):
                     t.findtext("ram:BasisAmount", namespaces=CII)
                     for t in root.iterfind(".//ram:ApplicableHeaderTradeSettlement/"
                                            "ram:ApplicableTradeTax", CII)}
    assert breakdown == {"E": "100.00", "Z": "2.00"}        # the recharge line, N1
    assert _payable(xml, standard) == "102.00"
    assert check_en16931(read_en16931(xml)) == []


@pytest.mark.parametrize("standard", ["ubl", "cii"])
def test_the_mark_reads_back_as_the_bollo_not_as_money(standard):
    xml = get_renderer(standard).render(_stamped()).content
    again = parse_invoice(xml)

    assert again.stamp_duty == STAMP_DUTY_AMOUNT
    assert again.allowances_charges == []
    assert again.total_document() == Decimal("100.00")
    assert compare_declared_totals(xml)["difference"] == 0
    assert get_renderer(standard).render(again).content == xml


@pytest.mark.parametrize("standard", ["ubl", "cii"])
def test_on_a_credit_note_the_mark_is_the_allowance_the_agid_mapping_reads(standard):
    """Mappatura AgID 2.1.1.6.1: «Per la Nota di credito: se BT-98 = 95 allora
    BolloVirtuale = SI»."""
    note = apply_stamp_duty(credit_note_for(_stamped(), number="NC-1", date=DAY))
    xml = get_renderer(standard).render(note).content
    root = etree.fromstring(xml)

    if standard == "ubl":
        mark = root.find("cac:AllowanceCharge", UBL)
        assert (mark.findtext("cbc:ChargeIndicator", namespaces=UBL),
                mark.findtext("cbc:AllowanceChargeReasonCode", namespaces=UBL),
                mark.findtext("cbc:Amount", namespaces=UBL)) == ("false", "95", "0.00")
        assert root.findtext("cac:LegalMonetaryTotal/cbc:AllowanceTotalAmount",
                             namespaces=UBL) == "0.00"                   # BR-CO-11
    else:
        mark = root.find(".//ram:ApplicableHeaderTradeSettlement/"
                         "ram:SpecifiedTradeAllowanceCharge", CII)
        assert (mark.findtext("ram:ChargeIndicator/udt:Indicator", namespaces=CII),
                mark.findtext("ram:ReasonCode", namespaces=CII)) == ("false", "95")
        assert root.findtext(".//ram:AllowanceTotalAmount", namespaces=CII) == "0.00"
    assert _payable(xml, standard) == "100.00"
    assert _new_findings(note, standard) == []
    assert parse_invoice(xml).stamp_duty == STAMP_DUTY_AMOUNT


@pytest.mark.parametrize("standard", ["ubl", "cii"])
def test_a_discount_coded_95_without_the_word_bollo_stays_a_discount(standard):
    """95 is UNCL 5189 «Discount»: only the reason BOLLO beside it marks the bollo."""
    invoice = _invoice(LineItem("Vino", Decimal("1"), Decimal("200"), Decimal("22")))
    xml = get_renderer(standard).render(invoice).content.decode()
    if standard == "ubl":
        xml = xml.replace("</cac:PaymentMeans>", "</cac:PaymentMeans><cac:AllowanceCharge>"
                          "<cbc:ChargeIndicator>false</cbc:ChargeIndicator>"
                          "<cbc:AllowanceChargeReasonCode>95</cbc:AllowanceChargeReasonCode>"
                          "<cbc:AllowanceChargeReason>Sconto</cbc:AllowanceChargeReason>"
                          '<cbc:Amount currencyID="EUR">0.00</cbc:Amount>'
                          "<cac:TaxCategory><cbc:ID>S</cbc:ID><cbc:Percent>22.00</cbc:Percent>"
                          "<cac:TaxScheme><cbc:ID>VAT</cbc:ID></cac:TaxScheme></cac:TaxCategory>"
                          "</cac:AllowanceCharge>", 1)
    else:
        xml = xml.replace("<ram:SpecifiedTradeSettlementHeaderMonetarySummation>",
                          "<ram:SpecifiedTradeAllowanceCharge><ram:ChargeIndicator>"
                          "<udt:Indicator>false</udt:Indicator></ram:ChargeIndicator>"
                          "<ram:ActualAmount>0.00</ram:ActualAmount><ram:ReasonCode>95"
                          "</ram:ReasonCode><ram:Reason>Sconto</ram:Reason>"
                          "<ram:CategoryTradeTax><ram:TypeCode>VAT</ram:TypeCode>"
                          "<ram:CategoryCode>S</ram:CategoryCode><ram:RateApplicablePercent>"
                          "22.00</ram:RateApplicablePercent></ram:CategoryTradeTax>"
                          "</ram:SpecifiedTradeAllowanceCharge>"
                          "<ram:SpecifiedTradeSettlementHeaderMonetarySummation>", 1)
    again = parse_invoice(xml)
    assert again.stamp_duty is None
    assert [ac.reason for ac in again.allowances_charges] == ["Sconto"]


def test_the_pdf_shows_the_bollo_under_the_totals_not_in_them():
    pytest.importorskip("reportlab", reason="il PDF è l'extra [pdf]")
    from einvoice import invoice_pdf

    text = _pdf_text(invoice_pdf(_stamped()))
    assert b"(100.00 EUR)" in text                       # Totale
    assert b"102.00" not in text
    assert b"(Imposta di bollo assolta in modo virtuale: 2.00 EUR)" in text
    assert b"(Imposta di bollo)" not in text             # no row among the totals


def test_collections_close_the_invoice_at_the_lines_total():
    invoice = _stamped()
    assert amount_due(invoice) == Decimal("100.00")

    paid = invoice_balance(invoice, [Collection(on=DAY, amount=Decimal("100.00"))], as_of=DAY)
    assert (paid.status, paid.outstanding) == (PaymentStatus.PAID, Decimal("0.00"))


# ── riaddebitato: una riga, contata una volta ─────────────────────────────


@pytest.mark.parametrize("nature", [VatNature.EXEMPT, VatNature.EXCLUDED])
def test_a_recharged_bollo_is_counted_once_everywhere(nature):
    """The recharge line is what the buyer pays; DatiBollo still only declares.
    Up to 0.12.0: 104.00, the line plus the bollo again."""
    invoice = _recharged(nature)
    assert [ln.unit_price for ln in invoice.lines] == [Decimal("100"), Decimal("2.00")]

    assert invoice.total_document() == amount_due(invoice) == Decimal("102.00")
    root = _fatturapa(invoice)
    assert root.findtext(".//ImportoTotaleDocumento") == "102.00"
    assert root.findtext(".//DettaglioPagamento/ImportoPagamento") == "102.00"
    assert root.findtext(".//DatiBollo/BolloVirtuale") == "SI"
    for standard in ("ubl", "cii"):
        xml = get_renderer(standard).render(invoice).content
        assert _payable(xml, standard) == "102.00", standard
        assert parse_invoice(xml).total_document() == Decimal("102.00"), standard
        assert compare_declared_totals(xml)["difference"] == 0, standard
    paid = invoice_balance(invoice, [Collection(on=DAY, amount=Decimal("102.00"))], as_of=DAY)
    assert (paid.status, paid.outstanding) == (PaymentStatus.PAID, Decimal("0.00"))


def test_the_pdf_of_a_recharged_bollo_totals_it_once():
    pytest.importorskip("reportlab", reason="il PDF è l'extra [pdf]")
    from einvoice import invoice_pdf

    text = _pdf_text(invoice_pdf(_recharged()))
    assert b"(102.00 EUR)" in text
    assert b"104.00" not in text


def test_recharging_twice_still_adds_one_line():
    once = _recharged()
    assert apply_stamp_duty(once, recharge_nature=VatNature.EXEMPT).total_document() \
        == Decimal("102.00")


# ── note di credito, acconti e saldo ──────────────────────────────────────


def test_a_full_credit_note_gives_back_the_lines_not_the_bollo():
    """The bollo the issuer paid is not refunded, and the note's own bollo
    (credit notes are assessed like invoices) is not money either."""
    invoice = _stamped()
    assert credit_balance(invoice).total == Decimal("100.00")
    note = apply_stamp_duty(credit_note_for(invoice, number="NC-1", date=DAY))
    assert note.stamp_duty == STAMP_DUTY_AMOUNT, "positive control: the note declares it"

    assert note.total_document() == Decimal("100.00")
    assert _fatturapa(note).findtext(".//ImportoTotaleDocumento") == "100.00"
    assert credit_balance(invoice, [note]).fully_credited
    closed = invoice_balance(invoice, notes=[note], as_of=DAY)
    assert (closed.status, closed.outstanding) == (PaymentStatus.CANCELLED, Decimal("0.00"))


def test_a_full_credit_note_gives_back_a_recharged_bollo_once():
    invoice = _recharged()
    note = apply_stamp_duty(credit_note_for(invoice, number="NC-2", date=DAY))

    assert note.total_document() == Decimal("102.00")
    assert credit_balance(invoice, [note]).fully_credited


def test_advance_and_balance_add_up_to_the_quote_with_a_bollo_on_each():
    quote = Quote(number="P-7", date=DAY, seller=SELLER, buyer=BUYER, lines=[_exempt("1000")])
    advance = apply_stamp_duty(advance_invoice(quote, number="1/2026", date=DAY, percent=30))
    balance = apply_stamp_duty(balance_invoice(quote, [advance], number="2/2026", date=DAY))
    assert advance.stamp_duty and balance.stamp_duty, "positive control: both carry it"

    assert advance.total_document() == Decimal("300.00")
    assert balance.total_document() == Decimal("700.00")
    assert advance.total_document() + balance.total_document() == quote.total_document()


# ── lettura: il bollo riaddebitato senza riga da un altro programma ───────


def _charged_without_line(total: str) -> bytes:
    """Un FatturaPA come lo scrive chi riaddebita il bollo senza riga: i
    riepiloghi dicono 100,00 e il totale (e il pagamento) 100,00 + bollo."""
    root = _fatturapa(_stamped())
    root.find(".//ImportoTotaleDocumento").text = total
    root.find(".//DettaglioPagamento/ImportoPagamento").text = total
    return etree.tostring(root)


def test_a_bollo_charged_without_a_line_is_named_not_flagged():
    xml = _charged_without_line("102.00")

    result = compare_declared_totals(xml)
    assert result == {"declared": Decimal("102.00"), "computed": Decimal("100.00"),
                      "stamp_duty_recharged": Decimal("2.00"), "difference": Decimal("0.00")}


def test_inspect_says_it_and_does_not_fail(tmp_path, capsys):
    from einvoice.cli import main

    source = tmp_path / "ricevuta.xml"
    source.write_bytes(_charged_without_line("102.00"))
    assert main(["inspect", str(source)]) == 0
    out = capsys.readouterr().out
    assert "bollo        2.00 EUR addebitati al cessionario senza una riga" in out
    assert "DISALLINEAMENTO" not in out


def test_any_other_gap_is_still_a_gap(tmp_path, capsys):
    from einvoice.cli import main

    xml = _charged_without_line("103.00")
    result = compare_declared_totals(xml)
    assert (result["stamp_duty_recharged"], result["difference"]) == (None, Decimal("3.00"))
    source = tmp_path / "ricevuta.xml"
    source.write_bytes(xml)
    assert main(["inspect", str(source)]) == 1
    assert "DISALLINEAMENTO" in capsys.readouterr().out


def test_without_a_bollo_the_same_gap_is_a_gap():
    root = _fatturapa(_invoice(_exempt("50")))          # below the threshold: no bollo
    root.find(".//ImportoTotaleDocumento").text = "52.00"
    result = compare_declared_totals(etree.tostring(root))
    assert (result["stamp_duty_recharged"], result["difference"]) == (None, Decimal("2.00"))


@pytest.mark.parametrize("standard", ["ubl", "cii"])
def test_en16931_never_reports_a_recharge_outside_the_lines(standard):
    """In UBL and CII money asked of the buyer is a line or a charge: it is
    already in ``computed``."""
    result = compare_declared_totals(get_renderer(standard).render(_stamped()).content)
    assert result["stamp_duty_recharged"] is None


def test_an_amount_mark_from_another_sender_stays_money():
    """The AgID mapping writes ImportoBollo into BT-99 when the bollo is
    charged on: that charge is money the document asks for."""
    xml = get_renderer("ubl").render(_stamped()).content.decode()
    xml = xml.replace('<cbc:Amount currencyID="EUR">0.00</cbc:Amount>',
                      '<cbc:Amount currencyID="EUR">2.00</cbc:Amount>', 1)
    xml = xml.replace("<cbc:ChargeTotalAmount currencyID=\"EUR\">0.00",
                      "<cbc:ChargeTotalAmount currencyID=\"EUR\">2.00")
    for tag in ("TaxExclusiveAmount", "TaxInclusiveAmount", "PayableAmount"):
        xml = xml.replace(f'<cbc:{tag} currencyID="EUR">100.00', f'<cbc:{tag} currencyID="EUR">102.00')
    again = parse_invoice(xml)

    assert again.stamp_duty == Decimal("2.00")
    assert [(ac.amount, ac.is_charge) for ac in again.allowances_charges] == [
        (Decimal("2.00"), True)]
    assert compare_declared_totals(xml)["difference"] == 0


# ── lettura: DatiBollo senza importo, e la semplificata ───────────────────


@pytest.mark.parametrize("amount", [None, "0.00"])
def test_dati_bollo_is_the_bollo_whatever_importo_bollo_says(amount):
    """ImportoBollo is optional, and the AgID mapping writes zero when the bollo
    is not charged on. Reading only the amount lost the bollo on the way back."""
    root = _fatturapa(_stamped())
    importo = root.find(".//DatiBollo/ImportoBollo")
    if amount is None:
        importo.getparent().remove(importo)
    else:
        importo.text = amount
    assert SCHEMA.validate(root), SCHEMA.error_log
    again = parse_invoice(etree.tostring(root))

    assert again.stamp_duty == STAMP_DUTY_AMOUNT
    assert etree.fromstring(build_fattura_xml(again)).findtext(".//DatiBollo/BolloVirtuale") == "SI"


def test_the_simplified_invoice_keeps_its_bollo_through_the_round_trip():
    simplified = _stamped(document_type=DocumentType.SIMPLIFIED_INVOICE)
    xml = build_fattura_xml(simplified)
    again = parse_invoice(xml)

    assert again.stamp_duty == STAMP_DUTY_AMOUNT
    assert build_fattura_xml(again) == xml


# ── la regola, su ogni documento ──────────────────────────────────────────


def test_the_bollo_never_moves_a_total():
    """Same document with and without the bollo: the same money, in every format."""
    invoice = _invoice(_exempt("500"), LineItem("Certificato", Decimal("1"), Decimal("80"),
                                                Decimal("22")),
                       allowances_charges=[AllowanceCharge(Decimal("10"), vat_rate=Decimal("22"))],
                       rounding=Decimal("0.01"))
    stamped = dataclasses.replace(invoice, stamp_duty=Decimal("2.00"))

    assert stamped.total_document() == invoice.total_document()
    assert _fatturapa(stamped).findtext(".//ImportoTotaleDocumento") \
        == _fatturapa(invoice).findtext(".//ImportoTotaleDocumento")
    for standard in ("ubl", "cii"):
        with_bollo = get_renderer(standard).render(stamped).content
        assert _payable(with_bollo, standard) \
            == _payable(get_renderer(standard).render(invoice).content, standard)
        assert _new_findings(stamped, standard) == [], standard
