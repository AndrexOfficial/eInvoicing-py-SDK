"""SmartBill emette la fattura coi dati ricevuti, contro https://api.smartbill.ro/, letta il 2026-12-26.

La richiesta della fattura è l'esempio «Emitere factura completa», coi campi che una fattura porta; le
risposte e i testi degli errori sono quelli della pagina. Che cosa vuole e-Factura del cliente lo dice
https://ajutor.smartbill.ro/article/1005-gestionarea-erorilor-e-factura-datele-furnizorului-si-ale-clientului.
Gli errori, le risposte perse e il simulatore sono in ``test_adapter_smartbill_after.py``.
"""
from __future__ import annotations

import asyncio
import base64
from dataclasses import replace
from datetime import date
from decimal import Decimal
from typing import Any

import httpx
import pytest

from einvoice import Address, AllowanceCharge, DocumentType, Invoice, LineItem, Party, Payment, VatNature
from einvoice.countries import renderer_for_country
from einvoice.enums import PaymentMeans, VatExigibility
from einvoice.errors import (
    ProviderConfigError,
    ValidationError,
)
from einvoice.formats.base import RenderedDocument
from einvoice.models import BankAccount, DocumentReference, WithholdingTax
from einvoice.transport import transport_for_provider
from einvoice.transport.adapters.smartbill import SmartBillTransport
from wire_tools import ScriptedWire, lost, ok

LIVE, TEST = "https://ws.smartbill.ro/SBORO/api", "https://prova.smartbill.example/SBORO/api"
CIF = "RO11111111"
KEYS = {"username": "nume@example.com", "password": "001|gettone", "company_id": CIF}
DAY = date(2026, 6, 15)
_EMPTY = {"errorText": "", "message": "", "number": "", "series": "", "url": ""}


def dated(number: str = "FCT0107", **over: Any) -> tuple[RenderedDocument, Invoice]:
    """La fattura dell'esempio, coi campi che ha anche qui, e il suo file: 592,90 lei."""
    invoice = Invoice(**{**{
        "number": number, "date": DAY, "currency": "RON",
        "seller": Party(name="Vanzator SRL", vat_number=CIF, country_code="RO",
                        address=Address("Str. Exemplu 1", "010101", "SECTOR1", "RO-B", country="RO")),
        "buyer": Party(name="Client SRL", vat_number="RO22222222", registration_number="J40/1234/2020",
                       address=Address("Str. Lalelei 1", "", "Sector 1", "RO-B", country="RO"), country_code="RO",
                       email="client@example.com", phone="0722000000", contact_name="Andrei Popa"),
        "lines": [LineItem("Servicii consultanta", Decimal(1), Decimal(100), Decimal(21), unit_of_measure="HUR",
                           article_code="SRV001", discounts=[AllowanceCharge(Decimal(10), reason="Discount valoric")]),
                  LineItem("Produs 1", Decimal(2), Decimal(200), Decimal(21), article_code="PRD001")],
        "payments": [Payment(due_date=date(2026, 7, 15))],
        "causale": "Marfa se ridica de la sediu in termen de 5 zile lucratoare",
        "payment_terms_note": "Plata se face in contul IBAN specificat in contract"}, **over})
    return renderer_for_country("RO", b2g=True).render(invoice), invoice


def storno(number: str = "FCT0108", original: str = "FCT0107", **over: Any) -> tuple[RenderedDocument, Invoice]:
    """La nota di credito che annulla per intero ``original``."""
    return dated(number, **{"document_type": DocumentType.CREDIT_NOTE, "causale": None, "payment_terms_note": None,
                            "references": [DocumentReference("invoice", original, DAY)], **over})


def _series(**upcoming: int) -> httpx.Response:
    """``GET /series?type=f``."""
    return ok({**_EMPTY, "list": [{"name": name, "nextNumber": number, "type": "f"}
                                  for name, number in (upcoming or {"FCT": 107}).items()]})


def _issued(number: str = "0107", series: str = "FCT") -> httpx.Response:
    """La risposta buona dell'esempio."""
    return ok({**_EMPTY, "number": number, "series": series, "documentId": 20363,
               "documentUrl": "https://cloud.smartbill.ro/documente/editare/factura/20363/",
               "documentViewUrl": "https://cloud.smartbill.ro/documente/extern/pf/factura/f6a9a7d3?srvid=2"})


def _total(value: float = 592.9) -> httpx.Response:
    """``GET /invoice/paymentstatus``."""
    return ok({**_EMPTY, "invoiceTotalAmount": value, "paidAmount": 0, "unpaidAmount": value, "paid": False})


def _error(text: str, status: int = 400) -> httpx.Response:
    return ok({**_EMPTY, "errorText": text, "documentUrl": "", "documentId": -1, "documentViewUrl": ""}, status)


NO_INVOICE = _error("Factura nu a fost gasita")


PDF = httpx.Response(200, content=b"%PDF-1.4 fattura", headers={"Content-Type": "application/octet-stream"})


def _smartbill(*replies: Any, environment: str = "production", pdf: Any = PDF,
               **given: Any) -> tuple[Any, ScriptedWire]:
    """Le risposte in ordine; il PDF di una fattura emessa c'è sempre."""
    wire = ScriptedWire(*replies, routes={"GET /invoice/pdf": pdf})
    where = {"sandbox_base_url": TEST} if environment == "sandbox" else {}
    return transport_for_provider("smartbill", environment=environment, wire=wire, **{**KEYS, **where, **given}), wire


def run(work: Any) -> Any:
    return asyncio.run(work)


def sent(wire: ScriptedWire) -> list[tuple[str, str]]:
    """Metodo e percorso di ogni chiamata, senza la domanda."""
    return [(request.method, request.url.path.removeprefix("/SBORO/api")) for request in wire.seen]


READ, ISSUE, REVERSE, TOTAL, WRITTEN = (("GET", "/series"), ("POST", "/invoice/v2"), ("POST", "/invoice/reverse"),
                                        ("GET", "/invoice/paymentstatus"), ("GET", "/invoice/pdf"))


# ── l'invio ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(("environment", "host"), [("production", LIVE), ("sandbox", TEST)])
def test_the_invoice_of_the_page_is_issued(environment, host):
    transport, wire = _smartbill(_series(), _issued(), _total(), environment=environment)
    assert isinstance(transport, SmartBillTransport)

    result = run(transport.transmit(*dated()))

    asked, issued, compared, written = wire.seen
    assert (asked.method, str(asked.url)) == ("GET", f"{host}/series?cif=RO11111111&type=f")
    assert (issued.method, str(issued.url)) == ("POST", f"{host}/invoice/v2")
    assert issued.headers["content-type"] == "application/json"
    login = "Basic " + base64.b64encode(b"nume@example.com:001|gettone").decode()
    assert {request.headers["authorization"] for request in wire.seen} == {login}
    assert wire.body(1) == {
        "companyVatCode": "RO11111111", "seriesName": "FCT", "isDraft": False, "issueDate": "2026-06-15",
        "dueDate": "2026-07-15", "currency": "RON",
        "client": {"name": "Client SRL", "vatCode": "RO22222222", "regCom": "J40/1234/2020", "isTaxPayer": True,
                   "address": "Str. Lalelei 1", "city": "Sector 1", "county": "Bucuresti", "country": "Romania",
                   "email": "client@example.com", "phone": "0722000000", "contact": "Andrei Popa"},
        "products": [
            {"name": "Servicii consultanta", "code": "SRV001", "quantity": 1, "price": 100, "currency": "RON",
             "isTaxIncluded": False, "measuringUnitName": "ora", "taxPercentage": 21},
            {"name": "Discount valoric", "isDiscount": True, "numberOfItems": 1, "discountType": 1,
             "discountValue": -10, "measuringUnitName": "ora", "taxPercentage": 21},
            {"name": "Produs 1", "code": "PRD001", "quantity": 2, "price": 200, "currency": "RON",
             "isTaxIncluded": False, "measuringUnitName": "buc", "taxPercentage": 21}],
        "observations": "Marfa se ridica de la sediu in termen de 5 zile lucratoare",
        "mentions": "Plata se face in contul IBAN specificat in contract"}
    assert str(compared.url) == f"{host}/invoice/paymentstatus?cif=RO11111111&seriesname=FCT&number=0107"
    assert (result.status, result.provider_id, result.raw["documentId"]) == ("submitted", "FCT/0107", 20363)
    assert str(written.url) == f"{host}/invoice/pdf?cif=RO11111111&seriesname=FCT&number=0107"
    assert result.transmitted == PDF.content, "il file consegnato non è partito: la fattura è quella di SmartBill"
    assert "L'esito si legge in SmartBill" in result.message


def test_amounts_leave_as_the_exact_numbers_they_are():
    lines = [LineItem("Minut", Decimal(1000), Decimal("0.0123"), Decimal(21))]
    transport, wire = _smartbill(_series(), _issued(), _total(14.88))
    result = run(transport.transmit(*dated(lines=lines)))
    assert b'"price": 0.0123' in wire.seen[1].content and wire.body(1)["precision"] == 4
    assert result.status == "submitted"


def test_what_has_no_field_is_read_on_the_invoice():
    """Riferimenti, conto e modo di pagamento vanno nelle menzioni; il documento di trasporto ha ``aviz``."""
    account = BankAccount(iban="RO49AAAA1B31007593840000", bank_name="BCR")
    transport, wire = _smartbill(_series(), _issued(), _total())
    run(transport.transmit(*dated(
        payment_terms_note=None, buyer_reference="CC-7", exigibility=VatExigibility.DEFERRED,
        payments=[Payment(means=PaymentMeans.CARD, account=account)],
        references=[DocumentReference("order", "PO-9", date(2026, 6, 1)), DocumentReference("contract", "C-3"),
                    DocumentReference("ddt", "AV-12", date(2026, 6, 14))])))
    body = wire.body(1)
    assert body["mentions"] == ("Referinta cumparatorului: CC-7; Comanda: PO-9 din 01.06.2026; Contract: C-3; "
                                "Modalitate de plata: card; Cont: RO49AAAA1B31007593840000, BCR")
    assert (body["aviz"], body["usePaymentTax"], "dueDate" in body) == ("AV-12 din 14.06.2026", True, False)


@pytest.mark.parametrize(("buyer", "written"), [
    ({"vat_number": None, "tax_code": None, "registration_number": "22222222"},
     {"vatCode": "22222222", "isTaxPayer": False}),
    ({"vat_number": None, "registration_number": None}, {"vatCode": "-", "isTaxPayer": False}),
    ({"vat_number": "DE123456789", "registration_number": "HRB 7", "country_code": "DE",
      "address": Address("Musterstrasse 1", "10115", "Berlin", country="DE")},
     {"vatCode": "DE123456789", "isTaxPayer": True, "regCom": "HRB 7", "address": "Musterstrasse 1, 10115",
      "city": "Berlin", "country": "DE"}),
    ({"address": Address("Str. Memorandumului 28", "400114", "Cluj-Napoca", "RO-CJ", country="RO")},
     {"city": "Cluj-Napoca", "county": "Cluj", "address": "Str. Memorandumului 28, 400114"}),
    ({"address": Address("Bd. Unirii 1", "", "SECTOR3", "București", country="RO")},
     {"city": "Sector 3", "county": "Bucuresti"}),
])
def test_the_client_is_written_as_e_factura_wants_it(buyer, written):
    """Una persona ha «-» al posto del codice; județ e settore coi nomi degli esempi."""
    invoice = dated()[1]
    transport, wire = _smartbill(_series(), _issued(), _total())
    run(transport.transmit(*dated(buyer=replace(invoice.buyer, **buyer))))
    client = wire.body(1)["client"]
    assert {name: client.get(name) for name in written} == written


def test_the_discount_of_the_whole_invoice_covers_every_line():
    """``numberOfItems`` conta le voci prima dello sconto: senza, SmartBill lo ignora e risponde di sì."""
    lines = [LineItem("Produs 1", Decimal(1), Decimal(100), Decimal(21)),
             LineItem("Produs 2", Decimal(1), Decimal(200), Decimal(21))]
    transport, wire = _smartbill(_series(), _issued(), _total(350.9))
    result = run(transport.transmit(*dated(
        lines=lines, allowances_charges=[AllowanceCharge(Decimal(10), reason="Fidelitate", vat_rate=Decimal(21))])))
    assert wire.body(1)["products"][-1] == {
        "name": "Fidelitate", "isDiscount": True, "numberOfItems": 2, "discountType": 1, "discountValue": -10,
        "measuringUnitName": "buc", "taxPercentage": 21}
    assert result.status == "submitted"


def test_a_return_has_a_negative_quantity():
    """``price`` ha un minimo di 0."""
    lines = [LineItem("Produs 1", Decimal(1), Decimal(100), Decimal(21)),
             LineItem("Retur", Decimal(1), Decimal(-30), Decimal(21))]
    transport, wire = _smartbill(_series(), _issued(), _total(84.7))
    run(transport.transmit(*dated(lines=lines)))
    assert [(line["quantity"], line["price"]) for line in wire.body(1)["products"]] == [(1, 100), (-1, 30)]


def test_the_names_of_the_account_are_used():
    lines = [LineItem("Faina", Decimal(3), Decimal(4), Decimal(11), unit_of_measure="KGM"),
             LineItem("Export", Decimal(1), Decimal(100), Decimal(0), nature=VatNature.NOT_TAXABLE_EXPORT)]
    transport, wire = _smartbill(_series(), _issued(), _total(113.32), extra={
        "units": {"KGM": "kg"}, "tax_names": {"11": "Redusa", "G": "SDD"}, "extra_fields": {"language": "EN"}})
    run(transport.transmit(*dated(lines=lines)))
    body = wire.body(1)
    assert [(line["measuringUnitName"], line["taxPercentage"], line["taxName"]) for line in body["products"]] == [
        ("kg", 11, "Redusa"), ("buc", 0, "SDD")]
    assert body["language"] == "EN"


def test_a_zero_rate_without_a_name_stops_with_the_names_of_the_account():
    """«Pentru cota 0%, specifica intotdeauna si un taxName»: altrimenti diventa «Taxare inversa»."""
    lines = [LineItem("Export", Decimal(1), Decimal(100), Decimal(0), nature=VatNature.NOT_TAXABLE_EXPORT)]
    taxes = ok({**_EMPTY, "taxes": [{"name": "Normala", "percentage": 21}, {"name": "Taxare inversa", "percentage": 0},
                                    {"name": "SDD", "percentage": 0}]})
    transport, wire = _smartbill(_series(), taxes)
    with pytest.raises(ProviderConfigError, match=r"G manca.*Taxare inversa, SDD"):
        run(transport.transmit(*dated(lines=lines)))
    assert sent(wire) == [READ, ("GET", "/tax")]


def test_the_reverse_charge_has_the_name_of_the_page():
    lines = [LineItem("Deseuri", Decimal(1), Decimal(100), Decimal(0), nature=VatNature.REVERSE_CHARGE)]
    transport, wire = _smartbill(_series(), _issued(), _total(100))
    run(transport.transmit(*dated(lines=lines)))
    assert wire.body(1)["products"][0]["taxName"] == "Taxare inversa"


# ── il numero ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize("number", ["FCT107", "FCT0107", "FCT-0107", "FCT/107", "FCT 107"])
def test_the_next_number_of_a_series_is_the_one_that_leaves(number):
    transport, wire = _smartbill(_series(FC=9, FCT=107), _issued(), _total())
    run(transport.transmit(*dated(number)))
    assert wire.body(1)["seriesName"] == "FCT"


@pytest.mark.parametrize("number", ["FCT0106", "FCT108", "2026/107", "ALTA0107", "FCT"])
def test_another_number_stops_before_the_invoice(number):
    """SmartBill darebbe a questa fattura il 107: una già emessa (106) diventerebbe un doppione."""
    transport, wire = _smartbill(_series())
    with pytest.raises(ValidationError, match="next_numbers"):
        run(transport.transmit(*dated(number)))
    assert sent(wire) == [READ]


def test_the_next_numbers_are_told():
    transport, _ = _smartbill(_series(FCT=107, fac=3821))
    assert run(transport.next_numbers()) == {"FCT": 107, "fac": 3821}


@pytest.mark.parametrize("answer", [_issued("0108"), _issued("0107", "ALTA")])
def test_a_number_that_is_not_ours_is_told_and_never_sent_again(answer):
    """Fra la domanda e la fattura un'altra persona può averne emessa una."""
    transport, _ = _smartbill(_series(), answer, _total())
    result = run(transport.transmit(*dated()))
    assert (result.status, result.raw["differences"]) == ("error", ["il numero"])
    assert "Non rimandarla" in result.message


def test_a_different_total_is_told():
    transport, _ = _smartbill(_series(), _issued(), _total(605))
    result = run(transport.transmit(*dated()))
    assert result.status == "error" and result.provider_id == "FCT/0107"
    assert result.raw["differences"] == ["il totale (605.00 invece di 592.90)"]


@pytest.mark.parametrize("answer", [NO_INVOICE, _error("Internal Server Error!", 500), lost(), _error("Altro", 200)])
def test_a_total_that_cannot_be_read_does_not_lose_the_invoice(answer, no_waiting):
    transport, _ = _smartbill(_series(), _issued(), *[answer] * 3)
    result = run(transport.transmit(*dated()))
    assert (result.status, result.provider_id) == ("submitted", "FCT/0107")
    assert "Il totale non si è potuto confrontare" in result.message


def test_a_total_in_another_currency_is_not_compared():
    """La pagina non dice in quale valuta è ``invoiceTotalAmount``."""
    transport, wire = _smartbill(_series(), _issued())
    result = run(transport.transmit(*dated(currency="EUR")))
    assert sent(wire) == [READ, ISSUE, WRITTEN] and "Il totale non si è potuto confrontare" in result.message
    assert {line.get("currency") for line in wire.body(1)["products"]} == {"EUR", None}


# ── ciò che da qui non passa ───────────────────────────────────────────────


@pytest.mark.parametrize(("over", "named"), [
    ({"document_type": DocumentType.DEBIT_NOTE}, "tipo documento TD05"),
    ({"currency": "BGN"}, "valuta BGN"),
    ({"withholdings": [WithholdingTax(Decimal(20), Decimal(20))]}, "ritenuta"),
    ({"stamp_duty": Decimal(2)}, "bollo"),
    ({"rounding": Decimal("0.01")}, "arrotondamento"),
    ({"exigibility": VatExigibility.SPLIT_PAYMENT}, "scissione dei pagamenti"),
    ({"allowances_charges": [AllowanceCharge(Decimal(5), is_charge=True, vat_rate=Decimal(21))]}, "maggiorazioni"),
    ({"payments": [Payment(amount=Decimal(100)), Payment(amount=Decimal("492.90"))]}, "più scadenze"),
    ({"payments": [Payment(amount=Decimal(100))]}, "un pagamento parziale"),
    ({"references": [DocumentReference("ddt", "1"), DocumentReference("ddt", "2")]}, "più documenti di trasporto"),
    ({"references": [DocumentReference("order", "1", line_numbers=[1])]}, "riferimenti a singole righe"),
    ({"lines": [LineItem("Minut", Decimal(3), Decimal("0.01234"), Decimal(21))]}, "più di quattro decimali"),
    ({"lines": [LineItem("Minut", Decimal(3), Decimal("0.123"), Decimal(21))]}, "un importo esatto al centesimo"),
    ({"lines": [LineItem("Minut", Decimal(1), Decimal(1), Decimal(21))] * 401}, "più di 400 righe"),
])
def test_what_smartbill_cannot_carry_is_named_and_nothing_leaves(over, named):
    transport, wire = _smartbill()
    with pytest.raises(ValidationError, match=named):
        run(transport.transmit(dated()[0], dated()[1].__class__(**{**vars(dated()[1]), **over})))
    assert wire.seen == []


@pytest.mark.parametrize(("address", "why"), [
    (Address("Str. Lunga 1", "", "Cluj-Napoca", country="RO"), "județ"),
    (Address("Str. Lunga 1", "", "Cluj-Napoca", "XX", country="RO"), "județ"),
    (Address("Str. Lunga 1", "", "Bucuresti", "RO-B", country="RO"), "settore")])
def test_a_client_e_factura_would_refuse_stops_here(address, why):
    transport, wire = _smartbill()
    buyer = replace(dated()[1].buyer, address=address)
    with pytest.raises(ValidationError, match=why):
        run(transport.transmit(dated()[0], replace(dated()[1], buyer=buyer)))
    assert wire.seen == []


def test_the_invoice_of_another_company_does_not_leave_in_the_name_of_this_one():
    transport, wire = _smartbill(company_id="RO33333333")
    with pytest.raises(ValidationError, match="company_id"):
        run(transport.transmit(*dated()))
    assert wire.seen == []


# ── lo storno ──────────────────────────────────────────────────────────────


def test_a_credit_note_reverses_the_whole_invoice():
    """``POST /invoice/reverse``, com'è nella pagina; lo storno ha il prossimo numero della serie."""
    transport, wire = _smartbill(_series(FCT=108), _total(), _issued("0108"), _total(-592.9))
    result = run(transport.transmit(*storno()))
    assert sent(wire) == [READ, TOTAL, REVERSE, TOTAL, WRITTEN] and result.transmitted == PDF.content
    assert wire.body(2) == {"companyVatCode": "RO11111111", "seriesName": "FCT", "number": "0107",
                            "issueDate": "2026-06-15"}
    assert (result.status, result.provider_id) == ("submitted", "FCT/0108")


@pytest.mark.parametrize(("replies", "over", "why"), [
    ([_series(FCT=108), _total(600)], {}, "una fattura intera"),
    ([_series(FCT=108), NO_INVOICE], {}, "una fattura intera"),
    ([_series(FCT=108)], {"references": [DocumentReference("invoice", "ALTA7")]}, "ne ha un'altra"),
    ([], {"references": []}, "deve indicare quella sola"),
    ([], {"references": [DocumentReference("invoice", "FCT0106"), DocumentReference("invoice", "FCT0107")]},
     "deve indicare quella sola"),
    ([], {"causale": "Reso"}, "la causale")])
def test_a_credit_note_that_is_not_the_reverse_of_one_invoice_stops(replies, over, why):
    transport, wire = _smartbill(*replies)
    with pytest.raises(ValidationError, match=why):
        run(transport.transmit(*storno(**over)))
    assert REVERSE not in sent(wire)
