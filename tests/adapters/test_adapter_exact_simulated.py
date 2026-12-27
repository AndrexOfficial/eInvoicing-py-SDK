"""Exact Online nel simulatore: l'azienda di comodo, quella di chi chiama, le riprese, ciò che la pagina non ha.

L'azienda di prova è fatta coi campi di https://start.exactonline.nl/docs/HlpRestAPIResources.aspx, letta il
2026-12-26. Con ``extra["simulated_account"]`` il simulatore è severo come la produzione.
"""
from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
from typing import Any

import httpx
import pytest
from test_adapter_exact import BOOKS, BUYER, HOURS, SELLER, bill, run

from einvoice import DocumentReference, DocumentType, Payment, parse_invoice
from einvoice.enums import PaymentMeans, VatNature
from einvoice.errors import (
    CredentialsRejected,
    DocumentRejected,
    OutcomeUnknown,
    ProviderConfigError,
    ProviderError,
    ValidationError,
)
from einvoice.models import BankAccount
from einvoice.simulator import is_simulated_id, simulated_wire, simulator_of
from einvoice.transport import transport_for_provider

ITEMS = [{"Code": "ADVIES", "Unit": "uur", "UnitType": "T"}, {"Code": "BOEK", "Unit": "st"}]
#: L'azienda della fattura delle prove, col suo prossimo numero.
COMPANY: dict[str, Any] = {"company": {"VATNumber": SELLER.vat_number, "ChamberOfCommerceNumber": "12345678"},
                           "items": ITEMS, "next_number": 14700003}


def _simulated(scenario: str = "auto", **extra: Any) -> Any:
    wire = simulated_wire("exact", scenario=scenario, extra=extra)
    return transport_for_provider("exact", environment="simulator", wire=wire, extra=extra)


def _company(scenario: str = "auto", given: dict[str, Any] | None = None, **extra: Any) -> Any:
    return _simulated(scenario, simulated_account={**COMPANY, **(given or {})}, **extra)


def _written(transport: Any) -> Any:
    """La fattura che la rete ha ricevuto."""
    document, = simulator_of(transport).documents
    assert document.submission.blocking == []
    return parse_invoice(document.content)


# ── l'azienda di chi chiama ────────────────────────────────────────────────


def test_the_network_receives_the_invoice_of_the_caller():
    transport = _company()
    result = run(transport.transmit(*bill()))
    assert is_simulated_id(result.provider_id) and is_simulated_id(result.raw["Document"])
    assert (result.status, result.raw["InvoiceNumber"], result.raw["Status"]) == ("submitted", 14700003, 50)
    assert result.message == "La fattura è registrata in Exact e mandata con Peppol."
    written, invoice = _written(transport), bill()[1]
    assert (written.number, written.date, written.buyer_reference) == ("14700003", invoice.date, "PO-7")
    assert (written.total_document(), written.tax_total()) == (invoice.total_document(), invoice.tax_total())
    assert written.buyer.tax_company_id() == BUYER.vat_number and written.causale == "Ref. 14700003 (2026-12-01)"
    assert [(line.quantity, line.unit_of_measure) for line in written.lines] == [(10, "HUR"), (3, "C62")]
    assert result.transmitted == simulator_of(transport).documents[0].content
    assert run(transport.fetch_status(result.provider_id)).status == "submitted"


def test_a_credit_note_has_its_sign():
    """Con le quantità positive Exact farebbe una nota di credito al contrario: il simulatore non la prende."""
    transport = _company()
    result = run(transport.transmit(*bill(document_type=DocumentType.CREDIT_NOTE, references=[
        DocumentReference("invoice", "14700001")])))
    assert (result.status, result.raw["AmountFC"]) == ("submitted", -1258.49)
    written = _written(transport)
    assert written.document_type.is_credit_note and written.total_document() == Decimal("1258.49")
    with pytest.raises(DocumentRejected, match="importi negativi"):
        run(_company().transmit(*bill(lines=[replace(HOURS, quantity=Decimal(-1))])))


def test_the_company_numbers_one_invoice_after_the_other():
    transport = _company()
    run(transport.transmit(*bill()))
    with pytest.raises(ValidationError, match="è già in Exact"):
        run(transport.transmit(*bill()))
    wrong = run(transport.transmit(*bill(number="14700009")))
    assert (wrong.status, wrong.raw["InvoiceNumber"], wrong.resumable) == ("error", 14700004, True)
    result = run(transport.resend(*bill(number="14700004"), raw=wrong.raw))
    assert (result.status, result.raw["Description"]) == ("submitted", "Ref. 14700004 (2026-12-01)")
    assert len(simulator_of(transport).documents) == 2


def test_the_number_may_come_with_the_print():
    transport = _company(given={"numbering": "printing"})
    result = run(transport.transmit(*bill()))
    assert "solo quando la registra" in result.message and result.raw["InvoiceNumber"] is None
    transport = _company(given={"numbering": "printing"}, accept_number=True)
    result = run(transport.transmit(*bill(number="WEB/7")))
    assert (result.status, result.raw["InvoiceNumber"]) == ("submitted", 14700003)
    assert _written(transport).number == "14700003"


def test_a_text_cut_by_the_company_is_seen_before_the_print():
    """Quanto è lunga una descrizione non è pubblicato."""
    result = run(_company(given={"description_limit": 12}).transmit(*bill()))
    assert (result.status, result.raw["differences"], result.raw["Status"]) == ("error", ["la descrizione"], 20)


def test_a_company_without_peppol_books_and_does_not_send():
    transport = _company(given={"peppol": False})
    result = run(transport.transmit(*bill()))
    assert (result.status, result.resumable) == ("error", False) and "Peppol non è attivo" in result.message
    # Un file c'è: è il PDF, perché con Peppol non è partito niente.
    assert result.transmitted.startswith(b"%PDF")


def test_a_company_of_somebody_else_is_not_seen():
    transport = _company(given={"division": 777})
    assert run(transport.divisions()) == {"777": "Voorbeeld BV"}
    with pytest.raises(ProviderConfigError, match="non è fra quelle che vede"):
        run(transport.check_access())


def test_free_lines_in_two_units_take_two_articles():
    lines = [replace(HOURS, article_code=None), replace(BOOKS, article_code=None)]
    with pytest.raises(ProviderConfigError, match="la riga 1"):
        run(_company(item="BOEK").transmit(*bill(lines=lines)))
    transport = _company(item={"HUR": "ADVIES", "C62": "BOEK"})
    assert run(transport.transmit(*bill(lines=lines))).status == "submitted"
    assert [line.unit_of_measure for line in _written(transport).lines] == ["HUR", "C62"]


@pytest.mark.parametrize(("nature", "code"), [(VatNature.REVERSE_CHARGE, "7"), (VatNature.EXEMPT, "0")])
def test_an_invoice_without_vat_has_the_code_the_caller_says(nature, code):
    line = replace(BOOKS, vat_rate=Decimal(0), nature=nature, exemption_reason="Artikel 11")
    # Nell'azienda descritta da chi chiama ci sono solo i codici che dice lui.
    for given in ({}, {nature.value: "5A"}):
        with pytest.raises(ProviderConfigError, match="vat_codes"):
            run(_company(vat_codes=given).transmit(*bill(lines=[line])))
    transport = _company(vat_codes={nature.value: code})
    assert run(transport.transmit(*bill(lines=[line]))).status == "submitted"
    assert _written(transport).tax_total() == 0


def test_a_customer_is_created_once():
    transport = _company()
    for number in ("14700003", "14700004"):
        assert run(transport.transmit(*bill(number=number))).status == "submitted"
    log = simulator_of(transport).log
    assert len(log.of("account")) == 1 and len(log.of("accounts")) == 2


# ── l'azienda di comodo ────────────────────────────────────────────────────


BY_CARD = [Payment(PaymentMeans.CARD)]


def test_what_would_stop_in_production_is_told_and_nothing_else():
    """Chi prova con una fattura qualunque vede il giro intero, e legge che cosa manca."""
    result = run(_simulated().transmit(*bill(number="2026/0007", payments=BY_CARD)))
    assert result.status == "submitted" and result.message.count("In produzione questa fattura non parte: ") == 2
    assert "il numero lo dà Exact" in result.message and "In produzione ogni riga vuole un articolo" in result.message
    # I codici dell'azienda di comodo non si propongono: in quella vera sono altri.
    assert "{'MP08': codice}." in result.message and "Fra cui scegliere" not in result.message
    with pytest.raises(ValidationError, match="accept_number"):
        run(_company().transmit(*bill(number="2026/0007")))
    with pytest.raises(ProviderConfigError, match=r"MP08.*Fra cui scegliere: 30 = 30 dagen"):
        run(_company().transmit(*bill(payments=BY_CARD)))


def test_what_the_simulator_does_not_know_is_not_told():
    """Il conto di chi vende e l'unità dei suoi articoli li sa solo la sua azienda."""
    paid = [Payment(account=BankAccount("NL20INGB0001234567"))]
    result = run(_simulated(item="UREN", accept_number=True).transmit(*bill(payments=paid)))
    assert result.message == ("La fattura è registrata in Exact e mandata con Peppol. Il numero che le ha dato Exact "
                              "è in raw['InvoiceNumber'].")


#: La configurazione di un'azienda vera, coi codici che quella di comodo non ha o dà ad altre voci.
CONFIGURED: dict[str, Any] = {
    "journal": "20", "credit_journal": "71", "vat_codes": {"21": "1", "9": "4"}, "payment_conditions": {"MP08": "CC"},
    "item": {"HUR": "3f2504e0-4f89-41d3-9a0c-0305e82c3301", "C62": "DIENST"}, "item_codes": {"BOEK": "0010"},
    "unit_codes": {"HUR": "h"}, "account_codes": {BUYER.vat_number: "1001"}, "create_accounts": False,
    "accept_number": True}


@pytest.mark.parametrize(("kind", "journal", "sign"), [
    (DocumentType.INVOICE, "20", 1), (DocumentType.CREDIT_NOTE, "71", -1)])
def test_a_company_already_configured_is_tried_as_it_is(kind, journal, sign):
    transport = _simulated(**CONFIGURED)
    document, invoice = bill(payments=BY_CARD, document_type=kind)
    result = run(transport.transmit(document, invoice))
    assert result.status == "submitted" and "produzione" not in result.message, result.message
    sent = simulator_of(transport).log.of("send")[0].request_json()
    assert (sent["Journal"], sent["PaymentCondition"]) == (journal, "CC")
    assert [line["VATCode"] for line in sent["SalesInvoiceLines"]] == ["1", "4"]
    assert sent["SalesInvoiceLines"][0]["Item"] == CONFIGURED["item"]["HUR"]
    assert [line["ItemCode"] for line in simulator_of(transport).documents[0].notes["lines"]] == ["3f2504e0", "0010"]
    assert sign * Decimal(str(result.raw["AmountFC"])) == _written(transport).total_document() == invoice.total_document()


@pytest.mark.parametrize(("key", "nature", "category"), [
    ("AE", VatNature.REVERSE_CHARGE, "AE"), ("N4", VatNature.EXEMPT, "E"), ("0", VatNature.EXEMPT, "E")])
def test_a_rate_of_zero_has_the_code_of_the_caller(key, nature, category):
    lines = [replace(BOOKS, vat_rate=Decimal(0), nature=nature, exemption_reason="Artikel 11")]
    transport = _simulated(vat_codes={key: "5A"})
    assert run(transport.transmit(*bill(lines=lines))).status == "submitted"
    assert _written(transport).lines[0].nature.en16931_category == category
    # Quale codice va nella dichiarazione IVA lo dice solo chi vende, anche in prova.
    with pytest.raises(ProviderConfigError, match=rf"'{nature.value}': codice\}}\.$"):
        run(_simulated().transmit(*bill(lines=lines)))


# ── le riprese ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("scenario", [
    "timeout_after@send", "timeout_before@send", "gateway_timeout@send", "unreadable@send", "timeout_after@print",
    "timeout_before@print", "server_error@print", "unreadable@print", "server_error*3@lines", "rate_limited@print"])
def test_an_interrupted_invoice_is_resumed_and_not_doubled(scenario):
    transport = _company(scenario)
    raw: dict[str, Any] | None = None
    try:
        raw = run(transport.transmit(*bill())).raw
    except OutcomeUnknown as exc:
        raw = exc.raw
    result = run(transport.resend(*bill(), raw=raw))
    assert (result.status, result.raw["InvoiceNumber"], result.raw["Status"]) == ("submitted", 14700003, 50)
    assert len(simulator_of(transport).documents) == 1 and result.transmitted
    assert run(transport.recover(*bill())).result.provider_id == result.provider_id


def test_an_open_invoice_is_discarded_and_made_again():
    transport = _company("server_error@print", accept_number=True)
    left = run(transport.transmit(*bill()))
    assert left.resumable and run(transport.fetch_status(left.provider_id)).status == "pending"
    run(transport.discard(left.provider_id))
    with pytest.raises(ProviderError, match="non c'è"):
        run(transport.fetch_status(left.provider_id))
    assert run(transport.recover(*bill())).state == "not_received"
    done = run(transport.transmit(*bill()))
    assert (done.status, done.raw["InvoiceNumber"]) == ("submitted", 14700004)
    with pytest.raises(ProviderError, match="nota di credito"):
        run(transport.discard(done.provider_id))


@pytest.mark.parametrize("scenario", ["rejected", "not_delivered"])
def test_an_invoice_the_network_refuses_is_an_error_with_its_reason(scenario):
    transport = _company(scenario)
    result = run(transport.transmit(*bill()))
    assert (result.status, result.resumable) == ("error", False) and result.raw["PeppolCreationError"]
    found = run(transport.fetch_status(result.provider_id))
    assert found.status == "unknown" and found.raw["InvoiceStatusInformation"] in found.message


def test_the_state_is_read_by_another_process_too():
    given = run(_company().transmit(*bill())).provider_id
    other = _company()
    assert run(other.fetch_status(given)).status == "submitted"
    assert run(other.written_file(given)).startswith(b"%PDF")


# ── ciò che la pagina non ha ───────────────────────────────────────────────


@pytest.mark.parametrize(("extra", "why"), [
    ({"extra_fields": {"Reference": "x"}}, "il campo Reference non esiste"),
    ({"extra_fields": {"InvoiceNumber": 14700003}}, "il campo InvoiceNumber non esiste, o non si scrive"),
    ({"line_fields": {"Unit": "st"}}, "il campo Unit non esiste"),
    ({"account_fields": {"Phone1": "1"}}, "il campo Phone1 non esiste"),
    ({"account_fields": {"InvoicingMethod": 3}}, "InvoicingMethod")])
def test_the_simulator_refuses_a_field_that_is_not_on_the_page(extra, why):
    transport = _company(**extra)
    with pytest.raises(ProviderError, match=why) as stopped:
        run(transport.transmit(*bill()))
    assert isinstance(stopped.value, DocumentRejected) or "account_fields" in extra
    assert simulator_of(transport).documents == []


def test_a_print_field_that_is_not_on_the_page_leaves_the_invoice_open():
    result = run(_company(print_fields={"SendViaPeppol": True}).transmit(*bill()))
    assert (result.status, result.resumable) == ("error", True) and "SendViaPeppol non esiste" in result.message


def _ask(transport: Any, path: str, body: dict[str, Any] | None = None, **headers: str) -> httpx.Response:
    """Una chiamata scritta a mano, senza l'adattatore."""
    async def call() -> httpx.Response:
        async with simulator_of(transport).http() as client:
            return await client.request("POST" if body else "GET", f"https://start.exactonline.nl{path}", json=body, headers={
                "Authorization": f"Bearer {transport.config.api_key}", "Accept": "application/json", **headers})
    return run(call())


def test_a_booked_invoice_is_not_printed_twice():
    transport = _company()
    given = run(transport.transmit(*bill())).provider_id
    answer = _ask(transport, f"/api/v1/{transport.config.company_id}/salesinvoice/PrintedSalesInvoices", {"InvoiceID": given})
    assert answer.status_code == 500 and "già registrata" in answer.json()["error"]["message"]["value"]


@pytest.mark.parametrize(("question", "why"), [
    ("$select=Number", "non ha il campo Number"), ("$filter=InvoiceNumber eq '1'", "di un altro tipo"),
    ("$filter=Status gt 10", "non si legge"), ("$filter=AmountFC eq 10", "non si filtra per AmountFC")])
def test_a_question_exact_would_not_understand_is_refused(question, why):
    transport = _company()
    answer = _ask(transport, f"/api/v1/{transport.config.company_id}/salesinvoice/SalesInvoices?{question}")
    assert answer.status_code == 400 and why in answer.json()["error"]["message"]["value"]


def test_a_list_has_pages_and_json_has_to_be_asked_for():
    transport = _company(given={"units": [{"Code": f"u{place}"} for place in range(130)]})
    path = f"/api/v1/{transport.config.company_id}/logistics/Units?$select=Code"
    first = _ask(transport, path).json()["d"]
    assert len(first["results"]) == 60 and "$skiptoken=60" in httpx.URL(first["__next"]).query.decode().replace("%24", "$")
    assert _ask(transport, path, Accept="*/*").headers["content-type"].startswith("application/atom+xml")


def test_a_wrong_token_and_a_company_that_is_not_there_are_two_errors():
    transport = _company(given={"division": 777})
    assert _ask(transport, "/api/v1/123456/vat/VATCodes").status_code == 403
    transport = _company("bad_credentials")
    with pytest.raises(CredentialsRejected):
        run(transport.check_access())
