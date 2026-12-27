"""Exact Online crea la fattura campo per campo, la confronta e la stampa: contro le sue pagine pubbliche.

https://start.exactonline.nl/docs/HlpRestAPIResources.aspx e le voci di ``HlpRestAPIResourcesDetails.aspx``, lette il
2026-12-26: i nomi dei campi e i valori che possono avere sono quelli, i dati sono inventati. Il numero 14700003 è
quello dell'esempio dell'assistenza. I codici dell'azienda sono in ``test_adapter_exact_codes.py``, ciò che succede
dopo la creazione in ``test_adapter_exact_after.py``.
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import replace
from datetime import date
from decimal import Decimal
from typing import Any

import httpx
import pytest

from einvoice import (
    Address,
    AllowanceCharge,
    Attachment,
    DocumentReference,
    DocumentType,
    Invoice,
    LineItem,
    Party,
    Payment,
    get_renderer,
)
from einvoice.enums import VatExigibility
from einvoice.errors import ProviderConfigError, ProviderError, ValidationError
from einvoice.formats.base import RenderedDocument
from einvoice.models import ArticleCode, BankAccount, ManagementData
from einvoice.transport import transport_for_provider
from einvoice.transport.adapters.exact import ExactTransport
from wire_tools import ScriptedWire, ok

HOST, API = "https://start.exactonline.nl", "/api/v1/123456"
INVOICES, LINES = f"{API}/salesinvoice/SalesInvoices", f"GET {API}/salesinvoice/SalesInvoiceLines"
CREATE, FIND, PRINT = f"POST {INVOICES}", f"GET {INVOICES}", f"POST {API}/salesinvoice/PrintedSalesInvoices"
DIVISIONS, JOURNALS = f"GET {API}/system/Divisions", f"GET {API}/financial/Journals"
ITEMS, UNITS, VAT_CODES = f"GET {API}/logistics/Items", f"GET {API}/logistics/Units", f"GET {API}/vat/VATCodes"
CUSTOMERS, NEW_CUSTOMER = f"GET {API}/crm/Accounts", f"POST {API}/crm/Accounts"
DOCUMENTS, ATTACHMENTS = f"GET {API}/documents/Documents", f"GET {API}/documents/DocumentAttachments"
WRITTEN = "GET /docs/SysAttachment.aspx"

INVOICE, CUSTOMER = "5d1c2f3a-0b7e-4c11-9a53-1f6f0a9b7c01", "8a4b7c52-6d0e-4f3b-8f26-2c9d5e1a4b02"
ADVICE, BOOK = "c3a9e1d4-52f7-4e08-b1c6-7d8e9f0a1b03", "e7f6d5c4-b3a2-4190-8f7e-6d5c4b3a2904"
DOCUMENT = "1b2c3d4e-5f60-4718-9a2b-3c4d5e6f7a05"
XML = b"<Invoice>14700003</Invoice>"

SELLER = Party(name="Voorbeeld BV", vat_number="NL004495445B01", country_code="NL", registration_number="12345678",
               address=Address("Voorbeeldstraat 1", "2628 XJ", "Delft", country="NL"))
BUYER = Party(name="Boekhandel 't Hoekje", vat_number="NL123456782B90", country_code="NL", email="info@hoekje.example",
              address=Address("Marktplein 7", "3511 AB", "Utrecht", country="NL"))
HOURS = LineItem("Advies", Decimal(10), Decimal(95), Decimal(21), unit_of_measure="HUR", article_code="ADVIES")
BOOKS = LineItem("Handleiding", Decimal(3), Decimal("33.33"), Decimal(9), article_code="BOEK")
#: 1049.99 senza IVA, 199.50 e 9.00 di IVA, 1258.49 in tutto.
WHOLE: dict[str, Any] = {
    "number": "14700003", "date": date(2026, 12, 1), "seller": SELLER, "buyer": BUYER, "lines": [HOURS, BOOKS],
    "buyer_reference": "PO-7", "payments": [Payment(due_date=date(2026, 12, 31))]}
FILE = get_renderer("ubl").render(Invoice(**WHOLE))

#: La fattura com'è in Exact: ``Status`` 20 è «open», 50 «processed». Le date sono il 1 e il 31 dicembre 2026.
OPENED: dict[str, Any] = {
    "InvoiceID": INVOICE, "InvoiceNumber": 14700003, "InvoiceDate": "/Date(1796083200000)/", "Status": 20,
    "InvoiceStatusInformation": None, "Type": 8020, "Journal": "70", "Currency": "EUR", "AmountFC": 1258.49,
    "AmountFCExclVat": 1049.99, "VATAmountFC": 208.5, "DueDate": "/Date(1798675200000)/",
    "Description": "Ref. 14700003 (2026-12-01)", "YourRef": "PO-7", "InvoiceTo": CUSTOMER}
BOOKED = {**OPENED, "Status": 50}
WRITTEN_LINES: list[dict[str, Any]] = [
    {"LineNumber": 1, "ItemCode": "ADVIES", "Quantity": 10, "UnitPrice": 95, "AmountFC": 950, "VATAmountFC": 199.5,
     "Description": "Advies"},
    {"LineNumber": 2, "ItemCode": "BOEK", "Quantity": 3, "UnitPrice": 33.33, "AmountFC": 99.99, "VATAmountFC": 9,
     "Description": "Handleiding"}]
CARD: dict[str, Any] = {
    "ID": CUSTOMER, "Code": "                40", "Name": BUYER.name, "Status": "C", "Blocked": False,
    "VATNumber": "NL123456782B90", "ChamberOfCommerce": None, "AddressLine1": "Marktplein 7", "Postcode": "3511 AB",
    "City": "Utrecht", "State": None, "Country": "NL", "Email": "info@hoekje.example", "OINNumber": None,
    "GlnNumber": None, "PeppolIdentifier": None}
SALES: dict[str, Any] = {"Code": "70", "Description": "Verkoopboek", "Type": 20, "IsBlocked": False, "Currency": "EUR",
                         "AllowVariableCurrency": False, "BankAccountIBAN": None}
BANK = {**SALES, "Code": "20", "Description": "Bank", "Type": 12, "BankAccountIBAN": "NL91ABNA0417164300"}
RATE: dict[str, Any] = {"Code": "2", "Description": "Btw 21%", "Percentage": 0.21, "Type": "E", "IsBlocked": False,
                        "Charged": False, "VatMargin": 0, "OssCountry": None, "VATTransactionType": "B"}
SOLD: dict[str, Any] = {"ID": BOOK, "Code": "BOEK", "Unit": "st", "UnitType": "O", "IsSalesItem": True,
                        "IsFractionAllowedItem": False}
SENT = {"InvoiceID": INVOICE, "Document": DOCUMENT,
        "DocumentCreationSuccess": "Created: Document + Attachment - Invoice number: 14700003",
        "PeppolCreationSuccess": "Verzonden"}
READS: dict[str, Any] = {
    DIVISIONS: [{"Code": 123456, "CustomerName": "Voorbeeld BV", "VATNumber": "004495445B01", "OBNumber": None,
                 "ChamberOfCommerceNumber": "12345678", "SiretNumber": None}],
    JOURNALS: [BANK, SALES],
    ITEMS: [{**SOLD, "ID": ADVICE, "Code": "ADVIES", "Unit": "uur", "UnitType": "T", "IsFractionAllowedItem": True}, SOLD],
    UNITS: [{"Code": "uur", "TimeUnit": "hh"}, {"Code": "dag", "TimeUnit": "dd"}],
    VAT_CODES: [{**RATE, "Code": "1", "Description": "Btw 9%", "Percentage": 0.09}, RATE],
    CUSTOMERS: [CARD], LINES: WRITTEN_LINES,
    ATTACHMENTS: [{"FileName": f"SalesInvoice.{kind}", "Url": f"{HOST}/docs/SysAttachment.aspx?ID={kind}"}
                  for kind in ("pdf", "xml")]}


def listed(*entries: dict[str, Any], following: str = "") -> httpx.Response:
    """Un elenco di OData v2, e l'indirizzo della pagina seguente."""
    return ok({"d": {"results": list(entries), **({"__next": following} if following else {})}})


def invoices(*states: Any, found: tuple[dict[str, Any], ...] = ()) -> Callable[[httpx.Request], httpx.Response]:
    """``SalesInvoices``: la ricerca trova ``found``, e chi chiede per identificativo ha ogni volta il prossimo di
    ``states``."""
    left = list(states)

    def reply(request: httpx.Request) -> httpx.Response:
        if not request.url.params["$filter"].startswith("InvoiceID eq "):
            return listed(*found)
        state = left.pop(0) if len(left) > 1 else left[0]
        return listed(state) if isinstance(state, dict) else state(request) if callable(state) else state
    return reply


def account(**changed: Any) -> dict[str, Any]:
    """Le risposte dell'azienda, una per percorso. ``changed`` ne sostituisce qualcuna."""
    answers = {**READS, FIND: invoices(OPENED, BOOKED), CREATE: ok({"d": OPENED}, 201), PRINT: ok({"d": SENT}, 201),
               WRITTEN: httpx.Response(200, content=XML, headers={"Content-Type": "text/xml"}), **changed}
    return {path: listed(*answer) if isinstance(answer, list) else answer for path, answer in answers.items()}


def bill(**over: Any) -> tuple[RenderedDocument, Invoice]:
    """La fattura delle prove, e un file: Exact non lo guarda."""
    return FILE, Invoice(**{**WHOLE, **over})


def exact(changed: dict[str, Any] | None = None, *, environment: str = "production",
          **extra: Any) -> tuple[ExactTransport, ScriptedWire]:
    wire = ScriptedWire(routes=account(**(changed or {})))
    declared = {"confirm_test_credentials": True} if environment == "sandbox" else {}
    return transport_for_provider("exact", wire=wire, environment=environment, api_key="gettone", company_id="123456",
                                  extra=extra, **declared), wire


def run(work: Any) -> Any:
    return asyncio.run(work)


def sent(wire: ScriptedWire, call: str = CREATE) -> dict[str, Any]:
    """Il corpo della richiesta, la prima volta che parte."""
    return wire.body(wire.calls.index(call))


def questions(wire: ScriptedWire, call: str) -> list[str]:
    """I filtri con cui un elenco è stato chiesto."""
    return [request.url.params.get("$filter", "") for request, made in zip(wire.seen, wire.calls, strict=True)
            if made == call]


def asked(changed: dict[str, Any] | None = None, over: dict[str, Any] | None = None, **extra: Any) -> dict[str, Any]:
    """Ciò che parte per una fattura che, per il resto, è quella delle prove. Il confronto poi non torna, e non conta."""
    transport, wire = exact(changed, **extra)
    run(transport.transmit(*bill(**(over or {}))))
    return sent(wire)


def refused(kind: type[Exception], changed: dict[str, Any] | None = None, over: dict[str, Any] | None = None,
            **extra: Any) -> str:
    """Il messaggio di una fattura che si ferma prima di nascere."""
    transport, wire = exact(changed, **extra)
    with pytest.raises(kind) as stopped:
        run(transport.transmit(*bill(**(over or {}))))
    assert not {CREATE, NEW_CUSTOMER, PRINT} & set(wire.calls)
    return str(stopped.value)


# ── l'invio ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("environment", ["production", "sandbox"])
def test_the_invoice_is_created_compared_printed_and_read(environment):
    transport, wire = exact(environment=environment)
    result = run(transport.transmit(*bill()))
    request = wire.seen[wire.calls.index(CREATE)]
    assert str(request.url) == f"{HOST}{INVOICES}"
    assert (request.headers["authorization"], request.headers["accept"], request.headers["content-type"]) == (
        "Bearer gettone", "application/json", "application/json")
    assert sent(wire) == {
        "Journal": "70", "Type": 8020, "Currency": "EUR", "Description": "Ref. 14700003 (2026-12-01)",
        "YourRef": "PO-7", "DueDate": "2026-12-31", "OrderedBy": CUSTOMER, "InvoiceTo": CUSTOMER,
        "SalesInvoiceLines": [
            {"Item": ADVICE, "Quantity": 10, "UnitPrice": 95, "VATCode": "2", "VATAmountFC": 199.5,
             "Description": "Advies"},
            {"Item": BOOK, "Quantity": 3, "UnitPrice": 33.33, "VATCode": "1", "VATAmountFC": 9,
             "Description": "Handleiding"}]}
    assert sent(wire, PRINT) == {
        "InvoiceID": INVOICE, "InvoiceDate": "2026-12-01", "SendInvoiceViaPeppol": True, "SendEmailToCustomer": False,
        "SendInvoiceToCustomerPostbox": False, "SendOutputBasedOnAccount": False}
    assert wire.calls == [DIVISIONS, FIND, JOURNALS, ITEMS, VAT_CODES, UNITS, CUSTOMERS, CREATE, FIND, LINES, PRINT,
                          FIND, ATTACHMENTS, WRITTEN]
    assert (result.status, result.provider_id, result.resumable) == ("submitted", INVOICE, False)
    assert (result.transmitted, result.raw["InvoiceNumber"]) == (XML, 14700003)
    assert result.message == "La fattura è registrata in Exact e mandata con Peppol."


def test_every_question_names_its_fields_and_quotes_its_texts():
    """Un apice in un nome si scrive due volte: altrimenti chiuderebbe il testo, e il filtro sarebbe un altro."""
    transport, wire = exact()
    run(transport.transmit(*bill()))
    assert questions(wire, DIVISIONS) == ["Code eq 123456"]
    assert questions(wire, FIND) == [
        "startswith(Description,'Ref. 14700003 (2026-12-01)') eq true or InvoiceNumber eq 14700003",
        *[f"InvoiceID eq guid'{INVOICE}'"] * 2]
    assert questions(wire, ITEMS) == ["Code eq 'ADVIES' or Code eq 'BOEK'"]
    assert questions(wire, CUSTOMERS) == [
        "VATNumber eq 'NL123456782B90' or VATNumber eq '123456782B90' or Name eq 'Boekhandel ''t Hoekje'"]
    assert questions(wire, LINES) == [f"InvoiceID eq guid'{INVOICE}'"]
    assert questions(wire, ATTACHMENTS) == [f"Document eq guid'{DOCUMENT}'"]
    assert dict(wire.seen[-1].url.params) == {"ID": "xml", "Download": "1"}
    reads = [request for request in wire.seen if request.method == "GET" and "/api/" in str(request.url)]
    assert all(request.url.params["$select"] for request in reads)


def test_the_lists_of_the_company_are_read_once_and_the_invoice_every_time():
    transport, wire = exact()
    for _again in range(2):
        run(transport.transmit(*bill()))
    assert [wire.calls.count(call) for call in (DIVISIONS, JOURNALS, VAT_CODES, UNITS)] == [1] * 4
    assert questions(wire, FIND)[0] == questions(wire, FIND)[3] != questions(wire, FIND)[1]


def test_options_add_fields_and_never_change_the_invoice():
    transport, wire = exact(extra_fields={"Remarks": "bedankt", "Journal": "99", "YourRef": "altro"},
                            line_fields={"CostCenter": "NL", "Quantity": 9},
                            print_fields={"DocumentLayout": BOOK, "SendInvoiceViaPeppol": False})
    run(transport.transmit(*bill()))
    body, printed = sent(wire), sent(wire, PRINT)
    assert (body["Remarks"], body["Journal"], body["YourRef"]) == ("bedankt", "70", "PO-7")
    assert [(line["CostCenter"], line["Quantity"]) for line in body["SalesInvoiceLines"]] == [("NL", 10), ("NL", 3)]
    assert (printed["DocumentLayout"], printed["SendInvoiceViaPeppol"]) == (BOOK, True)


@pytest.mark.parametrize(("way", "flag"), [
    ("peppol", "SendInvoiceViaPeppol"), ("email", "SendEmailToCustomer"), ("postbox", "SendInvoiceToCustomerPostbox"),
    ("account", "SendOutputBasedOnAccount"), ("none", "")])
def test_the_way_it_leaves_is_one_and_the_others_are_denied(way, flag):
    """La scheda del cliente può averne uno suo: ciò che non si vuole si dice."""
    transport, wire = exact(send_via=way)
    run(transport.transmit(*bill()))
    flags = {name: value for name, value in sent(wire, PRINT).items() if name.startswith("Send")}
    assert len(flags) == 4 and [name for name, value in flags.items() if value] == [flag][:bool(flag)]


# ── il numero ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize("number", ["2026/0007", "014700003", "3000000000", "0"])
def test_a_number_exact_could_never_give_stops_before_any_call(number):
    """``InvoiceNumber`` è un ``Int32``, e lo dà Exact."""
    transport, wire = exact()
    with pytest.raises(ValidationError, match="accept_number") as stopped:
        run(transport.transmit(*bill(number=number)))
    assert wire.seen == [] and number not in str(stopped.value)


def test_who_accepts_the_number_of_exact_finds_it_in_the_answer():
    own = {**OPENED, "Description": "Ref. 2026/0007 (2026-12-01)"}
    transport, wire = exact({FIND: invoices(own, {**own, "Status": 50})}, accept_number=True)
    result = run(transport.transmit(*bill(number="2026/0007")))
    assert questions(wire, FIND)[0] == "startswith(Description,'Ref. 2026/0007 (2026-12-01)') eq true"
    assert sent(wire)["Description"] == "Ref. 2026/0007 (2026-12-01)"
    assert result.status == "submitted" and "raw['InvoiceNumber']" in result.message
    assert result.raw["InvoiceNumber"] == 14700003


@pytest.mark.parametrize("changed", [
    {}, {"Status": 50}, {"Description": "Ref. 14700002 (2026-12-01)"}])
def test_an_invoice_that_is_already_there_is_not_created_again(changed):
    """Anche quella rinumerata dopo la creazione: il numero di Exact, la data e il totale sono i suoi."""
    told = refused(ValidationError, {FIND: invoices(OPENED, found=({**OPENED, **changed},))})
    assert "è già in Exact" in told and "resend" in told and "14700003" not in told


@pytest.mark.parametrize("described", ["Consulenza", "Ref. 14700002 (2026-12-01)"])
def test_the_number_of_another_invoice_is_not_used_twice(described):
    """Nemmeno se è una nostra dello stesso giorno: il totale dice che è un'altra."""
    other = {**OPENED, "Description": described, "AmountFC": 10}
    assert "già di un'altra fattura" in refused(ValidationError, {FIND: invoices(OPENED, found=(other,))})


@pytest.mark.parametrize("changed", [
    {"Journal": "71"}, {"InvoiceDate": "/Date(1764547200000)/"}])     # il 1 dicembre 2025
def test_every_journal_and_every_year_has_its_numbers(changed):
    other = {**OPENED, "Description": "Consulenza", "AmountFC": 10, **changed}
    transport, _wire = exact({FIND: invoices(OPENED, BOOKED, found=(other,))})
    assert run(transport.transmit(*bill())).status == "submitted"


# ── chi vende, e su quale conto ────────────────────────────────────────────


def test_the_invoice_of_another_company_does_not_leave_in_the_name_of_this_one():
    other = replace(SELLER, vat_number="NL123456782B12", registration_number="87654321")
    told = refused(ValidationError, over={"seller": other})
    assert "non è l'azienda di company_id" in told and "123456782" not in told


@pytest.mark.parametrize("company", [
    {"VATNumber": None, "ChamberOfCommerceNumber": "12345678"}, {"VATNumber": None, "ChamberOfCommerceNumber": None},
    {"VATNumber": "NL.0044.95.445.B01", "ChamberOfCommerceNumber": None}])
def test_a_company_is_known_by_any_of_its_numbers(company):
    transport, _wire = exact({DIVISIONS: [{**READS[DIVISIONS][0], **company}]})
    assert run(transport.transmit(*bill())).status == "submitted"


def test_a_company_the_token_does_not_see_is_told():
    assert "divisions()" in refused(ProviderConfigError, {DIVISIONS: []})


def test_the_bank_account_is_one_of_the_company():
    """La fattura porta il conto che dice Exact: un altro IBAN non ci arriverebbe."""
    def paid(iban: str) -> dict[str, Any]:
        return {"payments": [Payment(due_date=date(2026, 12, 31), account=BankAccount(iban=iban))]}

    assert asked(over=paid("NL91 ABNA 0417 1643 00"))["Journal"] == "70"
    told = refused(ValidationError, over=paid("NL20INGB0001234567"))
    assert "il conto" in told and "INGB" not in told


# ── ciò che si legge sulla fattura ─────────────────────────────────────────


def test_a_credit_note_has_negative_quantities_and_positive_prices():
    """``Type`` 8021. «In case of a credit invoice the amount should have negative value»."""
    body = asked(over={"document_type": DocumentType.CREDIT_NOTE,
                       "references": [DocumentReference("invoice", "14700001", date(2026, 11, 3))]})
    assert body["Type"] == 8021
    assert [(line["Quantity"], line["UnitPrice"], line["VATAmountFC"]) for line in body["SalesInvoiceLines"]] == [
        (-10, 95, -199.5), (-3, 33.33, -9)]
    assert body["Description"] == "Ref. 14700003 (2026-12-01); Invoice: 14700001 (2026-11-03)"


def test_the_vat_of_the_lines_is_the_one_of_the_invoice():
    """Tre righe da due centesimi al 21%: arrotondate una per una farebbero zero, e l'IVA della fattura è un cent."""
    line = replace(BOOKS, quantity=Decimal(1), unit_price=Decimal("0.02"), vat_rate=Decimal(21))
    over = {"lines": [line] * 3}
    assert bill(**over)[1].tax_total() == Decimal("0.01")
    assert [one["VATAmountFC"] for one in asked(over=over)["SalesInvoiceLines"]] == [0, 0.01, 0]


def test_a_discount_is_in_the_price_and_is_told():
    line = replace(BOOKS, unit_price=Decimal(10), discounts=[
        AllowanceCharge(Decimal("1.50"), reason="Kwantumkorting"), AllowanceCharge(Decimal("0.75"), is_charge=True)])
    written, = asked(over={"lines": [line]})["SalesInvoiceLines"]
    assert (written["Quantity"], written["UnitPrice"]) == (3, float(line.total / 3))
    assert written["Description"] == "Handleiding (Price 10; Discount 1.50 Kwantumkorting; Charge 0.75)"


def test_a_negative_price_becomes_a_negative_quantity():
    """EN 16931, BR-27: il prezzo di una riga non è mai negativo."""
    line = replace(BOOKS, unit_price=Decimal(-5))
    written = asked(over={"lines": [HOURS, line]})["SalesInvoiceLines"][1]
    assert (written["Quantity"], written["UnitPrice"], written["VATAmountFC"]) == (-3, 5, -1.35)


def test_what_has_no_field_is_read_on_the_invoice():
    line = replace(HOURS, period_start=date(2026, 11, 1), period_end=date(2026, 11, 30),
                   article_codes=[ArticleCode("EAN", "8712345678906")])
    body = asked(over={
        "lines": [line], "causale": "Werk\nnovember", "payment_terms_note": "30 dagen netto", "buyer_reference": None,
        "references": [DocumentReference("order", "PO-9", date(2026, 10, 2)), DocumentReference("contract", "C-3")]})
    assert body["Description"] == "Ref. 14700003 (2026-12-01); Werk november; Contract: C-3; 30 dagen netto"
    assert (body["YourRef"], body["OrderDate"]) == ("PO-9", "2026-10-02")
    written, = body["SalesInvoiceLines"]
    assert written["Description"] == "Advies (2026-11-01 - 2026-11-30; 8712345678906)"
    assert (written["StartTime"], written["EndTime"]) == ("2026-11-01", "2026-11-30")


# ── ciò che da qui non passa ───────────────────────────────────────────────


@pytest.mark.parametrize(("over", "named"), [
    ({"document_type": DocumentType.DEBIT_NOTE}, "tipo documento"),
    ({"allowances_charges": [AllowanceCharge(Decimal(1), vat_rate=Decimal(21))]}, "sul totale"),
    ({"rounding": Decimal("0.01")}, "arrotondamento"), ({"attachments": [Attachment("a.pdf", b"%PDF")]}, "allegati"),
    ({"exigibility": VatExigibility.DEFERRED}, "esigibilità"), ({"split_payment": True}, "esigibilità"),
    ({"lines": [replace(BOOKS, management_data=[ManagementData("TIPO", text="x")])]}, "altri dati gestionali"),
    ({"lines": [replace(BOOKS, quantity=Decimal(0), discounts=[AllowanceCharge(Decimal(5), is_charge=True)])]},
     "senza quantità"),
    ({"references": [DocumentReference("order", "PO-7", line_numbers=[1])]}, "singole righe"),
    ({"references": [DocumentReference("order", "PO-7"), DocumentReference("order", "PO-8")]}, "più ordini"),
    ({"references": [DocumentReference("order", "PO-8")]}, "un riferimento del cliente diverso dal numero d'ordine"),
    ({"payments": [Payment(amount=Decimal(9)), Payment(amount=Decimal("1249.49"))]}, "più scadenze"),
    ({"payments": [Payment(amount=Decimal(9))]}, "parziale")])
def test_what_exact_cannot_carry_is_named_and_nothing_leaves(over, named):
    transport, wire = exact(accept_number=True)
    with pytest.raises(ValidationError, match=named):
        run(transport.transmit(*bill(**over)))
    assert wire.seen == []


# ── le aziende, l'accesso ──────────────────────────────────────────────────


def test_the_companies_of_the_token_are_listed():
    """``current/Me`` dice in quale si lavora, e da quella si chiedono le altre."""
    listing = [{"Code": 123456, "CustomerName": "Voorbeeld BV", "Description": "Voorbeeld"},
               {"Code": 654321, "CustomerName": "Tweede BV", "Description": None}]
    wire = ScriptedWire(routes={"GET /api/v1/current/Me": listed({"CurrentDivision": 777}),
                                "GET /api/v1/777/system/Divisions": listed(*listing)})
    transport = transport_for_provider("exact", wire=wire, environment="production", api_key="gettone", company_id="0")
    assert run(transport.divisions()) == {"123456": "Voorbeeld", "654321": "Tweede BV"}
    assert str(wire.seen[0].url) == f"{HOST}/api/v1/current/Me?$select=CurrentDivision"


def test_the_access_is_checked_on_the_company():
    transport, wire = exact()
    assert run(transport.check_access()) is True and wire.calls == [DIVISIONS]
    transport, _wire = exact({DIVISIONS: []})
    with pytest.raises(ProviderConfigError, match="company_id"):
        run(transport.check_access())


@pytest.mark.parametrize(("company_id", "extra", "named"), [
    ("Voorbeeld", {}, "company_id"), ("12/34", {}, "company_id"), ("123456", {"send_via": "post"}, "send_via"),
    ("123456", {"vat_codes": ["2"]}, "vat_codes")])
def test_a_setting_that_cannot_work_stops_at_the_start(company_id, extra, named):
    with pytest.raises(ProviderConfigError, match=named):
        transport_for_provider("exact", wire=ScriptedWire(), environment="production", api_key="gettone",
                               company_id=company_id, extra=extra)


@pytest.mark.parametrize("wrong", ["", "x' or true", "a/b", "٤"])
def test_an_identifier_of_something_else_never_becomes_a_question(wrong):
    transport, wire = exact()
    for call in (transport.fetch_status, transport.discard, transport.written_file):
        with pytest.raises(ProviderError):
            run(call(wrong))
    assert wire.seen == []
