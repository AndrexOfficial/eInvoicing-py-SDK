"""Fatture in Cloud simulata: il documento si crea coi dati, il file lo scrive lei."""
from __future__ import annotations

import json
import random
from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal

import httpx
import pytest
from lxml import etree
from sim_tools import adapter, run, sale_for, send, simulated

from einvoice import Invoice, LineItem, Payment, get_renderer, parse_invoice
from einvoice.enums import DocumentType, PaymentMeans, VatExigibility, VatNature, WithholdingType
from einvoice.errors import CredentialsRejected, DocumentRejected, OutcomeUnknown, ProviderUnreachable
from einvoice.mock import MockClock
from einvoice.models import (
    AllowanceCharge,
    ArticleCode,
    Attachment,
    Carrier,
    DocumentReference,
    ManagementData,
    SocialSecurityFund,
    TransportDetails,
    WithholdingTax,
    percent_discounts,
)
from einvoice.money import q2
from einvoice.simulator import is_simulated_id, simulated_wire, simulator_of
from einvoice.simulator.model import SimRequest
from einvoice.transport import transport_for_provider
from test_fatturapa_schema import SCHEMA
from test_mock_environment import _it

FIC, D = "fattureincloud", Decimal
HOST = "https://api-v2.fattureincloud.it"


def _calls(wire):
    return [e.operation for e in wire.log]


def test_the_steps_of_a_send_and_the_file_that_comes_out():
    transport, wire = simulated(FIC)
    result = send(transport, FIC)
    assert _calls(wire) == ["vat_types", "send", "xml", "confirm"]
    document, = wire.documents
    written, asked = parse_invoice(document.content), sale_for(FIC)[1]
    assert (written.number, written.date) == (asked.number, asked.date)
    assert written.total_document() == asked.total_document() and result.provider_id == document.key
    assert document.key.isdigit() and is_simulated_id(document.key)


@pytest.mark.parametrize(("scenario", "public", "word", "status"), [
    ("auto", False, "sent", "pending"), ("rejected:00404", False, "discarded", "rejected"),
    ("not_delivered", False, "not_delivered", "not_delivered"), ("accepted", True, "accepted", "accepted"),
    ("refused", True, "rejected", "rejected"), ("deadline_passed", True, "no_response", "accepted"),
    ("stuck", False, "processing", "pending"),
])
def test_every_state_has_the_word_of_the_specification(scenario, public, word, status):
    transport, wire = simulated(FIC, scenario)
    result = send(transport, FIC, public=public, number="107")
    read = run(transport.fetch_status(result.provider_id))
    assert (read.sdi_status, read.status) == (word, status)
    if word == "discarded":
        assert "00404" in read.message and _calls(wire)[-1] == "reason"
    for hook in wire.webhooks():
        # La notifica porta solo l'identificativo: lo stato si legge.
        assert hook.payload["data"] == {"ids": [int(result.provider_id)]}
        assert hook.headers["Content-Type"] == "application/cloudevents+json"


@pytest.mark.parametrize(("scenario", "status"), [
    ("server_error@confirm", "error"), ("timeout_before@confirm", "unknown"),
    ("unreachable@confirm", "error"), ("server_error*3@xml", "error")])
def test_a_document_created_and_not_sent_is_never_created_again(scenario, status):
    transport, wire = simulated(FIC, scenario)
    result = send(transport, FIC)
    assert result.status == status and result.provider_id == wire.documents[0].key
    assert run(transport.fetch_status(result.provider_id)).sdi_status == "not_sent"
    assert wire.webhooks() == [], "a SdI non c'è ancora niente"
    run(transport.send_existing(result.provider_id))
    assert run(transport.fetch_status(result.provider_id)).sdi_status == "sent"
    assert len(wire.documents) == 1


def test_a_trial_send_leaves_the_document_where_it_was():
    """``options.dry_run``: «If set to true the e-invoice will not be sent to the SDI»."""
    transport, wire = simulated(FIC, "server_error@confirm")
    key = send(transport, FIC).provider_id
    trial = wire.provider.handle(SimRequest.build(
        "POST", f"https://api-v2.fattureincloud.it/c/1/issued_documents/{key}/e_invoice/send",
        {"Authorization": "Bearer x", "Content-Type": "application/json"},
        json.dumps({"data": {}, "options": {"dry_run": True}}).encode()))
    assert trial.status == 200 and wire.webhooks() == []
    assert run(transport.fetch_status(key)).sdi_status == "not_sent"
    run(transport.send_existing(key))
    assert run(transport.fetch_status(key)).sdi_status == "sent" and len(wire.webhooks()) == 1


def test_a_lost_creation_is_found_by_its_number():
    transport, wire = simulated(FIC, ["auto", "timeout_after"])
    send(transport, FIC, number="106/A")
    with pytest.raises(OutcomeUnknown):
        send(transport, FIC, number="107/A")
    found = run(transport.recover(*sale_for(FIC, number="107/A")))
    assert found.result.provider_id == wire.documents[1].key
    assert run(transport.recover(*sale_for(FIC, number="107/B"))).state == "not_received"


def test_two_documents_never_have_the_same_number():
    """Quindici cifre sono poche: due fatture uguali nello stesso minuto si distinguono."""
    transport, wire = simulated(FIC, step="nominal")
    keys = {send(transport, FIC).provider_id for _ in range(5)}
    assert len(keys) == 5 == len(wire.documents)
    assert all(run(transport.fetch_status(key)).sdi_status == "processing" for key in keys)


def test_an_account_already_configured_is_tried_as_it_is():
    """I numeri di ``vat_ids`` sono di un account vero: valgono anche se quello di comodo li dà a un'altra aliquota."""
    line = _it().lines[0]
    invoice = _it(payments=[Payment()], lines=[
        replace(line, vat_rate=Decimal(22)), line,
        replace(line, vat_rate=Decimal(0), nature=VatNature.NOT_SUBJECT, exemption_reason="Natura N2.2")])
    extra = {"vat_ids": {"22": 3, "N2.2": 123456}}
    transport = transport_for_provider(FIC, environment="simulator", extra=extra, wire=simulated_wire(FIC, extra=extra))
    result = run(transport.transmit(get_renderer("fatturapa").render(invoice), invoice))
    assert result.status == "submitted", result.message
    sent, = simulator_of(transport).documents
    written = parse_invoice(sent.content)
    assert [line.vat_rate for line in written.lines] == [22, 10, 0] and written.lines[2].nature is VatNature.NOT_SUBJECT


def test_a_customer_abroad_is_written_with_the_name_of_the_country():
    invoice = _it(payments=[Payment()])
    buyer = replace(invoice.buyer, name="Muster GmbH", country_code="DE", vat_number="DE123456789",
                    tax_code=None, sdi_code="XXXXXXX",
                    address=replace(invoice.buyer.address, country="DE", postcode="10115", city="Berlin",
                                    province=None))
    invoice = replace(invoice, buyer=buyer)
    transport, wire = simulated(FIC)
    result = run(transport.transmit(sale_for(FIC)[0], invoice))
    assert result.status == "submitted", result.message
    assert "countries" in _calls(wire)
    assert parse_invoice(wire.documents[0].content).buyer.country_code == "DE"


# ── ciò che il servizio non accetta ────────────────────────────────────────


def _post(wire, body, company="1"):
    return wire.provider.handle(SimRequest.build(
        "POST", f"https://api-v2.fattureincloud.it/c/{company}/issued_documents",
        {"Authorization": "Bearer x", "Content-Type": "application/json"}, json.dumps(body).encode()))


def test_payments_that_do_not_add_up_are_refused():
    transport, wire = simulated(FIC)
    send(transport, FIC)
    body = wire.log.of("send")[0].request_json()
    body["data"]["payments_list"][0]["amount"] = float(Decimal(str(body["data"]["payments_list"][0]["amount"])) + 1)
    answer = _post(wire, body)
    assert answer.status == 422 and "pagamenti" in answer.json()["error"]["message"]
    assert _post(wire, {"data": {"type": "invoice"}}).status == 422
    body["data"]["items_list"][0]["vat"] = {"id": 123456}
    assert "aliquota" in _post(wire, body).json()["error"]["message"]
    assert len(wire.documents) == 1


def test_a_document_without_a_number_or_a_date_gets_them_from_the_service():
    """Specifica 2.1.8: «defaults to today's date», «If not specified, next number is used».
    Oggi è il giorno italiano: alle 23:30 in ora universale qui è già domani."""
    wire = simulated_wire(FIC, clock=MockClock(datetime(2026, 12, 4, 23, 30, tzinfo=UTC)))
    transport = adapter(FIC, wire=wire)
    send(transport, FIC)
    body = wire.log.of("send")[0].request_json()
    del body["data"]["number"], body["data"]["date"]
    assert _post(wire, body, "simulator").status == 200
    written = parse_invoice(wire.documents[1].content)
    assert (written.number.partition("/")[0], written.date.isoformat()) == ("2", "2026-12-05")


def test_a_token_sees_only_its_company():
    transport, wire = simulated(FIC, credentials={"company_id": "7"})  # l'adattatore usa «1»
    with pytest.raises(CredentialsRejected, match="azienda"):
        send(transport, FIC)
    assert run(transport.check()).access == "refused" and wire.documents == []
    good = adapter(FIC, wire=wire, company_id="7")
    assert send(good, FIC).status == "submitted" and run(good.check()).access == "accepted"


def test_there_is_no_address_for_a_file_already_written():
    """L'API non ne ha uno: qui è un 404 come in produzione."""
    _transport, wire = simulated(FIC)
    answer = wire.provider.handle(SimRequest.build(
        "POST", "https://api-v2.fattureincloud.it/c/1/issued_documents/e_invoice/upload",
        {"Authorization": "Bearer x"}, b"<xml/>"))
    assert answer.status == 404 and _calls(wire) == ["unknown"]


def test_an_unreadable_filter_is_said_and_not_ignored():
    transport, wire = simulated(FIC)
    send(transport, FIC)
    answer = wire.provider.handle(SimRequest.build(
        "GET", "https://api-v2.fattureincloud.it/c/1/issued_documents?type=invoice&q=number%20%3E%20100",
        {"Authorization": "Bearer x"}))
    assert answer.status == 422 and "number > 100" in answer.json()["error"]["message"]


def test_a_refused_creation_is_a_document_to_correct():
    transport, wire = simulated(FIC)
    wrong = replace(sale_for(FIC)[1], payments=[Payment(amount=Decimal("1.00"))])
    with pytest.raises(DocumentRejected, match="pagamenti non corrisponde"):
        run(transport.transmit(sale_for(FIC)[0], wrong))
    assert wire.documents == []


# ── tutto ciò che un documento porta ───────────────────────────────────────

DAY = date(2026, 11, 20)


def _line(price: str = "100.00", quantity: int | str = 1, rate: str = "22", **fields) -> LineItem:
    return LineItem("Abbonamento annuale", D(quantity), D(price), D(rate), **fields)


def _exempt(price: str = "120.00", **fields) -> LineItem:
    return _line(price, rate="0", nature=VatNature.EXEMPT, exemption_reason="Natura N4", **fields)


def _tax(amount: str, reason: str = "A", rate: str = "20", kind: str = "RT02") -> WithholdingTax:
    return WithholdingTax(D(amount), D(rate), WithholdingType(kind), reason)


#: Una vendita per ogni cosa che prima si rifiutava, e una che le ha quasi tutte.
SALES = {
    "sconto in percentuale": {"lines": [_line("480.00", discounts=percent_discounts("480.00", 1, 15))]},
    "sconti in euro e maggiorazioni": {"lines": [_line(discounts=[
        AllowanceCharge(D("7.50"), reason="Rinnovo"), AllowanceCharge(D(3), is_charge=True)]), _line("10.05", rate="10")]},
    "conto al lordo con uno sconto finale": {
        "lines": [LineItem.from_gross("Coperto", 4, "2.50", 10), LineItem.from_gross("Tagliata", 3, "18.90", 10)],
        "allowances_charges": [AllowanceCharge(D(5), vat_rate=D(10), reason="Sconto amici")]},
    "esente col bollo e il suo periodo": {
        "lines": [_exempt(period_start=DAY, period_end=date(2027, 2, 28))], "stamp_duty": D("2.00")},
    "parcella": {"lines": [_line()], "document_type": DocumentType.FEE,
                 "funds": [SocialSecurityFund("TC01", D(4), D(4), D(100), D(22))], "withholdings": [_tax("20.00")]},
    "rivalsa INPS": {"lines": [_line()], "funds": [SocialSecurityFund("TC22", D(4), D(4), D(100), D(22), withheld=True)],
                     "withholdings": [_tax("20.80")]},
    "differita di due DDT": {
        "lines": [_line(), _line("12.30", 3)], "document_type": DocumentType.DEFERRED_INVOICE, "references": [
            DocumentReference("ddt", "11", DAY, [1]), DocumentReference("ddt", "12", DAY, [2])]},
    "nota di debito": {"document_type": DocumentType.DEBIT_NOTE, "references": [DocumentReference("invoice", "98/A", DAY)]},
    "acconto": {"document_type": DocumentType.ADVANCE, "references": [
        DocumentReference("order", "ORD-1", DAY), DocumentReference("contract", "C-2", DAY)]},
    "reso con lo sconto": {"document_type": DocumentType.CREDIT_NOTE, "references": [
        DocumentReference("invoice", "98/A", DAY)], "lines": [_line(discounts=percent_discounts(100, 1, 10))]},
    "accompagnatoria": {"transport": TransportDetails(carrier=Carrier("Corriere Srl", "01234567897"), packages=3,
                                                      means="Furgone", incoterm="DAP")},
    "allegato": {"attachments": [Attachment("contratto.pdf", b"%PDF-1.7 \xe2\xe3", "application/pdf")]},
    "causale lunga": {"causale": " ".join(["Prestazioni sportive come da regolamento della palestra."] * 5)},
    "scissione dei pagamenti in due rate": {
        "exigibility": VatExigibility.SPLIT_PAYMENT, "lines": [_line()],
        "payments": [Payment(PaymentMeans.BANK_TRANSFER, D(61), day, condition="TP01")
                     for day in (date(2026, 12, 31), date(2027, 1, 31))]},
    "di tutto": {
        "lines": [_line("33.333", 3, discounts=percent_discounts("33.333", 3, 10), article_code="A1",
                        article_codes=[ArticleCode("EAN", "8001234567890")]),
                  _exempt(management_data=[ManagementData("NB1"), ManagementData("PESO", number=D("12.5"))])],
        "stamp_duty": D(2), "art73": True, "causale": "Cena", "withholdings": [_tax("43.60"), _tax("5.00", "ZO", "5", "RT03")],
        "allowances_charges": [AllowanceCharge(D("1.99"), is_charge=True)], "attachments": [Attachment("a.png", b"PNG")],
        "references": [DocumentReference("order", "O1", DAY, [1]), DocumentReference("ddt", "D1", DAY)]},
}


def _said(invoice: Invoice) -> dict:
    """Ciò che il file deve dire uguale alla fattura da cui viene."""
    transport = invoice.transport
    return {
        "type": invoice.document_type, "number": invoice.number, "total": invoice.total_document(),
        "due": invoice.total_payable(), "stamp": invoice.stamp_duty, "art73": invoice.art73,
        "vat": {(s.vat_rate, s.nature): (s.taxable, s.tax) for s in invoice.vat_summary()},
        "withholdings": [(w.kind, w.rate, w.amount, w.reason) for w in invoice.withholdings],
        "funds": [(f.kind, f.rate, f.amount, f.vat_rate) for f in invoice.funds],
        "references": sorted((r.kind, r.doc_id, r.date, r.line_numbers) for r in invoice.references),
        "causale": " ".join((invoice.causale or "").split()),
        "attachments": [(a.filename, a.content) for a in invoice.attachments],
        "transport": transport and (transport.carrier.name, transport.packages, transport.means, transport.incoterm)}


def _said_by_lines(invoice: Invoice, count: int) -> list[tuple]:
    return [(line.description, line.quantity, line.period_start, line.period_end, line.management_data,
             line.all_article_codes()) for line in invoice.lines[:count]]


def _comes_out_the_same(invoice: Invoice, form: str):
    """Manda la fattura, com'è o riletta dal suo file, e guarda la FatturaPA che ne esce."""
    wire = simulated_wire(FIC)
    transport = adapter(FIC, wire=wire) if form == "model" else transport_for_provider(
        FIC, environment="simulator", wire=wire)
    result = run(transport.transmit(get_renderer("fatturapa").render(invoice), invoice))
    assert result.status == "submitted", result.message
    assert SCHEMA.validate(etree.fromstring(result.transmitted)), SCHEMA.error_log
    written, count = parse_invoice(result.transmitted), len(invoice.lines)
    assert _said(written) == _said(invoice)
    assert _said_by_lines(written, count) == _said_by_lines(invoice, count)
    assert run(transport.fetch_status(result.provider_id)).sdi_status == "sent"
    return wire


@pytest.mark.parametrize("form", ["model", "file"])
@pytest.mark.parametrize("name", SALES)
def test_what_used_to_be_refused_comes_out_the_same(name, form):
    """Passa lo schema ufficiale, e riletta dice ciò che diceva la fattura di partenza."""
    _comes_out_the_same(_it(**{"payments": [Payment(PaymentMeans.BANK_TRANSFER)], **SALES[name]}), form)


def _any_sale(r: random.Random) -> Invoice:
    """Prezzi, sconti, casse e bollo a caso: gli importi sono la parte che si sbaglia di un centesimo."""
    lines = []
    for _ in range(r.randrange(1, 5)):
        places = r.choice([0, 2, 2, 3, 6])
        price, quantity = D(r.randrange(1, 10 ** (places + 3))).scaleb(-places), r.choice([1, 1, 2, 3, "1.5", "0.333"])
        rate = r.choice(["22", "10", "0"])
        line = replace(_line(str(price), quantity, rate) if rate != "0" else _exempt(str(price)), quantity=D(quantity))
        if line.total:
            line.discounts = r.choice([[], percent_discounts(price, quantity, r.choice([5, 15, 50, "33.33"]), r.choice([0, 5])),
                                       [AllowanceCharge(q2(line.total / 10))]])
        lines.append(line)
    invoice = _it(lines=lines, payments=[Payment(PaymentMeans.CASH)], stamp_duty=r.choice([None, D("2.00")]))
    base = invoice.taxable_total()
    if base > 1 and r.random() < 0.4:
        first = invoice.lines[0]
        invoice.funds = [SocialSecurityFund("TC04", D(4), q2(base * 4 / 100), base, first.vat_rate, first.nature)]
        invoice.withholdings = [_tax(str(q2(base * 20 / 100)))]
    if r.random() < 0.2:
        invoice.exigibility = VatExigibility.SPLIT_PAYMENT
    return invoice


@pytest.mark.parametrize("seed", range(3))
def test_any_amount_comes_out_to_the_cent(seed):
    r = random.Random(seed)
    asked = [_comes_out_the_same(_any_sale(r), r.choice(["model", "file"])).log.of("send") for _ in range(40)]
    assert {len(requests) for requests in asked} == {1, 2}, "ci sono anche quelle ripartite con due decimali"


def test_a_gross_price_takes_two_requests_and_one_document():
    invoice = _it(payments=[Payment(PaymentMeans.CASH)], **SALES["conto al lordo con uno sconto finale"])
    wire = _comes_out_the_same(invoice, "file")
    assert _calls(wire)[:5] == ["vat_types", "send", "send", "xml", "confirm"] and len(wire.documents) == 1
    refusal = wire.log.of("send")[0].response_json()
    assert refusal["extra"]["totals"]["amount_due"] != refusal["extra"]["totals"]["payments_sum"]


# ── ciò che l'API rifiuta di un documento ──────────────────────────────────


def _raw(**general) -> dict:
    return {"FatturaElettronicaBody": {"DatiGenerali": general}}


def _document(item: dict | None = None, payment: dict | None = None, **changes) -> dict:
    """Un corpo che l'API accetta, con qualcosa di diverso."""
    transport, wire = simulated(FIC)
    send(transport, FIC)
    data = wire.log.of("send")[0].request_json()["data"] | changes
    data["items_list"][0] |= item or {}
    data["payments_list"][0] |= payment or {}
    return {"data": data}


GENERAL = "data.ei_raw.FatturaElettronicaBody.DatiGenerali"


@pytest.mark.parametrize(("changes", "field", "reason"), [
    # «Every field in ei_raw is always managed as a String», e ciò che si ripete è un elenco.
    ({"ei_raw": _raw(DatiGeneraliDocumento={"Art73": True})}, f"{GENERAL}.DatiGeneraliDocumento.Art73", "a string"),
    ({"ei_raw": _raw(DatiDDT=[{"NumeroDDT": 12}])}, f"{GENERAL}.DatiDDT.0.NumeroDDT", "a string"),
    ({"ei_raw": _raw(DatiGeneraliDocumento={"Causale": "una"})}, f"{GENERAL}.DatiGeneraliDocumento.Causale", "an array"),
    ({"ei_raw": _raw(DatiOrdineAcquisto={"IdDocumento": "1"})}, f"{GENERAL}.DatiOrdineAcquisto", "an array"),
    ({"ei_raw": _raw(DatiTrasporto="sì")}, f"{GENERAL}.DatiTrasporto", "an object"),
    # Gli attributi che si possono mandare sono quelli dell'articolo 181.
    ({"ei_raw": _raw(DatiGeneraliDocumento={"DatiBollo": {}})}, f"{GENERAL}.DatiGeneraliDocumento.DatiBollo", "avanzati"),
    ({"ei_raw": {"FatturaElettronicaHeader": {}}}, "data.ei_raw.FatturaElettronicaHeader", "avanzati"),
    ({"item": {"ei_raw": {"DettaglioLinee": {"Descrizione": "Cena"}}}},
     "data.items_list.0.ei_raw.DettaglioLinee.Descrizione", "avanzati"),
    ({"payment": {"ei_raw": {"DettaglioPagamento": {"IBAN": "IT60"}}}},
     "data.payments_list.0.ei_raw.DettaglioPagamento.IBAN", "avanzati"),
    ({"ei_raw": _raw(DatiGeneraliDocumento={"TipoDocumento": "TD07"})},
     f"{GENERAL}.DatiGeneraliDocumento.TipoDocumento", "non può essere TD07"),
    ({"type": "credit_note", "ei_raw": _raw(DatiGeneraliDocumento={"TipoDocumento": "TD05"})},
     f"{GENERAL}.DatiGeneraliDocumento.TipoDocumento", "non può essere TD05"),
    # I contributi: quale tipo, e un imponibile solo.
    ({"cassa": 4}, "data.ei_cassa_type", "cassa"), ({"withholding_tax": 20}, "data.ei_withholding_tax_causal", "predefinito"),
    ({"other_withholding_tax": 5}, "data.ei_other_withholding_tax_type", "predefinito"),
    ({"rivalsa": 101}, "data.rivalsa", "da 0,01% a 100%"),
    ({"rivalsa": 4, "rivalsa_taxable": 100, "amount_rivalsa_taxable": 50}, "data.amount_rivalsa_taxable", "is NULL"),
    ({"attachment_token": "mai-visto"}, "data.attachment_token", "va caricato prima"),
    # Ciò che il simulatore non sa calcolare lo dice.
    ({"amount_due_discount": 5}, "data.amount_due_discount", "non calcola"),
    ({"use_gross_prices": True}, "data.use_gross_prices", "non calcola"),
    ({"ei_data": {"payment_method": "MP05", "cig": "Z1"}}, "data.ei_data.cig", "non calcola"),
])
def test_a_refusal_names_the_field(changes, field, reason):
    _transport, wire = simulated(FIC)
    answer = _post(wire, _document(**changes))
    assert answer.status == 422 and list(answer.json()["error"]["validation_result"]) == [field]
    assert reason in answer.json()["error"]["validation_result"][field][0] and wire.documents == []


def test_the_totals_of_a_refusal_are_those_of_the_guide():
    """L'esempio di https://developers.fattureincloud.it/docs/guides/invoice-totals/, con le sue cifre."""
    _transport, wire = simulated(FIC)
    item = {"name": "Libro", "qty": 1, "net_price": 151.92, "vat": {"id": 5}}
    answer = _post(wire, _document(
        items_list=[item, {**item, "net_price": 8.2, "vat": {"id": 0}}], payments_list=[{"amount": 100}]))
    said = answer.json()
    assert answer.status == 422 and said["error"] == {
        "message": "Il totale dei pagamenti non corrisponde al totale da pagare.", "validation_result": None}
    assert said["extra"]["totals"]["vat_list"] == {
        "4": {"amount_net": 151.92, "amount_vat": 6.08}, "22": {"amount_net": 8.2, "amount_vat": 1.8}}
    assert {name: said["extra"]["totals"][name] for name in (
        "amount_net", "taxable_amount", "amount_vat", "amount_gross", "amount_due", "amount_due_discount", "payments_sum")
    } == {"amount_net": 160.12, "taxable_amount": 160.12, "amount_vat": 7.88, "amount_gross": 168, "amount_due": 168,
          "amount_due_discount": None, "payments_sum": 100}


def test_prices_are_rounded_before_anything_else():
    """Due righe da 1,005: 2,02 per Fatture in Cloud, che arrotonda ogni prezzo, e 2,01 per chi moltiplica prima."""
    _transport, wire = simulated(FIC)
    totals = _post(wire, _document(item={"net_price": 1.005, "qty": 2, "vat": {"id": 1010}})).json()["extra"]["totals"]
    assert totals["amount_net"] == 2.02


def _file_of(answer, wire):
    assert answer.status == 200, answer.json()
    content = wire.documents[-1].content
    assert SCHEMA.validate(etree.fromstring(content)), SCHEMA.error_log
    return etree.fromstring(content)


def test_percentages_are_worked_out_by_the_service():
    """200 euro meno il 15%, più il 4% di rivalsa: la ritenuta si paga anche sulla rivalsa."""
    _transport, wire = simulated(FIC)
    root = _file_of(_post(wire, _document(
        item={"net_price": 100, "qty": 2, "discount": 15, "vat": {"id": 0}}, payment={"amount": 180.34},
        rivalsa=4, withholding_tax=20, ei_withholding_tax_causal="A")), wire)
    assert [root.findtext(f".//{name}") for name in (
        "DettaglioLinee/ScontoMaggiorazione/Percentuale", "PrezzoTotale", "DatiCassaPrevidenziale/ImportoContributoCassa",
        "DatiCassaPrevidenziale/Ritenuta", "ImportoRitenuta", "ImportoTotaleDocumento")
    ] == ["15.00", "170.00", "6.80", "SI", "35.36", "215.70"]


# ── gli attributi avanzati ─────────────────────────────────────────────────


def test_advanced_attributes_hide_what_the_fields_say():
    """160: compilato un riferimento fra gli attributi avanzati, quelli dei campi non si mostrano più."""
    _transport, wire = simulated(FIC)
    fields = {"payment_method": "MP05", "original_document_type": "ordine", "od_number": "ORD-1", "od_date": "2026-11-20"}
    plain = _file_of(_post(wire, _document(ei_data=fields)), wire)
    assert plain.findtext(".//DatiOrdineAcquisto/IdDocumento") == "ORD-1"
    hidden = _file_of(_post(wire, _document(
        ei_data=fields, visible_subject="Oggetto", ei_raw=_raw(
            DatiContratto=[{"IdDocumento": "C-2", "CodiceCIG": "Z1234567AB"}],
            DatiGeneraliDocumento={"Causale": ["Prima", "Seconda"]}))), wire)
    assert hidden.find(".//DatiOrdineAcquisto") is None and hidden.findtext(".//DatiContratto/CodiceCIG") == "Z1234567AB"
    assert [element.text for element in hidden.iter("Causale")] == ["Prima", "Seconda"]


def test_the_attributes_of_a_payment_and_the_rounding_stay_in_the_file():
    """``Arrotondamento`` lo legge il cliente, e Fatture in Cloud chiede gli stessi pagamenti di prima."""
    _transport, wire = simulated(FIC)
    body = {"DatiGenerali": {"DatiGeneraliDocumento": {"Arrotondamento": "0.01"}},
            "DatiPagamento": [{"CondizioniPagamento": "TP01"}]}
    root = _file_of(_post(wire, _document(ei_raw={"FatturaElettronicaBody": body}, payment={
        "ei_raw": {"DettaglioPagamento": {"BIC": "BCITITMM", "CodicePagamento": "RF18"}}})), wire)
    assert (root.findtext(".//Arrotondamento"), root.findtext(".//CondizioniPagamento"), root.findtext(".//BIC"),
            root.findtext(".//CodicePagamento")) == ("0.01", "TP01", "BCITITMM", "RF18")


@pytest.mark.parametrize("changes", [
    {"visible_subject": "a" * 201}, {"ei_raw": _raw(DatiGeneraliDocumento={"Causale": ["breve", "a" * 201]})}])
def test_a_reason_too_long_stops_at_the_formal_check(changes):
    """271: il documento nasce, e l'invio si ferma finché non lo si accorcia."""
    _transport, wire = simulated(FIC)
    key = _post(wire, _document(**changes)).json()["data"]["id"]
    transport = adapter(FIC, wire=wire)
    with pytest.raises(DocumentRejected, match=r"Validation step 1 \(.*campo Causale \(Oggetto\) non è nel formato valido"):
        run(transport.send_existing(str(key)))
    assert run(transport.fetch_status(str(key))).sdi_status == "not_sent" and wire.webhooks() == []


# ── l'allegato ─────────────────────────────────────────────────────────────


def _upload(wire, **form):
    request = httpx.Request("POST", f"{HOST}/c/1/issued_documents/attachment", **form)
    return wire.provider.handle(SimRequest.build("POST", str(request.url), {
        "Authorization": "Bearer x", "Content-Type": request.headers["Content-Type"]}, request.read()))


def test_an_attachment_is_in_the_file_only_when_asked():
    """``include_attachment``. Il gettone si scrive e non si rilegge («[Write Only]»)."""
    _transport, wire = simulated(FIC)
    token = _upload(wire, files={"attachment": ("x.PDF", b"%PDF", "application/pdf")}, data={
        "filename": "contratto.pdf"}).json()["data"]["attachment_token"]
    answer = _post(wire, _document(attachment_token=token))
    assert answer.status == 200 and "attachment_token" not in answer.json()["data"]
    address = f"{HOST}/c/1/issued_documents/{answer.json()['data']['id']}/e_invoice/xml"
    read = [parse_invoice(wire.provider.handle(SimRequest.build("GET", address + query, {
        "Authorization": "Bearer x"})).body).attachments for query in ("", "?include_attachment=false",
                                                                        "?include_attachment=true")]
    assert read[:2] == [[], []] and [(a.filename, a.content) for a in read[2]] == [("contratto.pdf", b"%PDF")]


def test_an_upload_the_api_does_not_take():
    _transport, wire = simulated(FIC)
    wrong = _upload(wire, files={"attachment": ("nota.txt", b"testo", "text/plain")}, data={"filename": "nota.pdf"})
    assert (wrong.status, wrong.json()["error"]["message"]) == (422, "Extension not valid")
    empty = _upload(wire, files={"altro": ("a.pdf", b"%PDF", "application/pdf")})
    assert empty.status == 422 and "attachment" in empty.json()["error"]["validation_result"]


def test_a_lost_upload_leaves_the_account_as_it_was():
    transport, wire = simulated(FIC, "timeout_before@attachment")
    invoice = _it(payments=[Payment()], **SALES["allegato"])
    rendered = get_renderer("fatturapa").render(invoice)
    with pytest.raises(ProviderUnreachable, match="Nessun documento è partito") as caught:
        run(transport.transmit(rendered, invoice))
    assert not isinstance(caught.value, OutcomeUnknown) and wire.documents == []
    assert run(transport.transmit(rendered, invoice)).status == "submitted" and len(wire.documents) == 1
