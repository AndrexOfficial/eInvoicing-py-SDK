"""I codici che la fattura prende dall'azienda di Exact Online: registro, IVA, articoli, unità, cliente.

Fonte: https://start.exactonline.nl/docs/HlpRestAPIResources.aspx, letta il 2026-12-26 (``FinancialJournals``,
``VATVATCodes``, ``LogisticsItems``, ``LogisticsUnits``, ``CashflowPaymentConditions``, ``CRMAccounts``). La regola è
una: dove andrebbe bene più d'una voce, o nessuna, sceglie chi chiama.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from test_adapter_exact import (
    ADVICE,
    API,
    BANK,
    BOOK,
    BOOKS,
    BUYER,
    CARD,
    CUSTOMER,
    CUSTOMERS,
    HOST,
    HOURS,
    ITEMS,
    JOURNALS,
    NEW_CUSTOMER,
    RATE,
    READS,
    SALES,
    SOLD,
    UNITS,
    VAT_CODES,
    asked,
    bill,
    exact,
    listed,
    questions,
    refused,
    run,
    sent,
)

from einvoice import Address, DocumentType, Party, Payment
from einvoice.enums import PaymentMeans, VatNature
from einvoice.errors import ProviderConfigError, ProviderError, ProviderUnreachable
from wire_tools import lost, ok

CONDITIONS = f"GET {API}/cashflow/PaymentConditions"


def _lines(body: dict[str, Any], field: str) -> list[Any]:
    return [line[field] for line in body["SalesInvoiceLines"]]


# ── il registro e la condizione di pagamento ───────────────────────────────


def test_two_sales_journals_are_never_guessed():
    changed = {JOURNALS: [SALES, {**SALES, "Code": "71", "Description": "Webshop"}, BANK]}
    told = refused(ProviderConfigError, changed)
    assert "extra['journal']" in told and "70 = Verkoopboek; 71 = Webshop" in told and "Bank" not in told
    assert asked(changed, journal="71")["Journal"] == "71"
    assert "non si trova" in refused(ProviderConfigError, changed, journal="20")


@pytest.mark.parametrize("closed", [{"IsBlocked": True}, {"Type": 22}, {"Currency": "USD"}])
def test_a_journal_that_cannot_take_the_invoice_is_told(closed):
    assert "registro" in refused(ProviderConfigError, {JOURNALS: [{**SALES, **closed}]})


def test_a_currency_needs_a_journal_that_takes_it():
    over = {"currency": "USD"}
    assert "USD" in refused(ProviderConfigError, over=over)
    assert asked({JOURNALS: [{**SALES, "AllowVariableCurrency": True}]}, over)["Currency"] == "USD"


def test_credit_notes_may_have_a_journal_of_their_own():
    """``Type`` 21, «Return invoice»."""
    changed = {JOURNALS: [SALES, {**SALES, "Code": "75", "Type": 21}]}
    options = {"journal": "70", "credit_journal": "75"}
    assert asked(changed, {"document_type": DocumentType.CREDIT_NOTE}, **options)["Journal"] == "75"
    assert asked(changed, **options)["Journal"] == "70"


def test_the_payment_condition_is_asked_only_when_the_invoice_says_how_it_is_paid():
    def paid(means: PaymentMeans) -> dict[str, Any]:
        return {"payments": [Payment(means=means, due_date=date(2026, 12, 31))]}

    changed = {CONDITIONS: [{"Code": "30", "Description": "30 dagen"}, {"Code": "CC", "Description": "Creditcard"}]}
    told = refused(ProviderConfigError, changed, paid(PaymentMeans.CARD))
    assert "payment_conditions" in told and "'MP08': codice" in told and "30 = 30 dagen; CC = Creditcard" in told
    assert asked(changed, paid(PaymentMeans.CARD), payment_conditions={"MP08": "CC"})["PaymentCondition"] == "CC"
    assert "PaymentCondition" not in asked(changed, paid(PaymentMeans.BANK_TRANSFER))
    assert asked(changed, paid(PaymentMeans.BANK_TRANSFER),
                 payment_conditions={"MP05": "30"})["PaymentCondition"] == "30"


# ── i codici IVA ───────────────────────────────────────────────────────────

#: Al 21% anche loro, e nessuno è quello di una vendita normale con prezzi senza IVA.
OTHERS = [{**RATE, "Code": code, **changed} for code, changed in {
    "3": {"Type": "I"}, "4": {"IsBlocked": True}, "5": {"VATTransactionType": "P"}, "6": {"VatMargin": 1},
    "7": {"OssCountry": "DE"}, "8": {"Charged": True}}.items()]
NOUGHT = [{**RATE, "Code": code, "Description": told, "Percentage": 0, "Type": kind} for code, told, kind in (
    ("0", "Vrijgesteld", "N"), ("9", "Export", "B"))]


def test_a_rate_has_one_ordinary_code():
    rates = [*OTHERS, *READS[VAT_CODES], *NOUGHT]
    assert _lines(asked({VAT_CODES: rates}), "VATCode") == ["2", "1"]


def test_two_codes_with_the_same_rate_are_never_guessed():
    changed = {VAT_CODES: [*READS[VAT_CODES], {**RATE, "Code": "2A", "Description": "Btw 21% webshop"}, *OTHERS]}
    told = refused(ProviderConfigError, changed)
    assert "extra['vat_codes'] = {'21': codice}" in told and "2A = Btw 21% webshop" in told and "3 = " not in told
    assert _lines(asked(changed, vat_codes={"21": "2A"}), "VATCode") == ["2A", "1"]


@pytest.mark.parametrize("wrong", ["1", "3", "4", "5", "0", "99"])
def test_a_code_that_would_change_the_vat_is_refused(wrong):
    """Un'altra aliquota, prezzi che contengono l'IVA, un codice bloccato, uno degli acquisti, uno a zero."""
    rates = [*OTHERS, *READS[VAT_CODES], *NOUGHT]
    assert "non si trova" in refused(ProviderConfigError, {VAT_CODES: rates}, vat_codes={"21": wrong})


@pytest.mark.parametrize("special", ["6", "7"])
def test_a_special_scheme_is_used_when_the_caller_says_so(special):
    rates = [*OTHERS, *READS[VAT_CODES]]
    assert _lines(asked({VAT_CODES: rates}, vat_codes={"21": special}), "VATCode") == [special, "1"]


def _at_zero(nature: VatNature | None) -> dict[str, Any]:
    return {"lines": [replace(HOURS, vat_rate=Decimal(0), nature=nature, exemption_reason="Artikel 11")]}


def test_a_zero_rate_is_never_guessed():
    """Anche se il codice a zero è uno solo: un'esportazione e un'esenzione vanno in due righe della dichiarazione."""
    changed = {VAT_CODES: [*READS[VAT_CODES], NOUGHT[0]]}
    told = refused(ProviderConfigError, changed, _at_zero(VatNature.EXEMPT))
    assert "'N4': codice" in told and "0 = Vrijgesteld" in told and "Btw 21%" not in told


@pytest.mark.parametrize("key", ["N4", "E", "0"])
def test_a_zero_rate_is_told_by_nature_by_category_or_by_rate(key):
    changed = {VAT_CODES: [*READS[VAT_CODES], *NOUGHT, *OTHERS]}
    body = asked(changed, _at_zero(VatNature.EXEMPT), vat_codes={key: "0"})
    assert (_lines(body, "VATCode"), _lines(body, "VATAmountFC")) == (["0"], [0])
    assert _lines(body, "Description") == ["Advies (Artikel 11)"]
    # L'inversione contabile ha un'aliquota, e non la espone.
    assert _lines(asked(changed, _at_zero(VatNature.REVERSE_CHARGE), vat_codes={"AE": "8"}), "VATCode") == ["8"]
    assert "non si trova" in refused(ProviderConfigError, changed, _at_zero(VatNature.EXEMPT), vat_codes={key: "2"})


def test_codes_are_compared_without_spaces_and_sent_as_they_are():
    changed = {VAT_CODES: [{**one, "Code": f"{one['Code']}  "} for one in READS[VAT_CODES]]}
    assert _lines(asked(changed, vat_codes={"21": "2"}), "VATCode") == ["2  ", "1  "]


# ── gli articoli ───────────────────────────────────────────────────────────

FREE = replace(BOOKS, article_code=None)


def test_a_line_without_a_code_takes_the_only_thing_the_company_sells():
    transport, wire = exact({ITEMS: [SOLD]})
    run(transport.transmit(*bill(lines=[FREE, FREE])))
    assert _lines(sent(wire), "Item") == [BOOK] * 2
    assert questions(wire, ITEMS) == ["IsSalesItem eq true"]          # una volta per tutte le righe
    assert "ogni riga ne vuole uno" in refused(ProviderConfigError, over={"lines": [FREE]})      # ne vende due


def test_the_article_of_free_lines_is_told_by_code_by_identifier_or_by_unit():
    hours = replace(HOURS, article_code=None)
    assert _lines(asked(over={"lines": [FREE]}, item="boek"), "Item") == [BOOK]
    assert _lines(asked(over={"lines": [FREE]}, item=BOOK.upper()), "Item") == [BOOK]
    table = {"C62": "BOEK", "HUR": "ADVIES"}
    assert _lines(asked(over={"lines": [FREE, hours, FREE]}, item=table), "Item") == [BOOK, ADVICE, BOOK]
    assert "la riga 2 è in HUR" in refused(ProviderConfigError, over={"lines": [FREE, hours]}, item={"C62": "BOEK"})
    assert "in Exact non c'è" in refused(ProviderConfigError, over={"lines": [FREE]}, item="ALTRO")


def test_a_code_exact_does_not_know_becomes_a_free_line():
    """Il codice di chi vende resta scritto nella descrizione."""
    body = asked(over={"lines": [replace(BOOKS, article_code="ART-1")]}, item="BOEK")
    assert (_lines(body, "Item"), _lines(body, "Description")) == ([BOOK], ["Handleiding (ART-1)"])


def test_a_code_may_have_another_name_in_exact():
    line = replace(BOOKS, article_code="ART-1")
    assert _lines(asked(over={"lines": [line]}, item_codes={"ART-1": "BOEK"}), "Item") == [BOOK]
    told = refused(ProviderConfigError, over={"lines": [line]}, item="BOEK", item_codes={"ART-1": "NIENTE"})
    assert "item_codes" in told and "ART-1" not in told


def test_the_code_of_somebody_else_is_not_the_code_of_the_article():
    """Un EAN è del fabbricante: si scrive, e non si cerca."""
    transport, wire = exact({ITEMS: [SOLD]})
    run(transport.transmit(*bill(lines=[replace(BOOKS, article_code="8712345678906", article_code_type="EAN")])))
    assert questions(wire, ITEMS) == ["IsSalesItem eq true"]


@pytest.mark.parametrize(("article", "quantity", "named"), [
    ({"IsSalesItem": False}, "3", "non è in vendita"), ({}, "1.5", "quantità intere")])
def test_an_article_that_is_not_sold_so_is_told(article, quantity, named):
    line = replace(BOOKS, quantity=Decimal(quantity))
    assert named in refused(ProviderConfigError, {ITEMS: [{**SOLD, **article}]}, {"lines": [line]})


def test_many_articles_are_asked_in_several_questions():
    """Il filtro sta nell'indirizzo, che non può crescere senza fine."""
    codes = [f"A{place}" for place in range(45)]
    transport, wire = exact({ITEMS: [{**SOLD, "Code": code} for code in codes]})
    run(transport.transmit(*bill(lines=[replace(BOOKS, article_code=code) for code in codes])))
    assert [question.count("Code eq") for question in questions(wire, ITEMS)] == [20, 20, 5]


def test_an_article_added_after_an_error_is_seen():
    """Gli elenchi si ricordano, ma non dopo un errore."""
    transport, wire = exact({VAT_CODES: [RATE]})
    with pytest.raises(ProviderConfigError):
        run(transport.transmit(*bill()))
    wire.routes[VAT_CODES] = listed(*READS[VAT_CODES])
    assert run(transport.transmit(*bill())).status == "submitted"


# ── le unità di misura ─────────────────────────────────────────────────────


def test_a_quantity_in_another_unit_would_be_another_quantity():
    """``Quantity``: «The number of items sold in default units». Dieci giorni non sono dieci ore."""
    days = {"lines": [replace(HOURS, unit_of_measure="DAY")]}
    told = refused(ProviderConfigError, over=days)
    assert "la riga 1 è in DAY" in told and "in Exact è in uur" in told and "extra['unit_codes']" in told
    assert _lines(asked(over=days, unit_codes={"DAY": "uur"}), "Quantity") == [10]


@pytest.mark.parametrize(("unit", "article"), [
    (None, "st"), ("C62", "stuk"), ("H87", "pcs"), ("KGM", "kg"), ("kg", "KG"), ("MTR", "m"), ("doos", "Doos")])
def test_the_same_unit_may_be_written_in_two_ways(unit, article):
    body = asked({ITEMS: [{**SOLD, "Unit": article}]}, {"lines": [replace(BOOKS, unit_of_measure=unit)]})
    assert _lines(body, "Quantity") == [3]


@pytest.mark.parametrize(("unit", "article"), [("KGM", "st"), (None, "kg"), ("doos", "st"), ("KGM", "g")])
def test_two_units_are_not_mixed_up(unit, article):
    line = replace(BOOKS, unit_of_measure=unit)
    assert "la quantità sarebbe un'altra" in refused(
        ProviderConfigError, {ITEMS: [{**SOLD, "Unit": article}]}, {"lines": [line]})


def test_a_time_unit_of_the_company_is_read_from_its_list():
    """Il codice lo sceglie l'azienda: ``TimeUnit`` dice quale tempo è."""
    article = {**SOLD, "Code": "ADVIES", "Unit": "u1", "UnitType": "T"}
    changed = {ITEMS: [article], UNITS: [{"Code": "u1", "TimeUnit": "hh"}]}
    assert _lines(asked(changed, {"lines": [HOURS]}), "Quantity") == [10]
    for time in ("dd", None):
        assert "la quantità" in refused(
            ProviderConfigError, {**changed, UNITS: [{"Code": "u1", "TimeUnit": time}]}, {"lines": [HOURS]})
    # Un'unità di tempo che non si sa quale sia non va bene nemmeno per i pezzi.
    assert "la quantità" in refused(ProviderConfigError, {ITEMS: [article], UNITS: []}, {
        "lines": [replace(HOURS, unit_of_measure=None)]})


# ── il cliente ─────────────────────────────────────────────────────────────


def _found(*cards: dict[str, Any]) -> dict[str, Any]:
    return {CUSTOMERS: list(cards), NEW_CUSTOMER: ok({"d": {**CARD, "ID": BOOK}}, 201)}


@pytest.mark.parametrize("card", [
    {"VATNumber": "123456782B90", "Name": "Hoekje", "Postcode": "1011 AA"},
    {"VATNumber": "NL 1234.56.782.B90", "Name": "Hoekje"},
    {"VATNumber": None}, {"VATNumber": None, "Postcode": None}])
def test_a_customer_is_known_by_its_numbers_or_by_name_and_place(card):
    """Senza CAP decide l'email."""
    assert asked(_found({**CARD, **card}), send_via="none")["OrderedBy"] == CUSTOMER


@pytest.mark.parametrize("card", [
    {"VATNumber": None, "Postcode": "1011 AA"}, {"VATNumber": None, "Postcode": None, "Email": "altra@hoekje.example"},
    {"VATNumber": None, "Name": "Boekhandel"}])
def test_a_namesake_is_not_the_customer(card):
    assert asked(_found({**CARD, **card}), send_via="none")["OrderedBy"] == BOOK


def test_the_number_of_the_register_comes_after_the_vat_number():
    """Due imprese possono avere lo stesso nome: il numero di registro è di una sola."""
    other = {**CARD, "ID": BOOK, "VATNumber": None, "ChamberOfCommerce": "30123456"}
    buyer = replace(BUYER, registration_number="30123456")
    transport, wire = exact({CUSTOMERS: [other, {**CARD, "VATNumber": None}]})
    run(transport.transmit(*bill(buyer=buyer)))
    assert sent(wire)["InvoiceTo"] == BOOK and "ChamberOfCommerce eq '30123456'" in questions(wire, CUSTOMERS)[0]


@pytest.mark.parametrize(("cards", "named"), [
    ([CARD, {**CARD, "ID": BOOK}], "2 clienti"), ([{**CARD, "Blocked": True}], "bloccata"),
    ([{**CARD, "Status": "P"}], "non è quella di un cliente")])
def test_a_doubtful_customer_is_never_guessed(cards, named):
    told = refused(ProviderConfigError, _found(*cards))
    assert named in told and "account_codes" in told and "Hoekje" not in told


def test_two_offices_with_one_vat_number_are_told_apart_by_the_postcode():
    assert asked(_found({**CARD, "ID": BOOK, "Postcode": "1011 AA"}, CARD))["OrderedBy"] == CUSTOMER


@pytest.mark.parametrize("key", ["NL123456782B90", "info@hoekje.example", "Boekhandel 't Hoekje"])
@pytest.mark.parametrize(("chosen", "question"), [
    ("40", "Code eq '                40'"), (CUSTOMER.upper(), f"ID eq guid'{CUSTOMER}'")])
def test_a_customer_told_by_the_caller_is_not_searched(key, chosen, question):
    """``Code``: «fixed length numeric string with leading spaces, length 18»."""
    transport, wire = exact(account_codes={key: chosen})
    run(transport.transmit(*bill()))
    assert questions(wire, CUSTOMERS) == [question] and sent(wire)["OrderedBy"] == CUSTOMER
    assert "account_codes" in refused(ProviderConfigError, _found(), account_codes={key: chosen})


def test_a_new_customer_has_what_the_invoice_says():
    """``Status`` C è «Customer», ``InvoicingMethod`` 32 «Send via Peppol»."""
    buyer = replace(BUYER, registration_number="30123456", phone="+31301234567")
    transport, wire = exact(_found(), account_fields={"Language": "NL", "Name": "altro"})
    run(transport.transmit(*bill(buyer=buyer)))
    assert sent(wire, NEW_CUSTOMER) == {
        "Name": "Boekhandel 't Hoekje", "Status": "C", "AddressLine1": "Marktplein 7", "Postcode": "3511 AB",
        "City": "Utrecht", "Country": "NL", "Email": "info@hoekje.example", "Phone": "+31301234567",
        "VATNumber": "NL123456782B90", "ChamberOfCommerce": "30123456", "InvoicingMethod": 32, "Language": "NL"}
    assert sent(wire)["OrderedBy"] == sent(wire)["InvoiceTo"] == BOOK


def test_customers_are_not_created_when_the_caller_says_so():
    assert "non se ne devono creare" in refused(ProviderConfigError, _found(), create_accounts=False)


@pytest.mark.parametrize(("answer", "error", "told"), [
    (lost(), ProviderUnreachable, None), (ok({"d": {}}, 201), ProviderError, "l'identificativo del cliente creato")])
def test_a_customer_whose_creation_is_in_doubt_stops_the_invoice(answer, error, told):
    """La prossima volta si trova, e non ne nasce un secondo."""
    transport, wire = exact({**_found(), NEW_CUSTOMER: answer})
    with pytest.raises(error, match=told):
        run(transport.transmit(*bill()))
    assert wire.calls[-1] == NEW_CUSTOMER and wire.calls.count(NEW_CUSTOMER) == 1


def test_what_the_card_says_otherwise_is_told():
    """Sulla fattura va ciò che c'è in Exact."""
    transport, _wire = exact(_found({**CARD, "Name": "Hoekje BV", "City": None}))
    message = run(transport.transmit(*bill(buyer=replace(BUYER, contact_name="Mevr. Jansen")))).message
    assert "lì è diverso: il nome, la città, il referente." in message and "Jansen" not in message


# ── se la fattura gli arriva ───────────────────────────────────────────────

PERSON = Party(name="Anna Visser", country_code="NL", address=BUYER.address)
ENDPOINT = replace(BUYER, vat_number=None, endpoint_scheme="0106", endpoint_id="30123456")


def test_a_customer_peppol_cannot_reach_stops_before_the_invoice():
    """Registrata non si riapre: si guarda prima."""
    bare = {**CARD, "Name": "Anna Visser", "VATNumber": None}
    for cards in ([bare], []):
        assert "per Peppol il cliente vuole" in refused(ProviderConfigError, _found(*cards), {"buyer": PERSON})
    assert asked(_found(bare), {"buyer": PERSON}, send_via="none")["OrderedBy"] == CUSTOMER


def test_who_receives_by_email_needs_an_address():
    assert "email" in refused(ProviderConfigError, _found({**CARD, "Email": None}), send_via="email")
    transport, wire = exact(_found(), send_via="email")
    run(transport.transmit(*bill()))
    assert sent(wire, NEW_CUSTOMER)["InvoicingMethod"] == 2


@pytest.mark.parametrize("card", [
    {"PeppolIdentifier": "30123456"}, {"PeppolIdentifier": "0106:30123456"}, {"ChamberOfCommerce": "30123456"}])
def test_the_peppol_address_of_the_card_is_the_one_of_the_invoice(card):
    assert asked(_found({**CARD, "VATNumber": None, **card}), {"buyer": ENDPOINT})["OrderedBy"] == CUSTOMER


@pytest.mark.parametrize("card", [
    {"PeppolIdentifier": "87654321", "ChamberOfCommerce": "30123456"}, {"ChamberOfCommerce": "87654321"},
    {"VATNumber": "NL123456782B90"}])
def test_an_invoice_does_not_go_to_another_peppol_address(card):
    told = refused(ProviderConfigError, _found({**CARD, "VATNumber": None, **card}), {"buyer": ENDPOINT})
    assert "andrebbe a un altro" in told and "30123456" not in told


def test_a_new_customer_with_an_address_the_page_does_not_explain_is_made_by_hand():
    """``PeppolIdentifierType`` è un numero, e quale sia di quale schema non è scritto."""
    buyer = replace(BUYER, endpoint_scheme="0204", endpoint_id="991-12345-67")
    assert "va creato a mano" in refused(ProviderConfigError, _found(), {"buyer": buyer})


def test_an_italian_customer_is_told_what_the_card_cannot_hold():
    buyer = Party(name="Libreria Verdi", tax_code="VRDGPP80A01F205X", country_code="IT",
                  address=Address("Via Roma 1", "20121", "Milano", "MI"))
    transport, wire = exact({**_found(), NEW_CUSTOMER: ok({"d": CARD}, 201)}, send_via="none")
    message = run(transport.transmit(*bill(buyer=buyer))).message
    assert sent(wire, NEW_CUSTOMER)["Country"] == "IT" and "il codice fiscale" in message and "VRDGPP" not in message


# ── le pagine di un elenco ─────────────────────────────────────────────────


def _paged(following: str) -> Any:
    first, second = READS[VAT_CODES]
    return lambda request: listed(second) if "$skiptoken" in request.url.params else listed(first, following=following)


def test_every_page_of_a_list_is_read_from_the_same_host():
    """«__next» è un indirizzo intero: se ne prende il percorso, e il token non va altrove."""
    path = f"{API}/vat/VATCodes?$select=Code&$skiptoken=guid'x'"
    for host in (HOST, "https://altrove.example"):
        transport, wire = exact({VAT_CODES: _paged(host + path)})
        assert run(transport.transmit(*bill())).status == "submitted"
        assert wire.calls.count(VAT_CODES) == 2 and {request.url.host for request in wire.seen} == {"start.exactonline.nl"}


@pytest.mark.parametrize("following", ["https://altrove.example/elenco", "http://[", "?$skiptoken=2"])
def test_a_page_that_cannot_be_asked_is_not_the_end_of_the_list(following):
    transport, wire = exact({VAT_CODES: _paged(following)})
    with pytest.raises(ProviderError, match="fino in fondo"):
        run(transport.transmit(*bill()))
    assert wire.calls.count(VAT_CODES) == 1


@pytest.mark.parametrize("answer", [ok({}), ok({"d": {}}), ok({"d": None}), ok({"error": "x"})])
@pytest.mark.parametrize("path", [JOURNALS, CUSTOMERS, ITEMS])
def test_an_answer_that_is_not_a_list_is_never_an_empty_one(path, answer):
    """Presa per «non c'è niente» farebbe creare un secondo cliente, o una seconda fattura."""
    transport, wire = exact({path: answer})
    with pytest.raises(ProviderError, match="non porta l'elenco"):
        run(transport.transmit(*bill()))
    assert wire.calls[-1] == path
