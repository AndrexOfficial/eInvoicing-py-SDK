"""bexio crea la bozza campo per campo, la confronta e la emette: contro la sua pagina pubblica.

https://docs.bexio.com/, letta il 2026-12-26. La fattura è quella dell'esempio di «Create invoice»: cinque chili
di mele a 3.56, IVA 7.70, totale 19.15 con −0.02 di arrotondamento. Le altre risposte sono gli esempi della pagina.
Ciò che succede dopo la bozza (errori, risposte perse, stato, email) è in ``test_adapter_bexio_after.py``.
"""
from __future__ import annotations

import asyncio
import base64
from dataclasses import replace
from datetime import date
from decimal import Decimal
from typing import Any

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
from einvoice.enums import PaymentMeans, VatExigibility
from einvoice.errors import ProviderConfigError, ValidationError
from einvoice.formats.base import RenderedDocument
from einvoice.models import BankAccount
from einvoice.transport import transport_for_provider
from einvoice.transport.adapters.bexio import BexioTransport
from wire_tools import ScriptedWire, ok

HOST = "https://api.bexio.com"
CREATE, ISSUE, WRITTEN = "POST /2.0/kb_invoice", "POST /2.0/kb_invoice/4/issue", "GET /2.0/kb_invoice/4/pdf"
PDF = b"%PDF-1.4 fattura"
SELLER = Party(name="bexio AG", vat_number="CHE-322.646.985 MWST", country_code="CH",
               address=Address("Alte Jonastrasse 24", "8640", "Rapperswil", country="CH"))
BUYER = Party(name="Example Company", country_code="CH", email="contact@example.org",
              address=Address("Smith Street 77", "8004", "Zurich", country="CH"))
APPLES = LineItem("Apples", Decimal(5), Decimal("3.56"), Decimal("7.7"), unit_of_measure="KGM")
#: «Create invoice», 201: la bozza appena salvata. Lo stato 7 è «Draft».
DRAFT = {
    "id": 4, "document_nr": "RE-00001", "title": None, "contact_id": 14, "contact_sub_id": None, "user_id": 1,
    "logopaper_id": 1, "language_id": 1, "bank_account_id": 1, "currency_id": 1, "payment_type_id": 1,
    "total_gross": "17.800000", "total_net": "17.800000", "total_taxes": "1.3706",
    "total_received_payments": "0.000000", "total_credit_vouchers": "0.000000",
    "total_remaining_payments": "19.150000", "total": "19.150000", "total_rounding_difference": -0.02,
    "mwst_type": 1, "mwst_is_net": True, "is_valid_from": "2019-06-24", "is_valid_to": "2019-07-24",
    "kb_item_status_id": 7, "api_reference": "RE-00001 2019-06-24",
    "taxs": [{"percentage": "7.70", "value": "1.3706"}], "network_link": ""}
SETTINGS = {
    "id": 1, "text": "Quote", "kb_item_class": "KbOffer", "enumeration_format": "AN-%nummer%",
    "use_automatic_enumeration": True, "use_yearly_enumeration": False, "next_nr": 1, "nr_min_length": 5,
    "default_time_period_in_days": 14, "default_logopaper_id": 1, "default_language_id": 1,
    "default_client_bank_account_new_id": 1, "default_currency_id": 1, "default_mwst_type": 0,
    "default_mwst_is_net": True, "default_payment_type_id": 1}
TAX = {"id": 1, "uuid": "8078b1f3-f85b-4adf-aaa8-c3eeea964927", "name": "lib.model.tax.ch.sales_7_7.name",
       "code": "UN77", "digit": "302", "type": "sales_tax", "account_id": 98, "value": 7.7, "is_active": True,
       "display_name": "ZOLLM  - Import Mat/SV 100.00%"}
CONTACT = {"id": 14, "nr": None, "contact_type_id": 1, "name_1": "Example Company", "name_2": None,
           "street_name": "Smith Street", "house_number": "77", "postcode": "8004", "city": "Zurich", "country_id": 1,
           "mail": "contact@example.org", "user_id": 1, "owner_id": 1}
BANK = {"id": 4, "name": "UBS", "owner": "Metzgerei Schneider", "iban_nr": "CH560025025010367101Y", "currency_id": 1,
        "invoice_mode": "qr_invoice", "qr_invoice_iban": "CH4431999123000889012", "type": "bank"}
READS: dict[str, Any] = {
    "GET /2.0/company_profile": [{"id": 1, "name": "bexio AG", "ust_id_nr": "CHE-322.646.985",
                                  "mwst_nr": "CHE-322.646.985 MWST"}],
    "GET /3.0/currencies": [{"id": 1, "name": "CHF", "round_factor": 0.05}],
    "GET /3.0/taxes": [TAX], "GET /2.0/unit": [{"id": 1, "name": "h"}, {"id": 2, "name": "kg"}],
    "GET /3.0/banking/accounts": [BANK], "GET /2.0/payment_type": [{"id": 1, "name": "Cash"}],
    "GET /2.0/language": [{"id": 1, "name": "German", "iso_639_1": "de"}],
    "GET /2.0/country": [{"id": 1, "name": "Kiribati", "name_short": "KI", "iso3166_alpha2": "KI",
                          "iso_3166_alpha2": "KI"},
                         {"id": 2, "name": "Switzerland", "name_short": "CH", "iso_3166_alpha2": "CH"}],
    "GET /3.0/users/me": {"id": 1, "salutation_type": "male", "firstname": "Rudolph", "lastname": "Smith",
                          "email": "rudolph.smith@example.com"},
    "POST /2.0/contact/search": [CONTACT]}


def settings(**changed: Any) -> list[dict[str, Any]]:
    """Le offerte della pagina, e le fatture con gli stessi campi: numerazione automatica spenta."""
    return [SETTINGS, {**SETTINGS, "id": 3, "text": "Invoice", "kb_item_class": "KbInvoice",
                       "enumeration_format": "RE-%nummer%", "use_automatic_enumeration": False, **changed}]


def account(**changed: Any) -> dict[str, Any]:
    """Le risposte dell'account, una per percorso. ``changed`` ne sostituisce qualcuna."""
    written = {"name": "document-00005.pdf", "size": len(PDF), "mime": "application/pdf",
               "content": base64.b64encode(PDF).decode()}
    answers = {**READS, "GET /2.0/kb_item_setting": settings(), CREATE: ok(DRAFT, 201), ISSUE: {"success": True},
               WRITTEN: written, **changed}
    return {path: answer if callable(answer) or hasattr(answer, "status_code") else ok(answer)
            for path, answer in answers.items()}


def bill(**over: Any) -> tuple[RenderedDocument, Invoice]:
    """La fattura della pagina, e il file che chi chiama ha già scritto."""
    invoice = Invoice(**{
        "number": "RE-00001", "date": date(2019, 6, 24), "seller": SELLER, "buyer": BUYER, "lines": [APPLES],
        "currency": "CHF", "payments": [Payment(due_date=date(2019, 7, 24))], "rounding": Decimal("-0.02"), **over})
    content = get_renderer("ubl").render(replace(invoice, document_type=DocumentType.INVOICE))
    return content, invoice


def bexio(changed: dict[str, Any] | None = None, *, environment: str = "production",
          **extra: Any) -> tuple[BexioTransport, ScriptedWire]:
    wire = ScriptedWire(routes=account(**(changed or {})))
    declared = {"confirm_test_credentials": True} if environment == "sandbox" else {}
    return transport_for_provider("bexio", wire=wire, environment=environment, api_key="gettone", extra=extra,
                                  **declared), wire


def run(work: Any) -> Any:
    return asyncio.run(work)


def created(wire: ScriptedWire) -> dict[str, Any]:
    """Il corpo della richiesta che crea la bozza."""
    return wire.body(wire.calls.index(CREATE))


def asked(changed: dict[str, Any] | None = None, over: dict[str, Any] | None = None, **extra: Any) -> dict[str, Any]:
    """Ciò che parte per una fattura che, per il resto, è quella della pagina: il totale non si confronta."""
    transport, wire = bexio(changed, **extra)
    run(transport.transmit(*bill(**(over or {}))))
    return created(wire)


def refused(kind: type[Exception], changed: dict[str, Any] | None = None, over: dict[str, Any] | None = None,
            **extra: Any) -> str:
    """Il messaggio di una fattura che si ferma prima di nascere."""
    transport, wire = bexio(changed, **extra)
    with pytest.raises(kind) as stopped:
        run(transport.transmit(*bill(**(over or {}))))
    assert CREATE not in wire.calls and "POST /2.0/contact" not in wire.calls
    return str(stopped.value)


# ── l'invio ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("environment", ["production", "sandbox"])
def test_the_invoice_of_the_page_is_created_compared_and_issued(environment):
    transport, wire = bexio(environment=environment)
    result = run(transport.transmit(*bill()))
    request = wire.seen[wire.calls.index(CREATE)]
    assert str(request.url) == f"{HOST}/2.0/kb_invoice"
    assert (request.headers["authorization"], request.headers["accept"], request.headers["content-type"]) == (
        "Bearer gettone", "application/json", "application/json")
    assert created(wire) == {
        "document_nr": "RE-00001", "contact_id": 14, "user_id": 1, "logopaper_id": 1, "language_id": 1,
        "bank_account_id": 1, "currency_id": 1, "payment_type_id": 1, "mwst_type": 1, "mwst_is_net": True,
        "is_valid_from": "2019-06-24", "is_valid_to": "2019-07-24", "api_reference": "RE-00001 2019-06-24",
        "contact_address_manual": "Example Company\nSmith Street 77\n8004 Zurich",
        "positions": [{"type": "KbPositionCustom", "amount": "5", "text": "Apples", "unit_price": "3.56",
                       "unit_id": 2, "tax_id": 1}]}
    assert wire.calls[-2:] == [ISSUE, WRITTEN] and wire.seen[-2].content == b"" and wire.calls.count(CREATE) == 1
    assert (result.status, result.provider_id, result.resumable) == ("submitted", "4", False)
    assert result.transmitted == PDF and "il documento da conservare" in result.message


def test_the_customer_is_looked_for_last_because_it_may_be_created():
    transport, wire = bexio()
    run(transport.transmit(*bill()))
    assert wire.calls[-4:] == ["POST /2.0/contact/search", CREATE, ISSUE, WRITTEN]
    assert wire.calls[0] == "GET /2.0/company_profile"
    taxes = next(request for request in wire.seen if request.url.path == "/3.0/taxes")
    assert dict(taxes.url.params) == {"types": "sales_tax", "scope": "active"}


def test_the_lists_of_the_account_are_read_once_and_the_number_every_time():
    transport, wire = bexio()
    for _again in range(2):
        run(transport.transmit(*bill()))
    assert wire.calls.count("GET /3.0/taxes") == 1 and wire.calls.count("GET /2.0/kb_item_setting") == 2


def test_the_invoice_of_another_company_does_not_leave_in_the_name_of_this_one():
    told = refused(ValidationError, over={"seller": replace(SELLER, vat_number="CHE-116.281.710 MWST")})
    assert "non è l'azienda di questo account" in told and "116" not in told


def test_options_add_fields_and_never_change_the_invoice():
    body = asked(position_fields={"account_id": 98, "text": "altro"}, extra_fields={
        "template_slug": "581a8010821e01426b8b456b", "bank_account_id": 7, "document_nr": "RE-9", "mwst_type": 0})
    assert body["positions"][0] == {"account_id": 98, "type": "KbPositionCustom", "amount": "5", "text": "Apples",
                                    "unit_price": "3.56", "unit_id": 2, "tax_id": 1}
    assert (body["template_slug"], body["bank_account_id"]) == ("581a8010821e01426b8b456b", 7)
    assert (body["document_nr"], body["mwst_type"]) == ("RE-00001", 1)


# ── il numero e il totale ──────────────────────────────────────────────────


def _automatic(**changed: Any) -> dict[str, Any]:
    return {"GET /2.0/kb_item_setting": settings(use_automatic_enumeration=True, **changed)}


def test_with_automatic_numbers_the_field_is_left_out():
    """«Can not be used if "automatic numbering" is activated in the frontend-settings»."""
    assert "document_nr" not in asked(_automatic())


@pytest.mark.parametrize("following", [2, 42])
def test_a_number_that_is_not_the_next_one_stops_before_the_draft(following):
    told = refused(ValidationError, _automatic(next_nr=following))
    assert "next_number()" in told and "recover" in told and "RE-" not in told


@pytest.mark.parametrize("unread", [{"enumeration_format": "RE-%jahr%-%nummer%"}, {"use_yearly_enumeration": True}])
def test_a_format_the_page_does_not_explain_is_checked_on_the_draft(unread):
    transport, wire = bexio({**_automatic(next_nr=9, **unread), CREATE: ok({**DRAFT, "document_nr": "RE-2019-9"}, 201)})
    result = run(transport.transmit(*bill()))
    assert (result.status, result.raw["differences"]) == ("error", ["il numero"]) and ISSUE not in wire.calls


@pytest.mark.parametrize(("changed", "number"), [
    ({}, "RE-00001"), ({"next_nr": 42}, "RE-00042"), ({"next_nr": 123456}, "RE-123456"),
    ({"enumeration_format": "%nummer%", "nr_min_length": 0}, "1"), ({"use_automatic_enumeration": False}, None),
    ({"enumeration_format": "RE-%jahr%-%nummer%"}, None), ({"use_yearly_enumeration": True}, None)])
def test_the_next_number_is_told(changed, number):
    transport, _wire = bexio({"GET /2.0/kb_item_setting": settings(**{"use_automatic_enumeration": True, **changed})})
    assert run(transport.next_number()) == number


def test_a_total_the_currency_rounds_differently_stops_before_the_draft():
    """«round_factor: 0.05»: senza l'arrotondamento la fattura vale 19.17, e bexio scriverebbe 19.15."""
    told = refused(ValidationError, over={"rounding": None})
    assert "0.05" in told and "Invoice.rounding" in told


def test_a_currency_the_account_does_not_have_is_told():
    assert "EUR" in refused(ProviderConfigError, over={"currency": "EUR"})


# ── le voci dell'account ───────────────────────────────────────────────────


def _taxes(*values: float) -> dict[str, Any]:
    return {"GET /3.0/taxes": [{**TAX, "id": place, "value": value, "display_name": f"Voce {place}"}
                               for place, value in enumerate(values, 1)]}


def test_two_taxes_with_the_same_rate_are_never_guessed():
    told = refused(ProviderConfigError, _taxes(7.7, 7.7))
    assert "tax_ids" in told and "'7.7': numero" in told and "Voce 1 = 1; Voce 2 = 2" in told
    assert asked(_taxes(7.7, 7.7), tax_ids={"7.7": 2})["positions"][0]["tax_id"] == 2


def test_what_was_missing_is_seen_as_soon_as_it_is_added():
    """L'elenco si ricorda, ma non dopo un errore: chi aggiunge l'aliquota in bexio deve poter riprovare."""
    transport, wire = bexio(_taxes(2.5))
    with pytest.raises(ProviderConfigError, match="non si trova"):
        run(transport.transmit(*bill()))
    wire.routes["GET /3.0/taxes"] = ok([TAX])
    assert run(transport.transmit(*bill())).status == "submitted"


def _at_zero(seller: Party = SELLER) -> dict[str, Any]:
    line = replace(APPLES, vat_rate=Decimal(0), exemption_reason="Art. 23 MWSTG")
    return {"lines": [line], "rounding": None, "seller": seller}


def test_an_export_has_a_rate_of_its_own():
    """A zero per l'esportazione è una voce della dichiarazione IVA: non è una fattura senza IVA."""
    body = asked(_taxes(7.7, 0), _at_zero())
    assert (body["mwst_type"], body["positions"][0]["tax_id"]) == (1, 2)
    assert body["positions"][0]["text"] == "Apples (Art. 23 MWSTG)"
    assert "'0': numero" in refused(ProviderConfigError, _taxes(0, 0), _at_zero())
    assert asked(_taxes(0, 0), _at_zero(), tax_ids={"0": 2})["positions"][0]["tax_id"] == 2


def test_who_has_no_vat_number_writes_an_invoice_without_vat():
    """``mwst_type`` 2: «exempt from taxes»."""
    over = _at_zero(replace(SELLER, vat_number=None, tax_code="CHE-322.646.985"))
    body = asked(_taxes(7.7), over)
    assert body["mwst_type"] == 2 and "tax_id" not in body["positions"][0]
    assert asked(_taxes(7.7), over, tax_ids={"0": 9})["positions"][0]["tax_id"] == 9


@pytest.mark.parametrize(("unit", "options", "number"), [
    ("KGM", {}, 2), ("HUR", {}, 1), ("kg", {}, 2), ("MTR", {"unit_ids": {"MTR": 9}}, 9), ("H87", {}, None),
    (None, {}, None)])
def test_a_unit_is_the_one_of_the_account(unit, options, number):
    body = asked(over={"lines": [replace(APPLES, unit_of_measure=unit)]}, **options)
    assert body["positions"][0].get("unit_id") == number


def test_a_unit_the_account_does_not_have_is_told():
    told = refused(ProviderConfigError, over={"lines": [replace(APPLES, unit_of_measure="MTR")]})
    assert "unit_ids" in told and "h = 1; kg = 2" in told


def _paid(means: PaymentMeans, iban: str = "") -> dict[str, Any]:
    owner = BankAccount(iban=iban) if iban else None
    return {"payments": [Payment(means=means, due_date=date(2019, 7, 24), account=owner)]}


def test_the_payment_type_is_the_one_of_the_account():
    cash = {"GET /2.0/payment_type": [{"id": 3, "name": "Cash"}, {"id": 5, "name": "TWINT"}]}
    assert asked(cash, _paid(PaymentMeans.CASH))["payment_type_id"] == 3
    assert asked(cash, _paid(PaymentMeans.CARD), payment_type_ids={"MP08": 5})["payment_type_id"] == 5
    told = refused(ProviderConfigError, cash, _paid(PaymentMeans.CARD))
    assert "payment_type_ids" in told and "TWINT = 5" in told


@pytest.mark.parametrize("iban", ["CH56 0025 0250 1036 7101 Y", "CH4431999123000889012"])
def test_the_bank_account_is_the_one_of_the_iban(iban):
    """Il conto ha due IBAN: quello suo e quello della fattura QR."""
    assert asked(over=_paid(PaymentMeans.BANK_TRANSFER, iban))["bank_account_id"] == 4


def test_an_iban_of_another_account_stops_the_invoice():
    told = refused(ValidationError, over=_paid(PaymentMeans.BANK_TRANSFER, "CH9300762011623852957"))
    assert "non è fra quelli dell'account" in told and "CH93" not in told


# ── il cliente ─────────────────────────────────────────────────────────────


def _found(*contacts: dict[str, Any]) -> dict[str, Any]:
    return {"POST /2.0/contact/search": list(contacts), "POST /2.0/contact": ok({**CONTACT, "id": 15}, 201)}


def test_the_customer_is_searched_by_its_exact_name():
    transport, wire = bexio()
    run(transport.transmit(*bill()))
    assert wire.body(wire.calls.index("POST /2.0/contact/search")) == [
        {"field": "contact_type_id", "value": 1, "criteria": "="},
        {"field": "name_1", "value": "Example Company", "criteria": "="}]


@pytest.mark.parametrize(("contact", "number"), [
    ({}, 14), ({"postcode": "3000"}, 15), ({"postcode": None}, 14), ({"postcode": None, "mail": "altra@example.org"}, 15)])
def test_a_namesake_is_not_the_customer(contact, number):
    """Stesso nome e altro CAP: è un'altra azienda. Senza CAP decide l'email."""
    assert asked(_found({**CONTACT, **contact}))["contact_id"] == number


def test_two_contacts_with_the_same_name_and_postcode_are_never_guessed():
    told = refused(ProviderConfigError, _found(CONTACT, {**CONTACT, "id": 16}))
    assert "2 contatti" in told and "contact_ids" in told and "Example" not in told


@pytest.mark.parametrize("key", ["CHE-116.281.710 MWST", "contact@example.org", "Example Company"])
def test_a_customer_told_by_the_caller_is_not_searched(key):
    transport, wire = bexio(contact_ids={key: 77})
    run(transport.transmit(*bill(buyer=replace(BUYER, vat_number="CHE-116.281.710 MWST"))))
    assert created(wire)["contact_id"] == 77 and "POST /2.0/contact/search" not in wire.calls


def test_a_new_customer_becomes_a_contact():
    """«Create contact»: i quattro campi obbligatori e quelli che la fattura ha."""
    transport, wire = bexio(_found())
    run(transport.transmit(*bill()))
    assert wire.body(wire.calls.index("POST /2.0/contact")) == {
        "contact_type_id": 1, "name_1": "Example Company", "user_id": 1, "owner_id": 1,
        "street_name": "Smith Street 77", "postcode": "8004", "city": "Zurich", "country_id": 2,
        "mail": "contact@example.org"}
    assert created(wire)["contact_id"] == 15


def test_a_person_has_the_last_name_first():
    """«Otherwise, the field is used as the last name of the person»."""
    person = Party(first_name="Anna", last_name="Meyer", country_code="CH", address=BUYER.address)
    transport, wire = bexio(_found())
    run(transport.transmit(*bill(buyer=person)))
    contact = wire.body(wire.calls.index("POST /2.0/contact"))
    assert (contact["contact_type_id"], contact["name_1"], contact["name_2"]) == (2, "Meyer", "Anna")
    assert created(wire)["contact_address_manual"].startswith("Anna Meyer\n")


def test_contacts_are_not_created_when_the_caller_says_so():
    assert "non se ne devono creare" in refused(ProviderConfigError, _found(), create_contacts=False)


# ── ciò che si legge sulla fattura ─────────────────────────────────────────


def test_what_has_no_field_is_read_on_the_invoice():
    line = replace(APPLES, article_code="A-7", period_start=date(2019, 6, 1), period_end=date(2019, 6, 23))
    body = asked(_found(), {
        "lines": [line], "causale": "Lieferung Juni", "payment_terms_note": "30 Tage netto", "buyer_reference": "PO-9",
        "references": [DocumentReference("order", "O-12", date(2019, 5, 2)), DocumentReference("contract", "C-3")],
        "buyer": replace(BUYER, vat_number="DE136695976", country_code="DE", contact_name="Frau Vogel",
                         address=Address("Allee 1", "10115", "Berlin", country="DE"))})
    assert body["header"] == "Lieferung Juni; Bestellung: O-12 (02.05.2019); Vertrag: C-3"
    assert (body["footer"], body["reference"]) == ("30 Tage netto", "PO-9")
    assert body["positions"][0]["text"] == "Apples (01.06.2019 - 23.06.2019; A-7)"
    assert body["contact_address_manual"] == "Example Company\nFrau Vogel\nAllee 1\n10115 Berlin\nDE\nDE136695976"


@pytest.mark.parametrize(("code", "word"), [("fr", "Commande"), ("it", "Ordine"), ("en", "Order"), ("pt", "Order")])
def test_the_words_are_in_the_language_of_the_account(code, word):
    listed = {"GET /2.0/language": [{"id": 1, "name": "x", "iso_639_1": code}]}
    assert asked(listed, {"references": [DocumentReference("order", "O-12")]})["header"] == f"{word}: O-12"


def test_discounts_travel_as_a_percentage_and_as_a_position():
    """«discount (max. 6 decimals)» sulla riga; quello di tutta la fattura è un ``KbPositionDiscount``."""
    line = replace(APPLES, quantity=Decimal(3), unit_price=Decimal(10), discounts=[
        AllowanceCharge(Decimal(1), reason="Treuerabatt")])
    body = asked(over={"lines": [line], "rounding": Decimal("0.01"), "allowances_charges": [
        AllowanceCharge(Decimal("2.50"), vat_rate=Decimal("7.7"), reason="Partner discount")]})
    assert body["positions"] == [
        {"type": "KbPositionCustom", "amount": "3", "text": "Apples (Treuerabatt)", "unit_price": "10", "unit_id": 2,
         "tax_id": 1, "discount_in_percent": "3.333333"},
        {"type": "KbPositionDiscount", "text": "Partner discount", "is_percentual": False, "value": "2.50"}]


# ── ciò che da qui non passa ───────────────────────────────────────────────


@pytest.mark.parametrize(("over", "named"), [
    ({"document_type": DocumentType.CREDIT_NOTE}, "TD04"),
    ({"allowances_charges": [AllowanceCharge(Decimal(1), is_charge=True)]}, "maggiorazioni"),
    ({"lines": [APPLES, replace(APPLES, vat_rate=Decimal("2.5"))], "allowances_charges": [
        AllowanceCharge(Decimal(1), vat_rate=Decimal("7.7"))]}, "IVA diversa"),
    ({"attachments": [Attachment("a.pdf", b"%PDF")]}, "allegati"),
    ({"exigibility": VatExigibility.DEFERRED}, "esigibilità"),
    ({"references": [DocumentReference("order", "O-1", line_numbers=[1])]}, "singole righe"),
    ({"payments": [Payment(amount=Decimal(9)), Payment(amount=Decimal("10.15"))]}, "più scadenze"),
    ({"payments": [Payment(amount=Decimal(9))]}, "parziale"),
    ({"lines": [replace(APPLES, unit_price=Decimal("3.1234567"))]}, "sei decimali"),
    ({"number": "R" * 70}, "un numero troppo lungo")])
def test_what_bexio_cannot_carry_is_named_and_nothing_leaves(over, named):
    transport, wire = bexio()
    document = bill()[0]
    with pytest.raises(ValidationError, match=named):
        run(transport.transmit(document, bill()[1].__class__(**{**_whole(), **over})))
    assert wire.seen == []


def _whole() -> dict[str, Any]:
    invoice = bill()[1]
    return {name: getattr(invoice, name) for name in (
        "number", "date", "seller", "buyer", "lines", "currency", "payments")}
