"""Fatture in Cloud: ciò che una fattura porta oltre alle righe, e con quale campo parte.

Sconti, bollo, ritenute, casse, riferimenti, periodi, tipi di documento, allegato. I campi vengono da
https://github.com/fattureincloud/openapi-fattureincloud e dalle guide in
https://developers.fattureincloud.it/docs/guides/, lette il 2026-12-27. Il file che torna qui è quello che
scriverebbe il pacchetto: l'invio finisce solo se il confronto non trova differenze.
"""
from __future__ import annotations

import ast
import asyncio
import dataclasses
import json
import random
from collections import Counter
from collections.abc import Iterator
from datetime import date, datetime
from decimal import Decimal
from email import message_from_bytes
from pathlib import Path

import httpx
import pytest
from lxml import etree

import einvoice.transport
from einvoice import Invoice, LineItem, Party
from einvoice.enums import DocumentType, PaymentMeans, TransportBy, VatExigibility, VatNature, WithholdingType
from einvoice.errors import (
    DocumentRejected,
    OutcomeUnknown,
    ProviderConfigError,
    ProviderError,
    ProviderUnreachable,
    ValidationError,
)
from einvoice.formats import get_renderer
from einvoice.formats.base import RenderedDocument
from einvoice.models import (
    Address,
    AllowanceCharge,
    ArticleCode,
    Attachment,
    Carrier,
    DocumentReference,
    ManagementData,
    Payment,
    SocialSecurityFund,
    TransportDetails,
    WithholdingTax,
    percent_discounts,
)
from einvoice.money import q2
from einvoice.pos import ReceiptReference, link_receipt
from einvoice.signer import sign_cades
from einvoice.transport._fic_amounts import item_rows, largest_rounding, payment_amounts, swaps_cents
from einvoice.transport._fic_attributes import Attributes, attributes_of
from einvoice.transport._fic_document import differences
from einvoice.transport._fic_vat import pick_vat_type, vat_ids
from test_fatturapa_schema import SCHEMA
from test_fattureincloud import VAT_TYPES, _in_test, _invoice, _send, _send_file, _transport, _wire, _xml
from test_signer import PASSPHRASE, _make_p12
from wire_tools import ScriptedWire, lost, ok

D = Decimal
DAY = date(2026, 12, 1)
SC, AC = ({"DettaglioLinee": {"TipoCessionePrestazione": kind}} for kind in ("SC", "AC"))
CREATE = "POST /c/7/issued_documents"
#: Il rifiuto della guida ai totali: niente è stato creato.
TOTALS = ok({"error": {"message": "Il totale dei pagamenti non corrisponde al totale da pagare.",
                       "validation_result": None},
             "extra": {"totals": {"amount_net": 60.62, "amount_due": 66.68, "payments_sum": 66.7}}}, 422)
UPLOADED = {"POST /issued_documents/attachment": ok({"data": {"attachment_token": "Z2V0dG9uZQ"}})}
PDF = Attachment("scontrino.pdf", b"%PDF-1.7 \xe2\xe3", "application/pdf")


def _line(price: str = "50.00", quantity: int | str = 2, rate: str = "22", **fields) -> LineItem:
    return LineItem("Cena", D(quantity), D(price), D(rate), **fields)


def _exempt(price: str = "100.00", reason: str = "Esente art. 10 n. 20") -> LineItem:
    return _line(price, 1, "0", nature=VatNature.EXEMPT, exemption_reason=reason)


def _sale(*lines: LineItem, **fields) -> Invoice:
    """Una cena da 100 euro più IVA, se non si dice altro."""
    return _invoice(**{"lines": list(lines) or [_line()], **fields})


def _from_file(invoice: Invoice, wire: ScriptedWire):
    return _send_file(get_renderer("fatturapa").render(invoice), wire)


@pytest.fixture(params=[_send, _from_file], ids=["model", "file"])
def send(request):
    """La fattura com'è, e riletta dal suo file: il documento deve essere lo stesso."""
    return request.param


def _posted(wire: ScriptedWire) -> list[dict]:
    """I documenti chiesti, coi numeri esatti."""
    return [json.loads(request.content, parse_float=D)["data"]
            for request, call in zip(wire.seen, wire.calls, strict=True) if call == CREATE]


def _sent(invoice: Invoice, send=_send, **routes) -> dict:
    """Il documento di una fattura arrivata fino in fondo."""
    wire = _wire(invoice, **routes)
    result = send(invoice, wire)
    assert result.status == "submitted", result.message
    document, = _posted(wire)
    return document


def _general(document: dict) -> dict:
    """Gli attributi avanzati del documento."""
    assert list(document["ei_raw"]) == ["FatturaElettronicaBody"]
    assert list(document["ei_raw"]["FatturaElettronicaBody"]) == ["DatiGenerali"]
    return document["ei_raw"]["FatturaElettronicaBody"]["DatiGenerali"]


def _shown(items: list[dict]) -> list[tuple]:
    return [(item["name"], item["net_price"], item["qty"], item["vat"]["id"]) for item in items]


# ── sconti e maggiorazioni ──────────────────────────────────────────────────


@pytest.mark.parametrize("price, quantity, percentages, expected", [
    ("480.00", 1, [15], "15"), ("50.00", 2, ["12.5"], "12.5"), ("100.00", 3, [40, 5], "43")])
def test_a_discount_in_percentage_has_a_field_of_its_own(send, price, quantity, percentages, expected):
    """``discount`` è una percentuale sola: «40+5» è il 43%."""
    line = _line(price, quantity, discounts=percent_discounts(price, quantity, *percentages))
    item, = _sent(_sale(line), send)["items_list"]
    assert (item["net_price"], item["qty"], item["discount"]) == (D(price), quantity, D(expected))
    assert "ei_raw" not in item


@pytest.mark.parametrize("price, quantity, percentage, name, off", [
    ("10.05", 1, "50", "Sconto 50% su Cena", "-5.02"),          # 5,025: due modi di arrotondare
    ("10.23", 1, "15", "Sconto 15% su Cena", "-1.53"),          # 8,6955: 8,70, oppure 8,695 e poi 8,69
    ("0.99", 7, "15", "Sconto 15% su Cena", "-1.04"),           # 0,84 per 7 fa 5,88, la riga vale 5,89
    ("3.333", 1, "10", "Sconto 10% su Cena", "-0.33"),          # il prezzo diventa 3,33 prima dello sconto
    ("10.00", 1, "33.333", "Sconto 33,333% su Cena", "-3.33"),  # uno sconto ha due decimali (articolo 415)
])
def test_a_percentage_that_could_move_a_cent_is_a_row(price, quantity, percentage, name, off):
    invoice = _sale(_line(price, quantity, discounts=percent_discounts(price, quantity, percentage)))
    item, discount = _sent(invoice)["items_list"]
    assert (item["net_price"], item["qty"]) == (D(price), quantity) and "discount" not in item
    assert _shown([discount]) == [(name, D(off), 1, 0)] and discount["ei_raw"] == SC
    assert q2(D(price) * quantity) + D(off) == invoice.taxable_total()


def test_a_surcharge_is_never_a_discount():
    """Il 10% in più di un centesimo non sposta niente, e il 10% in meno nemmeno."""
    item, = _sent(_sale(_line("0.01", 1, discounts=[AllowanceCharge(D(0), is_charge=True, percent=D(10))])))["items_list"]
    assert "discount" not in item


def test_a_discount_in_euro_is_a_row_with_its_sign():
    """https://help-center.fattureincloud.it/help/articolo/196: uno sconto in valore è una voce negativa."""
    line = _line(discounts=[AllowanceCharge(D("7.50"), reason="Buono  compleanno"),
                            AllowanceCharge(D("3.00"), is_charge=True)])
    items = _sent(_sale(line, _line("10.00", 1, "10")))["items_list"]
    assert _shown(items) == [("Cena", 50, 2, 0), ("Cena", 10, 1, 3),
                             ("Sconto su Cena (Buono compleanno)", D("-7.50"), 1, 0), ("Maggiorazione su Cena", 3, 1, 0)]
    assert [item.get("ei_raw") for item in items] == [None, None, SC, AC]


def test_a_long_name_is_cut_at_a_word():
    line = dataclasses.replace(_line(discounts=[AllowanceCharge(D(5))]), description=(
        "Abbonamento annuale alla sala pesi con accesso illimitato ai corsi, e un armadietto"))
    name = _sent(_sale(line))["items_list"][1]["name"]
    assert name == "Sconto su Abbonamento annuale alla sala pesi con accesso illimitato..."


def test_the_discount_of_a_return_has_no_label():
    """Su un reso lo sconto aumenta il totale: l'etichetta SC direbbe il contrario."""
    items = _sent(_sale(_line(), _line("10.00", -1, discounts=[AllowanceCharge(D("-2.00"))])))["items_list"]
    assert _shown(items)[2] == ("Sconto su Cena", 2, 1, 0) and "ei_raw" not in items[2]


def test_a_discount_on_the_document_is_a_row_at_its_rate(send):
    """Nella FatturaPA sono righe SC e AC, e il file riletto dà le stesse."""
    invoice = _sale(_line(), _line("20.00", 1, "10"), allowances_charges=[
        AllowanceCharge(D(5), vat_rate=D(10), reason="Sconto amici"), AllowanceCharge(D(2), is_charge=True)])
    items = _sent(invoice, send)["items_list"]
    assert _shown(items)[:3] == [("Cena", 50, 2, 0), ("Cena", 20, 1, 3), ("Sconto amici", -5, 1, 3)]
    assert _shown(items)[3][1:] == (2, 1, 0) and items[3]["name"].startswith("Maggiorazione")
    assert [item.get("ei_raw") for item in items] == [None, None, SC, AC]


@pytest.mark.parametrize("seed", range(3))
def test_the_rows_have_the_taxable_amounts_of_the_invoice(seed):
    """Aliquota per aliquota, in tutte e due le forme. Quella semplice non lascia niente da arrotondare."""
    r = random.Random(seed)
    for _ in range(120):
        lines = []
        for _ in range(r.randrange(1, 5)):
            places = r.choice([0, 2, 2, 3, 6])
            price, quantity = D(r.randrange(1, 10 ** (places + 3))).scaleb(-places), r.choice([1, 2, 7, "0.333", -1])
            line = _line(str(price), quantity, r.choice(["22", "10", "4"]))
            line.discounts = r.choice([
                [], percent_discounts(price, quantity, r.choice([5, 15, 33, "12.5"]), r.choice([0, 10])),
                [AllowanceCharge(q2(line.total / 7)), AllowanceCharge(q2(line.total / 9), is_charge=True)]])
            lines.append(line)
        invoice = _sale(*lines, allowances_charges=r.choice([[], [AllowanceCharge(D("1.37"))]]))
        expected = {s.vat_rate: s.taxable for s in invoice.vat_summary()}
        for plain in (False, True):
            rows = item_rows(invoice, Attributes(), plain=plain)
            found: Counter[D] = Counter()
            for row in rows:
                price = q2(row.line.unit_price) if plain else row.line.unit_price
                found[row.line.vat_rate] += q2(price * row.line.quantity * (1 - D(row.discount or 0) / 100))
            assert {rate: found[rate] for rate in expected} == expected
        assert all(row.discount is None and row.line.unit_price == q2(row.line.unit_price) for row in rows)
        assert [row.line.quantity for row in rows[:len(lines)]] == [line.quantity for line in lines]


# ── gli arrotondamenti ──────────────────────────────────────────────────────


def _refusing(invoice: Invoice, *answers: httpx.Response) -> ScriptedWire:
    """Un account che rifiuta le prime richieste e accetta le altre."""
    left = [*answers]
    return _wire(invoice, **{CREATE: lambda _: left.pop(0) if left else ok({"data": {"id": 42}})})


def test_prices_with_many_decimals_leave_again_with_two():
    """«They will automatically be rounded to 2 digits before doing any calculation»: scorporando un prezzo al
    pubblico il totale non torna, e la differenza va in una riga."""
    invoice = _sale(LineItem.from_gross("Coperto", 4, "2.50", 10), LineItem.from_gross("Tagliata", 3, "18.90", 10))
    wire = _refusing(invoice, TOTALS)
    assert _send(invoice, wire).status == "submitted"
    first, second = _posted(wire)
    assert _shown(first["items_list"]) == [("Coperto", D("2.272727"), 4, 3), ("Tagliata", D("17.181818"), 3, 3)]
    assert _shown(second["items_list"]) == [("Coperto", D("2.27"), 4, 3), ("Tagliata", D("17.18"), 3, 3),
                                            ("Arrotondamento", D("0.02"), 1, 3)]
    del first["items_list"], second["items_list"]
    assert first == second


@pytest.mark.parametrize("quantity, asked", [(251, 2), (252, 1)])
def test_a_difference_over_one_euro_is_not_hidden_in_a_row(quantity, asked):
    """0,014 euro al pezzo: Fatture in Cloud ne farebbe 0,01. A 252 pezzi mancano 1,01 euro."""
    invoice = _sale(_line("0.014", quantity))
    wire = _refusing(invoice, TOTALS)
    if asked == 2:
        assert _send(invoice, wire).status == "submitted"
        assert _shown(_posted(wire)[1]["items_list"])[1] == ("Arrotondamento", 1, 1, 0)
    else:
        with pytest.raises(DocumentRejected, match="più di un euro: servono prezzi con due decimali"):
            _send(invoice, wire)
    assert len(_posted(wire)) == asked


@pytest.mark.parametrize("price, answer", [
    ("50.00", TOTALS),  # non c'è un'altra forma: a non tornare sono i pagamenti
    ("0.014", ok({"error": {"message": "Invalid request.", "validation_result": {
        "data.items_list.0.name": ["The name must be a string."]}}}, 422)),
])
def test_a_refusal_that_is_not_about_rounding_is_not_tried_again(price, answer):
    invoice = _sale(_line(price))
    wire = _refusing(invoice, answer)
    with pytest.raises(DocumentRejected):
        _send(invoice, wire)
    assert len(_posted(wire)) == 1


def test_a_lost_creation_is_not_tried_again():
    invoice = _sale(_line("0.014"))
    wire = _wire(invoice, **{CREATE: lost()})
    with pytest.raises(OutcomeUnknown):
        _send(invoice, wire)
    assert len(_posted(wire)) == 1


def test_two_rates_that_would_swap_a_cent_leave_at_once_with_two_decimals(send):
    """0,335 per 2 diventa 0,68, 0,334 per 2 diventa 0,66: il totale torna, e Fatture in Cloud accetterebbe una
    fattura con altri imponibili."""
    invoice = _sale(_line("0.335"), _line("0.334", rate="10"))
    assert swaps_cents(invoice, item_rows(invoice, Attributes()))
    assert _shown(_sent(invoice, send)["items_list"]) == [
        ("Cena", D("0.34"), 2, 0), ("Cena", D("0.33"), 2, 3),
        ("Arrotondamento", D("-0.01"), 1, 0), ("Arrotondamento", D("0.01"), 1, 3)]


@pytest.mark.parametrize("lines", [
    [_line()], [_line("0.335")], [_line("0.335"), _line("0.334")],  # una sola aliquota: il totale cambia, o torna tutto
    [_line("0.335"), _line("0.332", rate="10")]])
def test_the_usual_form_is_the_first_everywhere_else(lines):
    invoice = _sale(*lines)
    assert not swaps_cents(invoice, item_rows(invoice, Attributes()))
    assert [item["net_price"] for item in _sent(invoice)["items_list"]] == [line.unit_price for line in lines]


def test_the_vat_of_a_split_payment_does_not_count_in_the_total():
    """Gli imponibili si scambiano un centesimo e l'IVA cambia: se la versa il cliente, il totale torna."""
    lines = [_line("0.325"), _line("0.334", rate="10")]
    usual, split = _sale(*lines), _sale(*lines, exigibility=VatExigibility.SPLIT_PAYMENT)
    assert [swaps_cents(invoice, item_rows(invoice, Attributes())) for invoice in (usual, split)] == [False, True]


EXCLUDED = {"id": 21, "value": 0, "ei_type": "1", "description": "Escluso Art.15"}


def _entries(*texts: str, nature: str = "4") -> list[dict]:
    return [{"id": number, "value": 0, "ei_type": nature, "description": text} for number, text in enumerate(texts, 70)]


def _account(*entries: dict) -> dict:
    """Le aliquote consuete, e queste."""
    return {"GET /info/vat_types": ok({"data": [*VAT_TYPES.json()["data"], *entries]})}


def _with_row(invoice: Invoice) -> Invoice:
    """La fattura come la scrive Fatture in Cloud: l'arrotondamento è una riga."""
    row = LineItem("Arrotondamento", D(1), invoice.rounding, D(0), nature=VatNature.EXCLUDED)
    return dataclasses.replace(invoice, lines=[*invoice.lines, row], rounding=None)


@pytest.mark.parametrize("rounding, due", [("0.01", "122.01"), ("-0.02", "121.98")])
def test_the_rounding_of_the_document_is_a_row_outside_vat(send, rounding, due):
    """La strada di https://help-center.fattureincloud.it/help/articolo/306: una riga col valore che manca, «articolo
    non imponibile». Il pacchetto la usa per far dire alla fattura il totale dello scontrino o dell'acconto."""
    invoice = _sale(rounding=D(rounding))
    wire = _wire(_with_row(invoice), **_account(EXCLUDED))
    assert send(invoice, wire).status == "submitted"
    document, = _posted(wire)
    assert document["items_list"][1] == {
        "name": "Arrotondamento", "code": None, "qty": 1, "measure": None, "net_price": D(rounding),
        "vat": {"id": 21, "value": 0}, "not_taxable": True}
    assert "not_taxable" not in document["items_list"][0]
    assert [payment["amount"] for payment in document["payments_list"]] == [D(due)]


def test_the_rounding_of_the_document_is_the_last_row():
    """Dopo gli sconti: i numeri delle righe citati nei riferimenti restano quelli."""
    line = _line("10.05", 1, discounts=percent_discounts("10.05", 1, 50))
    invoice = _sale(line, _line("0.014"), allowances_charges=[AllowanceCharge(D(1))], rounding=D("0.01"))
    for plain in (False, True):
        rows = item_rows(invoice, Attributes(), plain=plain)
        assert [row.not_taxable for row in rows] == [False] * (len(rows) - 1) + [True]
        assert sum(q2(q2(row.line.unit_price) * row.line.quantity) for row in rows) == q2(
            invoice.taxable_total() + D("0.01")) or not plain
        assert not swaps_cents(invoice, rows)
    assert largest_rounding(rows) == D("0.01"), "quella delle righe, 0,028 invece di 0,02"


@pytest.mark.parametrize("day, entries, expected", [
    (date(2026, 12, 4), ["Escluso art. 29 del D.Lgs. 10/2026", "Escluso Art.15"], 71),
    (date(2027, 1, 4), ["Escluso Art.15", "Escluso art. 29 del D.Lgs. 10/2026"], 71),
    (date(2026, 12, 4), ["Spese anticipate", "Cauzioni"], 70),  # per un centesimo va bene la prima
])
def test_the_rate_of_a_rounding_is_not_asked(day, entries, expected):
    wire = _wire(_with_row(_sale(rounding=D("0.01"), date=day)), **_account(*_entries(*entries, nature="1")))
    assert _send(_sale(rounding=D("0.01"), date=day), wire).status == "submitted"
    assert _posted(wire)[0]["items_list"][1]["vat"]["id"] == expected


def test_a_rounding_follows_the_other_rows_outside_vat():
    """Quella scelta da chi programma, o quella di una riga che dice il suo riferimento."""
    row = LineItem("Bollo in fattura", D(1), D(2), D(0), nature=VatNature.EXCLUDED, exemption_reason="Cauzioni")
    invoice = _sale(row, rounding=D("0.01"))
    entries = _account(*_entries("Escluso Art.15", "Cauzioni", nature="1"))
    for extra, expected in (({}, [71, 71]), ({"vat_ids": {"N1": 5}}, [5, 5])):
        wire = _wire(_with_row(invoice), **entries)
        assert _send(invoice, wire, **extra).status == "submitted"
        assert [item["vat"]["id"] for item in _posted(wire)[0]["items_list"]] == expected


def test_a_rounding_needs_a_rate_outside_vat():
    with pytest.raises(ProviderConfigError, match=r"nessuna aliquota IVA con la natura N1 .* alla voce Aliquote IVA"):
        _send(_sale(rounding=D("0.01")), _wire(_sale()))


def test_no_rounding_row_is_worth_nothing():
    assert largest_rounding(item_rows(_sale(), Attributes(), plain=True)) == 0


# ── bollo, casse, ritenute, pagamenti ───────────────────────────────────────


def test_the_stamp_duty_has_a_field_and_is_not_owed_by_the_customer(send):
    """``stamp_duty``, guida alla creazione, passo 5: lo versa chi emette."""
    document = _sent(_sale(_exempt(), stamp_duty=D("2.00")), send)
    assert document["stamp_duty"] == 2 and [p["amount"] for p in document["payments_list"]] == [100]


def test_a_stamp_duty_charged_to_the_customer_is_also_a_row():
    """https://help-center.fattureincloud.it/help/articolo/142: la voce «Bollo in fattura», esclusa dall'IVA."""
    charged = LineItem("Bollo in fattura", D(1), D(2), D(0), nature=VatNature.EXCLUDED)
    invoice = _sale(_exempt(), charged, stamp_duty=D("2.00"))
    wire = _wire(invoice)
    assert _send(invoice, wire, vat_ids={"N1": 21, "N4": 51}).status == "submitted"
    document, = _posted(wire)
    assert _shown(document["items_list"])[1] == ("Bollo in fattura", 2, 1, 21)
    assert document["stamp_duty"] == 2 and document["payments_list"][0]["amount"] == 102


def _tax(amount: str, rate: str = "20", kind: str = "RT01", reason: str = "A") -> WithholdingTax:
    return WithholdingTax(D(amount), D(rate), WithholdingType(kind), reason)


def _fund(kind: str, amount: str = "4.00", taxable: str | None = "100.00", **fields) -> SocialSecurityFund:
    return SocialSecurityFund(kind, D(4), D(amount), taxable and D(taxable), D(22), **fields)


def _withholding(rate: str, taxable: str, reason: str = "A") -> dict:
    return {"withholding_tax": D(rate), "amount_withholding_tax_taxable": D(taxable), "ei_withholding_tax_causal": reason}


@pytest.mark.parametrize("fields, due, expected", [
    # Una parcella: la cassa non paga la ritenuta.
    ({"funds": [_fund("TC01")], "withholdings": [_tax("20.00")]}, "106.88",
     {"cassa": 4, "amount_cassa_taxable": 100, "ei_cassa_type": "TC01", **_withholding("20", "100")}),
    # La rivalsa INPS ha un campo suo, e la paga.
    ({"funds": [_fund("TC22", withheld=True)], "withholdings": [_tax("20.80")]}, "106.08",
     {"rivalsa": 4, "amount_rivalsa_taxable": 100, **_withholding("20", "104")}),
    ({"funds": [_fund("TC01"), _fund("TC22", "4.16", "104.00")]}, "131.96",
     {"cassa": 4, "amount_cassa_taxable": 100, "ei_cassa_type": "TC01", "rivalsa": 4, "amount_rivalsa_taxable": 104}),
    # Due casse, e una senza il suo imponibile: è quello delle righe.
    ({"funds": [_fund("TC04", taxable=None), _fund("TC03", "2.00", "50.00")]}, "129.32",
     {"cassa": 4, "amount_cassa_taxable": 100, "ei_cassa_type": "TC04",
      "cassa2": 4, "amount_cassa2_taxable": 50, "ei_cassa2_type": "TC03"}),
    # Agenti e mediatori: su metà, o su un quinto.
    ({"withholdings": [_tax("11.50", "23", "RT02", "R")]}, "110.50", _withholding("23", "50", "R")),
    ({"withholdings": [_tax("4.60", "23", "RT01", "R")]}, "117.40", _withholding("23", "20", "R")),
    # Dall'importo si ricaverebbe un altro centesimo: si prova prima l'imponibile consueto.
    ({"lines": [_line("101.01", 1)], "withholdings": [_tax("11.62", "23", "RT02", "R")]}, "111.61",
     _withholding("23", "50.51", "R")),
    ({"lines": [_line("101.01", 1)], "withholdings": [_tax("24.16", "23", "RT01", "R")],
      "funds": [_fund("TC22", "4.04", "101.01", withheld=True), _fund("TC01", "4.20", "105.05")]}, "109.13",
     {"rivalsa": 4, "amount_rivalsa_taxable": D("101.01"), "cassa": 4, "amount_cassa_taxable": D("105.05"),
      "ei_cassa_type": "TC01", **_withholding("23", "105.05", "R")}),
    # Un imponibile che non è nessuno di quelli consueti si ricava dall'importo.
    ({"withholdings": [_tax("7.77")]}, "114.23", _withholding("20", "38.85")),
    # Con quella INPS dei collaboratori.
    ({"withholdings": [_tax("20.00"), _tax("9.19", "9.19", "RT03", "ZO")]}, "92.81",
     {**_withholding("20", "100"), "other_withholding_tax": D("9.19"), "amount_other_withholding_tax_taxable": 100,
      "ei_other_withholding_tax_type": "RT03", "ei_other_withholding_tax_causal": "ZO"}),
])
def test_a_contribution_leaves_with_its_taxable_amount_in_euro(send, fields, due, expected):
    """In euro e non in percentuale: così a Fatture in Cloud resta un prodotto solo da fare."""
    document = _sent(_sale(**fields), send)
    assert {name: value for name, value in document.items()
            if any(part in name for part in ("cassa", "rivalsa", "withholding"))} == expected
    assert [payment["amount"] for payment in document["payments_list"]] == [D(due)]


@pytest.mark.parametrize("amounts, expected", [
    ([None], ["100"]), (["122.00"], ["100"]), (["61.00", "61.00"], ["50", "50"]),
    (["40.67", "40.67", "40.66"], ["33.34", "33.33", "33.33"]),
    (["50.00", "50.00"], ["50", "50"]),    # già senza l'IVA
    (["60.00", "60.00"], ["60", "60"]),    # non tornano in nessun modo: lo dirà Fatture in Cloud
    (["132.00", "-10.00"], ["132", "-10"]),
])
def test_with_split_payment_every_instalment_loses_its_share_of_vat(amounts, expected):
    """L'IVA la versa il cliente, e ``ImportoPagamento`` nel file di partenza la conta ancora."""
    invoice = _sale(exigibility=VatExigibility.SPLIT_PAYMENT, payments=[
        Payment(PaymentMeans.BANK_TRANSFER, amount and D(amount)) for amount in amounts])
    assert payment_amounts(invoice) == [D(amount) for amount in expected]


def test_split_payment_goes_through_from_the_file():
    """Il file dice 122,00, e il documento veniva rifiutato per il totale."""
    document = _sent(_sale(exigibility=VatExigibility.SPLIT_PAYMENT), _from_file)
    assert document["use_split_payment"] is True and [p["amount"] for p in document["payments_list"]] == [100]


def test_the_instalments_keep_their_dates(send):
    days = [date(2027, 1, 31), date(2027, 2, 28)]
    invoice = _sale(payments=[Payment(PaymentMeans.BANK_TRANSFER, D(61), day, condition="TP01") for day in days])
    assert _sent(invoice, send)["payments_list"] == [
        {"amount": 61, "due_date": day.isoformat(), "status": "not_paid"} for day in days]


# ── gli attributi avanzati ──────────────────────────────────────────────────


def test_a_document_that_needs_nothing_more_has_the_fields_it_always_had(send):
    document = _sent(_sale(references=[DocumentReference("order", "ORD-1", DAY)],
                           causale="Cena aziendale"), send)
    assert set(document) == {"type", "entity", "date", "number", "numeration", "visible_subject", "currency",
                             "items_list", "payments_list", "use_split_payment", "e_invoice", "ei_data"}
    assert set(document["items_list"][0]) == {"name", "code", "qty", "measure", "net_price", "vat"}
    assert document["visible_subject"] == "Cena aziendale" and document["ei_data"]["od_number"] == "ORD-1"


@pytest.mark.parametrize("code", ["TD02", "TD03", "TD05", "TD06", "TD24", "TD25", "TD26"])
def test_the_other_types_are_invoices_with_a_code(send, code):
    """https://help-center.fattureincloud.it/help/articolo/306: il tipo si sceglie fra gli attributi avanzati."""
    document = _sent(_sale(document_type=DocumentType(code)), send)
    assert document["type"] == "invoice"
    assert _general(document) == {"DatiGeneraliDocumento": {"TipoDocumento": code}}


def test_references_beyond_the_two_fields_leave_all_together(send):
    """Un attributo avanzato nasconde lo stesso dato scritto nei campi (articolo 160): metà e metà si perderebbe
    qualcosa. I valori sono testi, e ciò che si ripete è un elenco."""
    document = _sent(_sale(_line(), _line("10.00", 1), references=[
        DocumentReference("order", "ORD-1", DAY, line_numbers=[1]), DocumentReference("order", "ORD-2"),
        DocumentReference("contract", "C/9", DAY), DocumentReference("invoice", "98/FPA", DAY),
        DocumentReference("ddt", "12", DAY, line_numbers=[1, 2])]), send)
    assert _general(document) == {
        "DatiOrdineAcquisto": [{"RiferimentoNumeroLinea": ["1"], "IdDocumento": "ORD-1", "Data": "2026-12-01"},
                               {"IdDocumento": "ORD-2"}],
        "DatiContratto": [{"IdDocumento": "C/9", "Data": "2026-12-01"}],
        "DatiFattureCollegate": [{"IdDocumento": "98/FPA", "Data": "2026-12-01"}],
        "DatiDDT": [{"NumeroDDT": "12", "DataDDT": "2026-12-01", "RiferimentoNumeroLinea": ["1", "2"]}]}
    assert not {"od_number", "original_document_type", "invoice_number"} & set(document["ei_data"])


@pytest.mark.parametrize("kind, reference, fields", [
    (DocumentType.INVOICE, "contract", {"original_document_type": "contratto", "od_number": "9", "od_date": "2026-12-01"}),
    (DocumentType.CREDIT_NOTE, "invoice", {"invoice_number": "9", "invoice_date": "2026-12-01"}),
    (DocumentType.INVOICE, "invoice", None), (DocumentType.INVOICE, "ddt", None),
])
def test_one_reference_uses_its_field_when_there_is_one(send, kind, reference, fields):
    """Una fattura che ne cita un'altra non ha un campo: ``invoice_number`` è della nota di credito."""
    document = _sent(_sale(document_type=kind, references=[DocumentReference(reference, "9", DAY)]), send)
    assert ("ei_raw" in document) is (fields is None)
    assert {k: v for k, v in document["ei_data"].items() if k.startswith(("od_", "original", "invoice"))} == (fields or {})


def test_the_buyers_reference_leaves_with_its_order(send):
    document = _sent(_sale(buyer_reference="COMM-7", references=[DocumentReference("order", "ORD-1")]), send)
    assert _general(document) == {
        "DatiOrdineAcquisto": [{"IdDocumento": "ORD-1", "CodiceCommessaConvenzione": "COMM-7"}]}


def test_goods_that_travel_with_the_invoice(send):
    carrier = Carrier("Corriere Srl", "01234567897", license_number="MI123")
    document = _sent(_sale(transport=TransportDetails(
        by=TransportBy.CARRIER, carrier=carrier, means="Furgone", packages=3, start=datetime(2026, 12, 27),
        incoterm="DAP", delivery_address=Address("Via Po 2", "10100", "Torino", "TO"))), send)
    transport = _general(document)["DatiTrasporto"]
    assert transport.pop("CausaleTrasporto").lower() == "vendita"
    assert transport == {
        "DatiAnagraficiVettore": {"IdFiscaleIVA": {"IdPaese": "IT", "IdCodice": "01234567897"},
                                  "Anagrafica": {"Denominazione": "Corriere Srl"}, "NumeroLicenzaGuida": "MI123"},
        "MezzoTrasporto": "Furgone", "NumeroColli": "3", "DataInizioTrasporto": "2026-12-27", "TipoResa": "DAP",
        "IndirizzoResa": {"Indirizzo": "Via Po 2", "CAP": "10100", "Comune": "Torino", "Provincia": "TO",
                          "Nazione": "IT"}}


@pytest.mark.parametrize("fields, expected", [
    ({"period_start": date(2026, 12, 1), "period_end": date(2026, 12, 31)},
     {"DataInizioPeriodo": "2026-12-01", "DataFinePeriodo": "2026-12-31"}),
    ({"management_data": [ManagementData("N.DOC.COMM", text="0123-0045", date=date(2026, 12, 4)), ManagementData("NB1")]},
     {"AltriDatiGestionali": [{"TipoDato": "N.DOC.COMM", "RiferimentoTesto": "0123-0045",
                               "RiferimentoData": "2026-12-04"}, {"TipoDato": "NB1"}]}),
    ({"article_code": "ART-1", "article_codes": [ArticleCode("EAN", "8001234567890")]},
     {"CodiceArticolo": [{"CodiceTipo": "INTERNO", "CodiceValore": "ART-1"},
                         {"CodiceTipo": "EAN", "CodiceValore": "8001234567890"}]}),
    ({"article_code": "8001234567890", "article_code_type": "EAN"},
     {"CodiceArticolo": [{"CodiceTipo": "EAN", "CodiceValore": "8001234567890"}]}),
])
def test_what_a_line_says_of_itself(send, fields, expected):
    """Ogni riga ha i suoi, e la prima, che non ne ha, resta com'era."""
    items = _sent(_sale(_line(), _line("10.00", 1, **fields)), send)["items_list"]
    assert "ei_raw" not in items[0] and items[1]["ei_raw"] == {"DettaglioLinee": expected}


def test_the_internal_code_has_its_field(send):
    item, = _sent(_sale(_line(article_code="ART-1")), send)["items_list"]
    assert item["code"] == "ART-1" and "ei_raw" not in item


def test_article_73(send):
    assert _general(_sent(_sale(art73=True), send)) == {"DatiGeneraliDocumento": {"Art73": "SI"}}


def test_a_long_reason_is_split_as_the_format_wants(send):
    """Oltre i 200 caratteri la verifica formale si ferma (articolo 271): la causale va divisa in più righe."""
    text = " ".join(["Prestazioni sportive del mese di dicembre, come da regolamento."] * 6)
    document = _sent(_sale(causale=text), send)
    pieces = _general(document)["DatiGeneraliDocumento"]["Causale"]
    assert " ".join(pieces) == text and max(map(len, pieces)) <= 200
    assert document["visible_subject"] == pieces[0]


def test_the_receipt_of_the_till_is_named_in_the_subject(send):
    invoice = link_receipt(_sale(causale="Cena"), ReceiptReference("0123-0045", date(2026, 12, 4), "99MEX012345"))
    subject = _sent(invoice, send)["visible_subject"]
    assert "Documento commerciale n. 0123-0045 del 04/12/2026" in subject and "RT 99MEX012345" in subject


# ── ciò che porta solo il file ──────────────────────────────────────────────


def _written(invoice: Invoice, *changes: tuple[str, str]) -> RenderedDocument:
    """Il file della fattura con altri elementi, ancora valido per lo schema ufficiale."""
    rendered = get_renderer("fatturapa").render(invoice)
    text = rendered.content.decode("utf-8")
    for before, after in changes:
        assert text.count(before) == 1, before
        text = text.replace(before, after)
    content = text.encode("utf-8")
    assert SCHEMA.validate(etree.fromstring(content)), SCHEMA.error_log
    return dataclasses.replace(rendered, content=content)


def _replying(rendered: RenderedDocument) -> ScriptedWire:
    return _wire(_sale(), **{"GET /42/e_invoice/xml": httpx.Response(200, content=rendered.content)})


END = "</DatiGeneraliDocumento>"
PUBLIC_WORKS = (
    END, f"{END}<DatiOrdineAcquisto><RiferimentoNumeroLinea>1</RiferimentoNumeroLinea><IdDocumento>ORD-1</IdDocumento>"
    "<NumItem>5</NumItem><CodiceCUP>J31B26000000001</CodiceCUP><CodiceCIG>Z1234567AB</CodiceCIG></DatiOrdineAcquisto>"
    "<DatiConvenzione><IdDocumento>CONV-2</IdDocumento></DatiConvenzione>"
    "<DatiRicezione><IdDocumento>RIC-3</IdDocumento></DatiRicezione>"
    "<DatiSAL><RiferimentoFase>2</RiferimentoFase></DatiSAL>")


def test_the_codes_of_a_public_contract_are_taken_from_the_file():
    """CIG, CUP, convenzione, ricezione e SAL il modello non li ha: prima si perdevano senza dirlo."""
    rendered = _written(
        _sale(), PUBLIC_WORKS,
        ("<Descrizione>Cena", "<TipoCessionePrestazione>AB</TipoCessionePrestazione><Descrizione>Cena"),
        ("</DettaglioLinee>", "<RiferimentoAmministrazione>UFF-1</RiferimentoAmministrazione></DettaglioLinee>"))
    wire = _replying(rendered)
    assert _send_file(rendered, wire).status == "submitted"
    document, = _posted(wire)
    assert _general(document) == {
        "DatiOrdineAcquisto": [{"RiferimentoNumeroLinea": ["1"], "IdDocumento": "ORD-1", "NumItem": "5",
                                "CodiceCUP": "J31B26000000001", "CodiceCIG": "Z1234567AB"}],
        "DatiConvenzione": [{"IdDocumento": "CONV-2"}], "DatiRicezione": [{"IdDocumento": "RIC-3"}],
        "DatiSAL": [{"RiferimentoFase": "2"}]}
    assert document["items_list"][0]["ei_raw"] == {"DettaglioLinee": {
        "TipoCessionePrestazione": "AB", "RiferimentoAmministrazione": "UFF-1"}}


def test_a_signed_file_says_the_same():
    rendered = _written(_sale(), PUBLIC_WORKS)
    signed = dataclasses.replace(rendered, filename=f"{rendered.filename}.p7m",
                                 content=sign_cades(rendered.content, _make_p12()[0], PASSPHRASE))
    plain, enveloped = _replying(rendered), _replying(rendered)
    assert _send_file(rendered, plain).status == _send_file(signed, enveloped).status == "submitted"
    assert _posted(plain) == _posted(enveloped)


def test_the_references_follow_the_rows():
    """Fatture in Cloud numera le righe nell'ordine in cui le riceve, e uno sconto di documento va in fondo: la
    riga 3 del file, scritta dopo lo sconto, per lei è la 2."""
    invoice = _sale(_line(), _line("10.00", 1), _line("7.00", 1), allowances_charges=[AllowanceCharge(D(5))],
                    references=[DocumentReference("ddt", "12", DAY, line_numbers=[2])])
    rendered = get_renderer("fatturapa").render(invoice)
    root = etree.fromstring(rendered.content)
    goods = root.find(".//DatiBeniServizi")
    goods.insert(1, goods.findall("DettaglioLinee")[-1])
    for number, row in enumerate(goods.findall("DettaglioLinee"), start=1):
        row.find("NumeroLinea").text = str(number)
    root.find(".//DatiDDT/RiferimentoNumeroLinea").text = "3"
    assert SCHEMA.validate(root), SCHEMA.error_log
    wire = _wire(invoice)
    moved = dataclasses.replace(rendered, content=etree.tostring(root, xml_declaration=True, encoding="UTF-8"))
    assert _send_file(moved, wire).status == "submitted"
    document, = _posted(wire)
    assert [item["net_price"] for item in document["items_list"]] == [50, 10, 7, -5]
    assert _general(document)["DatiDDT"][0]["RiferimentoNumeroLinea"] == ["2"]


@pytest.mark.parametrize("invoice, change, message", [
    (_sale(transport=TransportDetails(packages=3)),
     ("</DatiTrasporto>", "<DataOraConsegna>2026-12-27T10:00:00</DataOraConsegna></DatiTrasporto>"),
     "la data e l'ora di consegna della merce"),
    (_sale(funds=[_fund("TC01")]),
     ("</DatiCassaPrevidenziale>", "<RiferimentoAmministrazione>A</RiferimentoAmministrazione></DatiCassaPrevidenziale>"),
     "il riferimento dell'amministrazione sulla cassa previdenziale"),
])
def test_what_no_field_carries_stops_the_file(invoice, change, message):
    rendered = _written(invoice, change)
    wire = _replying(rendered)
    with pytest.raises(ValidationError, match=message):
        _send_file(rendered, wire)
    assert wire.seen == []


# ── l'aliquota col suo riferimento normativo ────────────────────────────────

ENTRIES = VAT_TYPES.json()["data"]


@pytest.mark.parametrize("reason", [
    "Esente art. 10 n. 20", "ESENTE ART.10, N. 20", "Esente articolo 10 numero 20", "Esente art. 10 n. 20 DPR 633/72",
    "Operazione esente ex art. 10, nr. 20, del D.P.R. 633/1972"])
def test_the_reference_of_the_line_chooses_the_rate(reason):
    assert pick_vat_type(_exempt(reason=reason), ENTRIES) == 51


@pytest.mark.parametrize("ours, theirs", [
    ("Esente art. 36-bis D.L. 75/2023", "Esente art.36 bis DL 75/23"),
    ("Operazione in franchigia da IVA art. 1, commi 54-89, L. 190/2014", "Regime forfettario art. 1 c. 54-89 Legge 190/2014"),
    ("Esclusa ex art. 29 D.Lgs. 10/2026", "Escluso art. 29 del D. Lgs. n. 10/2026"),
    ("Non imponibile art. 8, comma 1, lettera a)", "N.I. art. 8 c.1 lett.a DPR 633/72"),
])
def test_a_reference_is_the_same_written_in_another_way(ours, theirs):
    """Lo scrive chi emette, e nell'account lo ha scritto un'altra persona."""
    assert pick_vat_type(_exempt(reason=ours), _entries("Esente art. 10", theirs)) == 71


@pytest.mark.parametrize("ours, theirs", [
    ("Esente art. 1", ["Esente art. 10", "Esente art. 100"]), ("Esente lett. a", ["Esente lett. e", "Esente lett. i"]),
    ("Esente art. 10 n. 18", ["Esente art. 10 DPR 633/72", "Esente art. 36-bis"]), ("Esente n. 20", ["Esente", "Altro"]),
    ("Esente art. 10 n. 27", ["Esente art. 10 n. 27-ter", "Altro"]), ("Fuori campo art. 7", ["Non soggetto art. 7 ter", "Altro"]),
])
def test_another_article_is_not_the_same_reference(ours, theirs):
    with pytest.raises(ProviderConfigError, match="2 aliquote IVA"):
        pick_vat_type(_exempt(reason=ours), _entries(*theirs))


@pytest.mark.parametrize("reason", ["Esente", "Esente art. 10", "Esente art. 10 n. 2", "Altro", "", None])
def test_a_reference_of_no_rate_or_of_two_is_not_guessed(reason):
    with pytest.raises(ProviderConfigError, match=r"2 aliquote IVA con la natura N4: .*\(id 50\).*\(id 51\)"):
        pick_vat_type(_exempt(reason=reason), ENTRIES)


@pytest.mark.parametrize("day, expected", [(date(2026, 12, 31), 60), (date(2027, 1, 1), 61)])
def test_without_a_reference_the_usual_one_of_that_day_is_enough(day, expected):
    """Dal 2027 cita il testo unico; prima di cercare altro si prova con quello."""
    usual = [{"id": 60, "value": 0, "ei_type": "4", "description": VatNature.EXEMPT.default_exemption_reason},
             {"id": 61, "value": 0, "ei_type": "4", "description": VatNature.EXEMPT.testo_unico_reason}]
    assert pick_vat_type(_exempt(reason=""), [*ENTRIES, *usual], day) == expected


def test_two_lines_exempt_for_two_reasons_have_two_rates(send):
    invoice = _sale(_exempt("60.00", "Esente art. 10 n. 18"), _exempt("40.00", "Esente art. 10 n. 20"))
    if send is _from_file:  # il file ha un riferimento solo per natura
        invoice.lines[1].exemption_reason = invoice.lines[0].exemption_reason
    ids = [item["vat"]["id"] for item in _sent(invoice, send)["items_list"]]
    assert ids == ([50, 50] if send is _from_file else [50, 51])


def test_a_rate_given_by_the_program_is_for_all_its_lines():
    lines = [_exempt(reason="Esente art. 10 n. 18"), _exempt(reason="Esente art. 10 n. 20"), _line()]
    assert vat_ids(lines, {"N4": 1234}, ENTRIES) == {"N4": 1234, "22": 0}


def test_a_discount_takes_the_rate_of_its_line():
    line = dataclasses.replace(_exempt(reason="Esente art. 10 n. 20"), discounts=[AllowanceCharge(D(5))])
    items = _sent(_sale(_exempt(reason="Esente art. 10 n. 18"), line))["items_list"]
    assert [item["vat"]["id"] for item in items] == [50, 51, 51]


# ── l'allegato ──────────────────────────────────────────────────────────────


def _parts(request: httpx.Request) -> dict:
    """I pezzi di un ``multipart/form-data``, letti da un altro lettore."""
    head = f"Content-Type: {request.headers['Content-Type']}\r\n\r\n".encode()
    return {part.get_param("name", header="Content-Disposition"): part
            for part in message_from_bytes(head + request.content).get_payload()}


def test_an_attachment_is_uploaded_and_taken_with_its_token(send):
    """https://developers.fattureincloud.it/docs/guides/upload-attachments/. Nel file riletto si chiede con
    ``include_attachment``: senza, il confronto non lo troverebbe mai."""
    invoice = _sale(attachments=[PDF])
    wire = _wire(invoice, **UPLOADED)
    assert send(invoice, wire).status == "submitted"
    assert wire.calls == ["GET /c/7/info/vat_types", "POST /c/7/issued_documents/attachment", CREATE,
                          "GET /c/7/issued_documents/42/e_invoice/xml", "POST /c/7/issued_documents/42/e_invoice/send"]
    parts = _parts(wire.seen[1])
    assert set(parts) == {"filename", "attachment"} and wire.seen[1].headers["Authorization"] == "Bearer segreto"
    assert parts["filename"].get_payload(decode=True) == b"scontrino.pdf"
    assert parts["attachment"].get_payload(decode=True) == PDF.content
    assert parts["attachment"].get_filename() == "scontrino.pdf"
    assert _posted(wire)[0]["attachment_token"] == "Z2V0dG9uZQ"
    assert dict(wire.seen[3].url.params) == {"include_attachment": "true"}


def test_without_an_attachment_the_requests_are_the_old_ones(send):
    wire = _wire(_sale())
    send(_sale(), wire)
    assert str(wire.seen[2].url).endswith("/c/7/issued_documents/42/e_invoice/xml")
    assert "attachment_token" not in _posted(wire)[0]


def test_the_file_read_on_its_own_has_its_attachment():
    wire = _wire(_sale())
    assert asyncio.run(_transport(wire).written_xml("42")).startswith("<?xml")
    assert dict(wire.seen[0].url.params) == {"include_attachment": "true"}


@pytest.mark.parametrize("document, attached", [(_sale(attachments=[PDF]), {"include_attachment": "true"}), (_sale(), {})])
def test_an_attachment_is_asked_again_when_the_sending_is_found(document, attached):
    wire = ScriptedWire(routes={"GET /42/e_invoice/xml": _xml(document), "GET /c/7/issued_documents": ok(
        {"data": [{"id": 42, "numeration": "/FPA", "ei_status": "sent"}]})})
    found = asyncio.run(_transport(wire).recover(get_renderer("fatturapa").render(document), document))
    assert found.state == "received" and dict(wire.seen[1].url.params) == attached


def test_a_lost_upload_is_not_a_lost_invoice():
    """Ripetere tutto non crea un secondo documento: il primo non c'è."""
    invoice = _sale(attachments=[PDF])
    wire = _wire(invoice, **{"POST /issued_documents/attachment": lost()})
    with pytest.raises(ProviderUnreachable, match="Nessun documento è partito") as caught:
        _send(invoice, wire)
    assert not isinstance(caught.value, OutcomeUnknown) and _posted(wire) == []


@pytest.mark.parametrize("odd", [
    ok({}), ok({"data": []}), ok({"data": {"attachment_token": ""}}), ok({"data": {"attachment_token": ["a"]}}),
    ok({"data": {"attachment_token": True}}), ok([]), httpx.Response(200, text="<html>manutenzione</html>")])
def test_an_upload_without_a_token_creates_nothing(odd):
    invoice = _sale(attachments=[PDF])
    wire = _wire(invoice, **{"POST /issued_documents/attachment": odd})
    with pytest.raises(ProviderError):
        _send(invoice, wire)
    assert _posted(wire) == []


def test_a_test_company_uploads_too():
    invoice = _sale(attachments=[PDF])
    wire, live = _wire(invoice, **UPLOADED), _wire(invoice, **UPLOADED)
    result = asyncio.run(_in_test(wire).transmit(get_renderer("fatturapa").render(invoice), invoice))
    _send(invoice, live)
    assert (result.status, result.environment) == ("submitted", "sandbox") and wire.calls == live.calls


@pytest.mark.parametrize("name", ["foto.PNG", "foto.jpeg", "ordine.docx", "righe.xlsx", "tutto.zip", "vecchia.xml"])
def test_the_formats_of_article_159_are_accepted(name):
    invoice = _sale(attachments=[Attachment(name, bytes(3_750_000))])
    assert _sent(invoice, **UPLOADED)["attachment_token"] == "Z2V0dG9uZQ"


# ── il confronto con il file ────────────────────────────────────────────────

#: Che cosa ha la fattura, che cosa ha invece il file, e che cosa legge chi la emette.
OTHERWISE = [
    ({"stamp_duty": D(2)}, {"stamp_duty": None}, "bollo assente invece di 2,00"),
    ({"withholdings": [_tax("20.00")]}, {"withholdings": []}, "ritenuta assente invece di RT01 20% di 20,00 con causale A"),
    ({"withholdings": [_tax("20.00")]}, {"withholdings": [_tax("20.00", kind="RT02")]},
     "ritenuta RT02 20% di 20,00 con causale A invece di RT01 20% di 20,00 con causale A"),
    ({"withholdings": [_tax("20.00")]}, {"withholdings": [_tax("20.00", reason="Q")]}, "con causale Q invece di"),
    ({"withholdings": [_tax("20.00")]}, {"withholdings": [_tax("21.00")]}, "ritenuta RT01 20% di 21,00"),
    ({"funds": [_fund("TC01")]}, {"funds": [_fund("TC02")]}, "cassa previdenziale TC02 4% di 4,00 su 100,00 con IVA 22%"),
    ({"funds": [_fund("TC01")]}, {"funds": [_fund("TC01", taxable="104.00")]}, "TC01 4% di 4,00 su 104,00 con IVA 22%"),
    ({"references": [DocumentReference("order", "1", DAY), DocumentReference("order", "2", DAY)]},
     {"references": [DocumentReference("order", "1", DAY)]}, "senza i riferimenti all'ordine"),
    ({"references": [DocumentReference("ddt", "1", DAY)]}, {"references": []},
     "senza i riferimenti ai documenti di trasporto"),
    ({"references": [DocumentReference("ddt", "1", DAY)]}, {"references": [DocumentReference("ddt", "1", date(2026, 12, 2))]},
     "senza i riferimenti ai documenti di trasporto"),
    ({"references": [DocumentReference("invoice", "9", DAY)]}, {"references": []}, "senza i riferimenti alle fatture collegate"),
    ({"references": [DocumentReference("contract", "9", DAY, [1])]}, {"references": [DocumentReference("contract", "9", DAY)]},
     "senza i riferimenti al contratto"),
    ({"transport": TransportDetails(packages=3)}, {"transport": TransportDetails(packages=30)}, "senza i dati di trasporto"),
    ({"art73": True}, {"art73": False}, "senza l'indicazione dell'articolo 73"),
    ({"causale": "Prestazioni sportive. " * 12}, {"causale": "Prestazioni sportive."}, "senza la causale"),
    ({"document_type": DocumentType.DEFERRED_INVOICE}, {"document_type": DocumentType.INVOICE},
     "tipo documento TD01 invece di TD24"),
    ({"document_type": DocumentType.INVOICE}, {"document_type": DocumentType.DEFERRED_INVOICE},
     "tipo documento TD24 invece di TD01 (controllare la tipologia fattura predefinita nelle impostazioni"),
    ({"lines": [_line(period_start=DAY, period_end=DAY)]}, {"lines": [_line()]}, "riga 1 senza il periodo"),
    ({"lines": [_line(), _line(management_data=[ManagementData("NB1")])]}, {"lines": [_line(), _line()]},
     "riga 2 senza gli altri dati gestionali"),
    ({"lines": [_line(management_data=[ManagementData("NB1", "Palestra")] * 2)]},
     {"lines": [_line(management_data=[ManagementData("NB1", "Palestra")])]}, "riga 1 senza gli altri dati gestionali"),
    ({"lines": [_line(article_code="8", article_code_type="EAN")]}, {"lines": [_line()]}, "riga 1 senza i codici articolo"),
    ({"attachments": [PDF]}, {"attachments": []}, "senza l'allegato"),
    ({"attachments": [PDF]}, {"attachments": [dataclasses.replace(PDF, content=b"altro")]},
     "l'allegato non è quello della fattura"),
    ({"allowances_charges": [AllowanceCharge(D(5))]}, {}, "totale 122,00 invece di 115,90"),
    ({"rounding": D("0.01")}, {"rounding": None}, "riepilogo IVA N1: niente invece di imponibile 0,01 e imposta 0,00"),
    ({"rounding": D("0.01")}, {"rounding": None}, "totale dichiarato 122,00 invece di 122,01"),
]


@pytest.mark.parametrize("asked, written, difference", OTHERWISE, ids=[text for _, _, text in OTHERWISE])
def test_a_file_that_lost_something_never_reaches_sdi(asked, written, difference):
    wire = _wire(_sale(**{**asked, **written} if written else {}), **UPLOADED, **_account(EXCLUDED))
    invoice = _sale(**asked)
    result = _send(invoice, wire)
    assert result.status == "error" and difference in result.message and result.resumable
    assert any(difference in text for text in result.raw["differences"])
    assert not any(call.endswith("/e_invoice/send") for call in wire.calls)


@pytest.mark.parametrize("asked, written", [
    ({}, {"stamp_duty": D(2)}),  # il regime forfettario: lo aggiunge Fatture in Cloud (articolo 429)
    ({}, {"causale": "Operazione in regime forfettario"}),
    ({"references": [DocumentReference("ddt", "1", DAY)]},
     {"references": [DocumentReference("ddt", "1", DAY), DocumentReference("ddt", "2", DAY)]}),
    # Se la cassa paga la ritenuta lo decide Fatture in Cloud, e l'importo della ritenuta si confronta.
    ({"funds": [_fund("TC01")], "withholdings": [_tax("20.00")]}, {"funds": [_fund("TC01", withheld=True)]}),
    ({"funds": [_fund("TC01", taxable=None)]}, {"funds": [_fund("TC01")]}),
])
def test_what_fatture_in_cloud_adds_does_not_stop_the_sending(asked, written):
    assert _send(_sale(**asked), _wire(_sale(**{**asked, **written}))).status == "submitted"


@pytest.mark.parametrize("declared, expected", [("122.00", []), ("120.00", ["totale dichiarato 120,00 invece di 122,00"])])
def test_the_total_the_file_declares_is_read_too(declared, expected):
    """``ImportoTotaleDocumento`` è ciò che il cliente legge, e le righe da sole non lo dicono."""
    invoice = _sale(_line("100.00", 1), stamp_duty=D(2))
    text = get_renderer("fatturapa").render(invoice).content.decode()
    assert text.count("<ImportoTotaleDocumento>122.00<") == 1
    changed = text.replace("<ImportoTotaleDocumento>122.00<", f"<ImportoTotaleDocumento>{declared}<")
    assert differences(invoice, changed) == expected


def test_a_test_company_withholds_with_its_own_type():
    """RT01 o RT02 lo decide chi emette, e un'azienda di prova è un'altra."""
    invoice, other = (_sale(withholdings=[_tax("20.00", kind=kind)]) for kind in ("RT01", "RT02"))
    for seller, expected in ((True, 1), (False, 0)):
        assert len(differences(invoice, get_renderer("fatturapa").render(other).content, seller=seller)) == expected


def test_numbers_written_in_another_way_are_the_same():
    """``RiferimentoNumero`` 12.50 e 12.5, riga 1 e riga 01."""
    invoice = _sale(_line(management_data=[ManagementData("PESO", number=D("12.50"))]),
                    references=[DocumentReference("order", "1", DAY, [1])])
    text = get_renderer("fatturapa").render(invoice).content.decode()
    changed = text.replace("<RiferimentoNumero>12.50<", "<RiferimentoNumero>12.500<").replace(
        "<RiferimentoNumeroLinea>1<", "<RiferimentoNumeroLinea>01<")
    assert changed != text and differences(invoice, changed, attributes=attributes_of(invoice)) == []
    assert differences(invoice, text.replace("<RiferimentoNumero>12.50<", "<RiferimentoNumero>1.25<")) == [
        "riga 1 senza gli altri dati gestionali"]


# ── le parole ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("error, extra, said", [
    ({"message": "Invalid request.", "validation_result": {"data.items_list.4.name": ["Il nome manca."]}}, None,
     "Invalid request (Il nome manca.)"),
    ({"message": "Validation step 1", "validation_result": {"xml_errors": ["Causale troppo lunga.", "CAP errato."]}},
     None, "Validation step 1 (Causale troppo lunga. CAP errato.)"),
    ({"message": "Validation step 2", "validation_result": ["Partita IVA errata."]}, None,
     "Validation step 2 (Partita IVA errata.)"),
    ({"message": "Il totale non torna.", "validation_result": None},
     {"totals": {"amount_due": 168, "payments_sum": 100.5}},
     "Il totale non torna (per Fatture in Cloud da pagare sono 168,00 euro, nei pagamenti ne sono indicati 100,50)"),
    ({"message": "Il totale non torna.", "validation_result": None}, {"totals": {"amount_due": 168}},
     "Il totale non torna."),
    ({"message": "Limite raggiunto."}, [], "Limite raggiunto."),
])
def test_a_refusal_is_told_with_its_reasons(error, extra, said):
    wire = _refusing(_sale(), ok({"error": error, "extra": extra}, 422))
    with pytest.raises(DocumentRejected) as caught:
        _send(_sale(), wire)
    assert str(caught.value).endswith(f": {said}")


@pytest.mark.parametrize("route", [CREATE, "POST /issued_documents/attachment", "GET /42/e_invoice/xml",
                                   "POST /42/e_invoice/send", "GET /info/vat_types"])
@pytest.mark.parametrize("answer", [lost(), lost(httpx.ConnectError), httpx.Response(400, text="no"),
                                    httpx.Response(302, headers={"Location": "https://altrove.example/c/7/x"})])
def test_the_number_of_the_company_is_never_shown(route, answer, monkeypatch):
    monkeypatch.setattr("einvoice.transport._http._BACKOFF_SECONDS", (0,))
    invoice = _sale(attachments=[PDF])
    wire = _wire(invoice, **{**UPLOADED, route: answer})
    try:
        result = _send(invoice, wire)
        shown = [result.message, result.raw["send_error"]]
        assert result.status in ("error", "unknown")
    except ProviderError as exc:
        shown = [str(exc), str(exc.raw.get("url")), str(exc.raw.get("location"))]
    assert "/c/…/" in shown[0] and not any("/c/7/" in text for text in shown)


MODULES = [Path(einvoice.transport.__file__).with_name(f"{name}.py") for name in (
    "fattureincloud", "_fic_amounts", "_fic_attributes", "_fic_document", "_fic_vat", "_fic_words")]
#: Parole di chi programma: a chi emette la fattura non dicono niente.
FOR_PROGRAMS = ("send_existing", "resend", "written_xml", "fetch_status", "recover", "transmit", "extra", "vat_ids",
                "questo trasporto", "hub", "ValidationError", "raw[", "provider_id")


def _sentences(path: Path) -> Iterator[str]:
    """I testi di almeno quattro parole, senza le descrizioni del codice."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    described = {id(node.body[0].value) for node in ast.walk(tree)
                 if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef)
                 and node.body and isinstance(node.body[0], ast.Expr)}
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in described and (
                len(node.value.split()) >= 4):
            yield node.value


@pytest.mark.parametrize("path", MODULES, ids=lambda path: path.name)
def test_no_sentence_uses_the_words_of_the_program(path):
    found = [(word, text) for text in _sentences(path) for word in FOR_PROGRAMS if word in text]
    assert found == [], "chi emette la fattura legge questi testi"


def test_a_customer_with_two_reasons_to_be_refused_reads_both():
    with pytest.raises(ValidationError) as caught:
        _send(_sale(currency="USD", attachments=[PDF, PDF]), _wire(_sale()))
    assert "Valuta USD: gli importi vanno in euro" in str(caught.value) and "Allegati: se ne può" in str(caught.value)


def test_a_person_buys_with_a_name_and_a_surname(send):
    buyer = Party(first_name="Mario", last_name="Rossi", tax_code="RSSMRA80A01F205X",
                  address=Address("Via Po 2", "10100", "Torino", "TO"))
    entity = _sent(_sale(buyer=buyer), send)["entity"]
    assert (entity["type"], entity["first_name"], entity["last_name"]) == ("person", "Mario", "Rossi")
