"""bexio dopo la bozza: il confronto, gli errori, le risposte perse, lo stato, l'email, il simulatore.

Fonte: https://docs.bexio.com/, letta il 2026-12-26 («Issue an invoice», «Send an invoice», «Search invoices»,
«Show PDF», «Errors», «Rate Limiting»). La richiesta che crea la bozza è in ``test_adapter_bexio.py``.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import date
from decimal import Decimal
from typing import Any

import httpx
import pytest
from test_adapter_bexio import (
    APPLES,
    BUYER,
    CREATE,
    DRAFT,
    HOST,
    ISSUE,
    PDF,
    SELLER,
    WRITTEN,
    account,
    bexio,
    bill,
    run,
)

from einvoice import AllowanceCharge, DocumentReference, Payment, parse_invoice
from einvoice.enums import PaymentMeans
from einvoice.errors import (
    CredentialsRejected,
    DocumentRejected,
    OutcomeUnknown,
    ProviderConfigError,
    ProviderError,
    ProviderUnreachable,
    RateLimited,
    SandboxUnavailable,
    ValidationError,
)
from einvoice.simulator import is_simulated_id, simulated_wire, simulator_of
from einvoice.transport import TransportConfig, get_transport, transport_for_provider
from einvoice.transport.adapters.bexio import BexioTransport
from wire_tools import ScriptedWire, lost, ok

FIND, SEND, SHOW = "POST /2.0/kb_invoice/search", "POST /2.0/kb_invoice/4/send", "GET /2.0/kb_invoice/4"
EMAIL = {"subject": "Your new document", "message": "Please find your document at [Network Link]"}


def _error(status: int, message: str) -> httpx.Response:
    """«Errors»: ``{"error_code": 404, "message": "Page not found"}``."""
    return ok({"error_code": status, "message": message}, status)


# ── il confronto ───────────────────────────────────────────────────────────


@pytest.mark.parametrize(("changed", "named"), [
    ({"total": "19.200000"}, "il totale (19.20 invece di 19.15)"), ({"total": None}, "il totale (illeggibile"),
    ({"document_nr": "RE-00002"}, "il numero"), ({"is_valid_from": "2019-06-25"}, "la data"),
    ({"total_taxes": "0.4628"}, "l'IVA (0.46 invece di 1.37)")])
def test_a_draft_that_is_not_the_invoice_is_never_issued(changed, named):
    transport, wire = bexio({CREATE: ok({**DRAFT, **changed}, 201)})
    result = run(transport.transmit(*bill()))
    assert ISSUE not in wire.calls and len(result.raw["differences"]) == 1
    assert result.raw["differences"][0].startswith(named)
    assert (result.status, result.provider_id, result.resumable) == ("error", "4", True)
    assert "resend" in result.message


# ── una risposta persa, o un rifiuto ───────────────────────────────────────


@pytest.mark.parametrize("answer", [
    lost(), lost(httpx.RemoteProtocolError), httpx.Response(504), httpx.Response(200, text="<html>"), ok({}, 201)])
def test_a_lost_draft_is_looked_for_and_never_created_twice(answer, no_waiting):
    transport, wire = bexio({CREATE: answer, FIND: [DRAFT], SHOW: DRAFT})
    with pytest.raises(OutcomeUnknown) as stopped:
        run(transport.transmit(*bill()))
    assert wire.calls.count(CREATE) == 1 and no_waiting == []
    result = run(transport.resend(*bill(), raw=stopped.value.raw))
    assert wire.calls.count(CREATE) == 1 and wire.calls[-4:] == [FIND, SHOW, ISSUE, WRITTEN]
    assert (result.status, result.provider_id, result.transmitted) == ("submitted", "4", PDF)


@pytest.mark.parametrize("path", ["POST /2.0/contact", "GET /3.0/users/me", "GET /3.0/taxes"])
def test_an_answer_lost_before_the_draft_leaves_nothing_behind(path):
    transport, wire = bexio({"POST /2.0/contact/search": [], path: lost()})
    with pytest.raises(ProviderUnreachable):
        run(transport.transmit(*bill()))
    assert CREATE not in wire.calls and wire.calls.count("POST /2.0/contact") <= 1


@pytest.mark.parametrize(("answer", "status"), [
    (lost(), "unknown"), (httpx.Response(502), "unknown"), (_error(422, "Unprocessable Entity"), "error"),
    (ok({"success": False}), "error"), (_error(403, "Forbidden"), "error")])
def test_a_draft_that_is_not_issued_keeps_its_number(answer, status):
    transport, wire = bexio({ISSUE: answer})
    result = run(transport.transmit(*bill()))
    assert (result.status, result.provider_id, result.resumable) == (status, "4", True)
    assert "resend" in result.message and wire.calls.count(CREATE) == wire.calls.count(ISSUE) == 1


def test_what_bexio_refuses_is_told_with_its_words():
    transport, _wire = bexio({CREATE: ok({"error_code": 422, "message": "Unprocessable Entity",
                                          "errors": ["account_id: required"]}, 422)})
    with pytest.raises(DocumentRejected, match="account_id: required"):
        run(transport.transmit(*bill()))


def test_an_expired_token_is_told_and_its_value_is_not():
    """Il token lo rinnova chi chiama: qui non si riprova."""
    transport, wire = bexio({"GET /2.0/company_profile": _error(401, "The bearer token gettone is invalid")})
    with pytest.raises(CredentialsRejected) as stopped:
        run(transport.transmit(*bill()))
    assert "gettone" not in f"{stopped.value} {stopped.value.raw}" and len(wire.calls) == 1


@pytest.mark.parametrize(("headers", "wait"), [({"RateLimit_Reset": "13", "RateLimit_Remaining": "0"}, 13), ({}, 60)])
@pytest.mark.parametrize("path", ["GET /3.0/taxes", CREATE])
def test_who_is_told_to_wait_does_not_insist(path, headers, wait, no_waiting):
    """«Repeating requests to the API endpoints while being returned a 429 HTTP status code will result in an
    automatic temporary ban which cannot be manually removed»."""
    transport, wire = bexio({path: ok({"error_code": 429, "message": "Too many requests"}, 429, **headers)})
    with pytest.raises(RateLimited) as stopped:
        run(transport.transmit(*bill()))
    assert stopped.value.retry_after == wait and wire.calls.count(path) == 1 and no_waiting == []


def test_an_account_without_invoice_settings_is_told():
    transport, wire = bexio({"GET /2.0/kb_item_setting": [{"id": 1, "kb_item_class": "KbOffer"}]})
    with pytest.raises(ProviderError, match="impostazioni delle fatture"):
        run(transport.transmit(*bill()))
    assert CREATE not in wire.calls


# ── cercare una fattura ────────────────────────────────────────────────────


@pytest.mark.parametrize(("found", "state", "resumable"), [
    ([], "not_received", None), ([{**DRAFT, "kb_item_status_id": 19}], "not_received", None),
    ([{**DRAFT, "api_reference": "RE-00001 2018-06-24"}], "not_received", None), ([DRAFT], "received", True),
    ([{**DRAFT, "kb_item_status_id": 8}], "received", False), ([DRAFT, {**DRAFT, "id": 5}], "unknown", None)])
def test_an_invoice_is_found_by_the_reference_written_on_it(found, state, resumable):
    transport, wire = bexio({FIND: found})
    recovery = run(transport.recover(*bill()))
    assert wire.body(0) == [{"field": "api_reference", "value": "RE-00001 2019-06-24", "criteria": "="}]
    assert recovery.state == state and (recovery.result.resumable if recovery.result else None) is resumable
    # Il PDF c'è solo per una fattura emessa: una bozza non ne ha uno da conservare.
    assert (WRITTEN in wire.calls) is (resumable is False)


def test_a_search_is_repeated_because_it_writes_nothing(no_waiting):
    replies = iter([httpx.Response(503), ok([DRAFT])])
    transport, wire = bexio({FIND: lambda _request: next(replies)})
    assert run(transport.recover(*bill())).state == "received" and len(wire.calls) == 2 and len(no_waiting) == 1


def test_an_error_page_never_says_that_an_invoice_is_missing():
    transport, _wire = bexio({FIND: httpx.Response(200, text="<html>Manutenzione</html>")})
    with pytest.raises(ProviderError):
        run(transport.recover(*bill()))


@pytest.mark.parametrize(("found", "calls"), [
    ([], [CREATE, ISSUE, WRITTEN]), ([DRAFT], [SHOW, ISSUE, WRITTEN]),
    ([{**DRAFT, "kb_item_status_id": 8}], [FIND, WRITTEN])])
def test_resend_goes_on_from_where_it_stopped(found, calls):
    transport, wire = bexio({FIND: found, SHOW: DRAFT})
    result = run(transport.resend(*bill()))
    assert (result.status, result.provider_id, result.transmitted) == ("submitted", "4", PDF)
    assert wire.calls[-len(calls):] == calls


def test_resend_compares_the_draft_again():
    """La bozza corretta in bexio parte; quella ancora diversa resta ferma."""
    transport, wire = bexio({FIND: [DRAFT], SHOW: {**DRAFT, "total": "19.20"}})
    assert run(transport.resend(*bill())).status == "error" and ISSUE not in wire.calls


def test_two_drafts_of_the_same_invoice_are_left_to_a_person():
    transport, wire = bexio({FIND: [DRAFT, {**DRAFT, "id": 5}]})
    with pytest.raises(ProviderError, match="2 fatture"):
        run(transport.resend(*bill()))
    assert wire.calls == [FIND]


# ── lo stato, l'email, il PDF ──────────────────────────────────────────────


@pytest.mark.parametrize(("state", "status", "told", "resumable"), [
    (7, "pending", "resend", True), (8, "submitted", "aspetta il pagamento", False),
    (31, "submitted", "non è stata pagata", False), (16, "accepted", "in parte", False),
    (9, "accepted", "pagata", False), (19, "unknown", "annullata", False)])
def test_the_status_says_what_to_do(state, status, told, resumable):
    transport, _wire = bexio({SHOW: {**DRAFT, "kb_item_status_id": state}})
    found = run(transport.fetch_status("4"))
    assert (found.status, found.sdi_status, found.resumable) == (status, str(state), resumable)
    assert told in found.message


def test_the_email_leaves_when_the_caller_asks_for_it():
    transport, wire = bexio({SEND: {"success": True}}, email={**EMAIL, "attach_pdf": False})
    result = run(transport.transmit(*bill()))
    assert wire.calls[-3:] == [ISSUE, SEND, WRITTEN] and "L'email al cliente è partita" in result.message
    assert wire.body(-2) == {"recipient_email": "contact@example.org", **EMAIL, "attach_pdf": False}


@pytest.mark.parametrize("answer", [lost(), _error(422, "recipient_email"), ok({"success": False})])
def test_an_email_that_does_not_leave_does_not_undo_the_invoice(answer):
    transport, wire = bexio({SEND: answer}, email=EMAIL)
    result = run(transport.transmit(*bill()))
    assert (result.status, result.resumable) == ("submitted", False) and wire.calls.count(SEND) == 1
    assert "send_email" in result.message and result.raw["email_error"]


def test_a_customer_without_an_email_is_told():
    transport, wire = bexio({SEND: {"success": True}}, email=EMAIL)
    result = run(transport.transmit(*bill(buyer=replace(BUYER, email=None))))
    assert "non ha un indirizzo email" in result.message and SEND not in wire.calls


@pytest.mark.parametrize("email", [
    {"subject": "x"}, {"subject": "x", "message": "senza collegamento"}, {**EMAIL, "cc": "x"}, "si", ["x"]])
def test_an_email_bexio_would_refuse_stops_at_the_start(email):
    """«The placeholder "[Network Link]" must be part of the text»."""
    with pytest.raises(ProviderConfigError, match="Network Link"):
        bexio(email=email)


def test_a_lost_answer_to_an_email_is_not_a_failure():
    transport, wire = bexio({SEND: lost()})
    with pytest.raises(OutcomeUnknown):
        run(transport.send_email("4", to="example@bexio.com", **EMAIL))
    assert wire.calls == [SEND]


@pytest.mark.parametrize(("method", "path"), [("mark_as_sent", "mark_as_sent"), ("cancel", "cancel")])
def test_an_invoice_is_marked_and_cancelled(method, path):
    called = f"POST /2.0/kb_invoice/4/{path}"
    transport, wire = bexio({called: {"success": True}})
    run(getattr(transport, method)("4"))
    assert wire.calls == [called]
    transport, _wire = bexio({called: {"success": False}})
    with pytest.raises(ProviderError, match="non conferma"):
        run(getattr(transport, method)("4"))


@pytest.mark.parametrize("answer", [
    lost(), httpx.Response(503), _error(429, "Too many requests"), ok({"content": ""}), httpx.Response(200, text="<html>")])
def test_a_pdf_that_does_not_arrive_does_not_undo_the_invoice(answer, no_waiting):
    """La fattura è emessa: rimandarla ne creerebbe un'altra."""
    transport, wire = bexio({WRITTEN: answer})
    result = run(transport.transmit(*bill()))
    assert (result.status, result.provider_id, result.resumable, result.transmitted) == ("submitted", "4", False, None)
    assert "prenderlo con written_pdf" in result.message and result.raw["pdf_error"]
    assert wire.calls.count(CREATE) == wire.calls.count(ISSUE) == 1


def test_the_pdf_is_the_one_of_bexio():
    page = {"name": "document-00005.pdf", "size": 9768, "mime": "application/pdf",
            "content": "R0lGODlhAQABAIAAAAUEBAAAACwAAAAAAQABAAACAkQBADs="}
    transport, wire = bexio({WRITTEN: page})
    assert run(transport.written_pdf("4")).startswith(b"GIF89a") and str(wire.seen[0].url) == (
        f"{HOST}/2.0/kb_invoice/4/pdf")
    transport, _wire = bexio({WRITTEN: {**page, "content": "non è base64"}})
    with pytest.raises(ProviderError, match="non porta il PDF"):
        run(transport.written_pdf("4"))


@pytest.mark.parametrize("wrong", ["../contact", "4/send", "", "RE-00001", "٤"])
def test_an_identifier_of_something_else_never_becomes_a_path(wrong):
    transport, wire = bexio()
    for call in (transport.written_pdf, transport.cancel, transport.mark_as_sent):
        with pytest.raises(ProviderError, match="è un numero"):
            run(call(wrong))
    assert wire.seen == []


# ── gli ambienti ───────────────────────────────────────────────────────────


def test_a_test_account_has_to_be_declared():
    """Lo stesso indirizzo, e il token della prova non ha un segno."""
    with pytest.raises(SandboxUnavailable, match="confirm_test_credentials"):
        transport_for_provider("bexio", wire=ScriptedWire(), environment="sandbox", api_key="gettone")


def test_the_address_of_the_documentation_works_too():
    wire = ScriptedWire(routes=account())
    transport = transport_for_provider("bexio", wire=wire, environment="production", api_key="gettone",
                                       base_url=f"{HOST}/2.0/")
    assert run(transport.transmit(*bill())).status == "submitted"
    assert {str(request.url).partition("/2.0")[0].partition("/3.0")[0] for request in wire.seen} == {HOST}


def test_the_access_is_checked_with_the_user():
    transport, wire = bexio()
    assert run(transport.check_access()) is True and wire.calls == ["GET /3.0/users/me"]


def _before(**extra: Any) -> tuple[Any, ScriptedWire]:
    """La forma della 0.12, senza ``environment``."""
    wire = ScriptedWire(routes=account())
    return get_transport("hub", TransportConfig(name="bexio", api_key="gettone", wire=wire, extra=extra)), wire


def test_the_form_of_0_12_issues_too():
    transport, wire = _before()
    assert isinstance(transport, BexioTransport)
    assert run(transport.transmit(*bill())).transmitted == PDF and wire.calls[-2:] == [ISSUE, WRITTEN]


@pytest.mark.parametrize(("given", "why"), [([17], "è una tabella"), ({"7.7": "UN77"}, "è il numero di una voce")])
def test_the_form_of_0_12_says_what_is_wrong_at_the_first_call(given, why):
    with pytest.raises(ProviderConfigError, match=f"tax_ids.*{why}"):
        bexio(tax_ids=given)
    transport, wire = _before(tax_ids=given)
    with pytest.raises(ProviderError, match=f"tax_ids.*{why}"):
        run(transport.transmit(*bill()))
    assert wire.seen == []


# ── nel simulatore ─────────────────────────────────────────────────────────


def _simulated(scenario: str = "auto", **extra: Any) -> Any:
    return transport_for_provider("bexio", environment="simulator", extra=extra,
                                  wire=simulated_wire("bexio", scenario=scenario, extra=extra))


#: L'account dell'esempio: il franco si arrotonda a 0.05, e l'aliquota è quella di allora.
PAGE = {"currencies": [{"id": 1, "name": "CHF", "round_factor": 0.05}], "company": {"mwst_nr": SELLER.vat_number},
        "taxes": [{"id": 17, "type": "sales_tax", "value": 7.7, "is_active": True, "display_name": "UN77"}]}


def test_the_simulator_counts_like_the_page():
    """5 × 3.56 al 7.70: l'IVA è «1.3706» e il totale «19.150000», con −0.02 di arrotondamento."""
    transport = _simulated(simulated_account=PAGE)
    result = run(transport.transmit(*bill()))
    assert is_simulated_id(result.provider_id) and result.status == "submitted"
    assert {name: result.raw[name] for name in ("total_net", "total_taxes", "total", "total_rounding_difference",
                                                "taxs", "document_nr", "kb_item_status_id")} == {
        name: DRAFT[name] for name in ("total_net", "total_taxes", "total", "total_rounding_difference", "taxs",
                                       "document_nr", "kb_item_status_id")}
    assert simulator_of(transport).documents[0].submission.blocking == []


def test_a_simulated_account_numbers_like_the_real_one():
    numbered = {**PAGE, "settings": {"use_automatic_enumeration": True, "next_nr": 42}}
    transport = _simulated(simulated_account=numbered)
    assert run(transport.next_number()) == "RE-00042"
    with pytest.raises(ValidationError, match="ne porta un altro"):
        run(transport.transmit(*bill()))
    assert run(transport.transmit(*bill(number="RE-00042"))).raw["document_nr"] == "RE-00042"
    assert run(transport.next_number()) == "RE-00043"


def test_a_simulated_invoice_has_every_part():
    """Due aliquote, sconti di riga e di documento, unità, riferimenti: la rete riceve la stessa fattura."""
    transport = _simulated()
    line = replace(APPLES, vat_rate=Decimal("8.1"), discounts=[AllowanceCharge(Decimal("1.80"), reason="Rabatt")])
    _document, invoice = bill(
        rounding=None, causale="Lieferung", references=[DocumentReference("order", "O-1", date(2019, 5, 2))],
        lines=[line, replace(line, description="Transport", unit_of_measure=None, discounts=[])],
        allowances_charges=[AllowanceCharge(Decimal("3.80"), vat_rate=Decimal("8.1"))])
    result = run(transport.transmit(_document, invoice))
    assert result.status == "submitted", result.message
    sent = simulator_of(transport).documents[0]
    assert sent.submission.blocking == [] and b"32.43" in sent.content and invoice.total_document() == Decimal("32.43")


#: La configurazione di un account vero, coi numeri che quello di comodo dà ad altre voci.
CONFIGURED = {"tax_ids": {"8.1": 2, "2.6": 1}, "unit_ids": {"KGM": 1, "MTR": 9}, "payment_type_ids": {"MP08": 1},
              "contact_ids": {BUYER.name: 33}, "create_contacts": False,
              "extra_fields": {"bank_account_id": 12, "language_id": 7}}


def test_an_account_already_configured_is_tried_as_it_is():
    transport = _simulated(**CONFIGURED)
    lines = [replace(APPLES, vat_rate=Decimal(rate), unit_of_measure=unit) for rate, unit in (
        ("8.1", "KGM"), ("2.6", "MTR"), ("3.8", None))]
    _document, invoice = bill(lines=lines, rounding=None, payments=[Payment(PaymentMeans.CARD)])
    result = run(transport.transmit(_document, invoice))
    assert result.status == "submitted", result.message
    sent = simulator_of(transport).log.of("send")[0].request_json()
    assert (sent["payment_type_id"], sent["bank_account_id"], sent["language_id"]) == (1, 12, 7)
    assert [(one["tax_id"], one.get("unit_id")) for one in sent["positions"][:2]] == [(2, 1), (1, 9)]
    document, = simulator_of(transport).documents
    written = parse_invoice(document.content)
    assert document.submission.blocking == [] and written.buyer.name == BUYER.name
    assert [(line.vat_rate, line.unit_of_measure) for line in written.lines] == [
        (Decimal("8.1"), "KGM"), (Decimal("2.6"), "MTR"), (Decimal("3.8"), "C62")]


def test_the_simulator_says_when_the_company_is_another():
    transport = _simulated(simulated_account={"company": {"mwst_nr": "CHE-116.281.710 MWST"}})
    line = replace(APPLES, vat_rate=Decimal("8.1"))
    assert "in produzione questa fattura non parte" in run(
        transport.transmit(*bill(lines=[line], rounding=None))).message


def test_a_contact_is_created_once():
    transport = _simulated(simulated_account=PAGE)
    for number in ("RE-00001", "RE-00002"):
        run(transport.transmit(*bill(number=number)))
    assert len(simulator_of(transport).log.of("contact")) == 1


@pytest.mark.parametrize("scenario", ["timeout_after@issue", "server_error@issue", "timeout_after@send"])
def test_a_simulated_draft_is_resumed_and_not_doubled(scenario):
    transport = _simulated(scenario, simulated_account=PAGE)
    raw: dict[str, Any] = {}
    try:
        assert run(transport.transmit(*bill())).resumable
    except OutcomeUnknown as exc:
        raw = exc.raw
    result = run(transport.resend(*bill(), raw=raw))
    assert result.status == "submitted" and len(simulator_of(transport).documents) == 1
    assert run(transport.fetch_status(result.provider_id)).status == "accepted"


def test_a_simulated_invoice_is_mailed_cancelled_and_read():
    transport = _simulated(simulated_account=PAGE, email=EMAIL)
    result = run(transport.transmit(*bill()))
    assert simulator_of(transport).documents[0].notes["emails"][0]["recipient_email"] == BUYER.email
    assert run(transport.written_pdf(result.provider_id)).startswith(b"%PDF")
    run(transport.cancel(result.provider_id))
    assert run(transport.fetch_status(result.provider_id)).sdi_status == "19"
    assert run(transport.recover(*bill())).state == "not_received"


@pytest.mark.parametrize(("extra", "why"), [
    ({"extra_fields": {"contact": 1}}, "contact: unknown field"),
    ({"position_fields": {"accountId": 1}}, "accountId: unknown field"),
    ({"contact_ids": {"Example Company": 99}}, "contact_id: not found"),
    ({"tax_ids": {"7.7": 99}}, "tax_id: not found"), ({"unit_ids": {"KGM": 99}}, "unit_id: not found")])
def test_the_simulator_refuses_a_field_that_is_not_on_the_page(extra, why):
    transport = _simulated(simulated_account=PAGE, **extra)
    with pytest.raises(DocumentRejected, match=why):
        run(transport.transmit(*bill(payments=[Payment()])))
    assert simulator_of(transport).documents == []
