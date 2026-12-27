"""Fonoa senza un adattatore: la transazione la scrive chi ha la guida del suo paese, e la scheda
porta il resto (accesso, esito, ricerca, notifiche).

Pagine lette il 2026-12-26, sotto https://docs.fonoa.com/reference/: ``quickstart``,
``submit-a-transaction``, ``get-the-result``, ``errors-warnings-and-how-to-handle-them``,
``webhooks``, ``get_v1-transactions``, ``get_onboarding-v2-companies``.
"""
from __future__ import annotations

import asyncio
import json
from datetime import date

import pytest

from einvoice import transport_for_provider
from einvoice.errors import CredentialsRejected, DocumentRejected, OutcomeUnknown, ProviderConfigError
from einvoice.formats.base import RenderedDocument
from wire_tools import ScriptedWire, lost, ok, sale

OPERATION = "4d697215-76c9-11ed-bfa7-660c4038a014"

#: ``submit-a-transaction``, coi campi obbligatori dello schema.
TRANSACTION = {
    "country_code": "PT", "language_code": "PT", "currency_code": "EUR", "decimal_amounts": True,
    "transaction_date": "2026-12-26T10:00:00Z", "transaction_id": "ACME-2026-0007",
    "transaction_number": "2026/0007", "operation_regime": "GENERAL", "type": "FULL", "direction": "SENT",
    "supplier": {"id": "a7cc64422fc247069aa64d4fe8b387c5"},
    "items": [{"number": 1, "name": "Cena", "quantity": 1, "unit": "pcs", "unit_price": 100, "net_price": 100,
               "type": "SERVICES",
               "tax_breakdown": [{"rate": 23, "amount": 23, "regime": "IVA", "type": "PT"}]}],
    "payments": [{"type": "CREDIT", "amount": 123}],
    "total_amount": 123, "total_net_amount": 100, "total_tax_amount": 23,
}


def run(coroutine):
    return asyncio.run(coroutine)


def written() -> RenderedDocument:
    """Il JSON di chi integra, come lo passa a ``transmit``."""
    return RenderedDocument(standard="fonoa", content=json.dumps(TRANSACTION).encode(), mime="application/json",
                            filename="ACME-2026-0007.json")


def fonoa(*replies, environment="sandbox"):
    wire = ScriptedWire(*replies)
    return transport_for_provider("fonoa", environment=environment, api_key="chiave", wire=wire,
                                  extra={"upload_path": "/v1/transactions"}), wire


@pytest.mark.parametrize(("environment", "host"), [("sandbox", "https://sandbox.fonoa.com"),
                                                   ("production", "https://api.fonoa.com")])
def test_the_transaction_leaves_as_it_was_written(environment, host):
    """``submit-a-transaction``: 202 con ``operation_id``."""
    transport, wire = fonoa(ok({"operation_id": OPERATION}, 202), environment=environment)
    document, (_, invoice) = written(), sale()
    result = run(transport.transmit(document, invoice))
    request = wire.seen[0]
    assert (request.method, str(request.url)) == ("POST", f"{host}/v1/transactions")
    assert request.headers["ocp-apim-subscription-key"] == "chiave"
    assert request.headers["content-type"] == "application/json"
    assert request.content == document.content
    assert (result.provider_id, result.status) == (OPERATION, "submitted")


def test_a_file_of_the_package_does_not_leave():
    with pytest.raises(ProviderConfigError, match="guide per paese") as refused:
        transport_for_provider("fonoa", environment="production", api_key="chiave", wire=ScriptedWire())
    assert "https://docs.fonoa.com/reference/quickstart" in str(refused.value)


def test_a_payload_with_errors_is_refused_and_not_kept():
    """``errors-warnings-and-how-to-handle-them``: «Fonoa does not store the Transactions that fail
    with synchronous client errors»."""
    transport, _ = fonoa(ok({"errors": [{
        "code": "unsupported_field", "type": "validation",
        "message": "Transaction number is not supported when reporting MX transactions to the tax authorities."}],
        "message": "Invalid transaction payload"}, 400))
    with pytest.raises(DocumentRejected) as refused:
        run(transport.transmit(written(), sale()[1]))
    assert "Transaction number is not supported" in refused.value.raw["body"]


@pytest.mark.parametrize(("answer", "status", "message"), [
    ({"status": "PROCESSING"}, "pending", None),
    ({"status": "SUCCESS", "attachments": [{"kind": "VISUAL", "type": "PDF"}]}, "delivered", None),
    ({"status": "SUCCESS", "errors": [{"code": "tax_authority_warning", "message": "Incorrect customer tax number."}]},
     "delivered", "Incorrect customer tax number."),
    ({"status": "FAILURE", "errors": [{
        "code": "internal_server_error", "type": "GENERAL",
        "message": "An internal error has occurred. Please contact Fonoa with the TransactionId for details."}]},
     "error", "An internal error has occurred. Please contact Fonoa with the TransactionId for details."),
])
def test_the_outcome_of_an_operation(answer, status, message):
    """``get-the-result``. Una transazione non riuscita può essere ripresa da Fonoa stessa."""
    transport, wire = fonoa(ok({"operation_id": OPERATION, "transaction_id": "ACME-2026-0007", **answer}))
    found = run(transport.fetch_status(OPERATION))
    assert (found.status, found.sdi_status, found.message) == (status, answer["status"], message)
    assert str(wire.seen[0].url) == (
        f"https://sandbox.fonoa.com/v1/transactions/{OPERATION}?decimal_amounts=true")


def test_a_notification_says_which_operation_and_not_how_it_went():
    """``get-the-result``, «Listen to a webhook»: ``resource_id`` è l'``operation_id``."""
    payload = {
        "event_type": "transactions.transaction_completed", "delivered_at": "2006-01-02T15:04:05Z",
        "resource_id": OPERATION, "resource_url": f"https://api.fonoa.com/v1/transactions/{OPERATION}",
        "webhook_id": "875bd24499d303cbe8afb3db1987d8aa522d63bb"}
    transport, wire = fonoa(ok({"status": "SUCCESS"}))
    assert transport.parse_notification(payload) is None
    assert run(transport.fetch_status(payload["resource_id"])).status == "delivered"
    assert wire.calls == [f"GET /v1/transactions/{OPERATION}"]


@pytest.mark.parametrize("reply", [lost(), ok({"message": "…"}, 500)])
def test_a_lost_answer_is_looked_up_by_number(reply):
    """``get_v1-transactions``: ``transaction_number``, e la data perché i numeri ricominciano."""
    kept = {"operation_id": OPERATION, "transaction_number": "2026/0007", "status": "PROCESSING",
            "transaction_date": "2026-12-26T10:00:00Z"}
    transport, wire = fonoa(reply, ok({"limit": 25, "transactions": [kept]}))
    invoice = sale()[1]
    with pytest.raises(OutcomeUnknown) as unknown:
        run(transport.transmit(written(), invoice))
    found = run(transport.recover(written(), invoice, raw=unknown.value.raw))
    assert found.result is not None and found.result.provider_id == OPERATION
    assert dict(wire.seen[-1].url.params) == {"transaction_number": "2026/0007", "decimal_amounts": "true"}


@pytest.mark.parametrize(("kept", "state"), [
    ([], "not_received"),
    ([{"operation_id": OPERATION, "transaction_number": "2026/0007", "transaction_date": "2025-12-26T10:00:00Z"}],
     "unknown"),
])
def test_what_is_not_there_is_not_taken_for_ours(kept, state):
    transport, _ = fonoa(ok({"limit": 25, "transactions": kept}))
    found = run(transport.recover(written(), sale(on=date(2026, 12, 26))[1]))
    assert (found.state, found.result) == (state, None)


def test_the_key_is_tried_without_sending_anything():
    """``get_onboarding-v2-companies`` elenca le aziende registrate."""
    transport, wire = fonoa(ok({"data": []}))
    assert run(transport.check_access()) is True
    assert wire.calls == ["GET /onboarding/v2/companies"] and wire.seen[0].url.params["limit"] == "1"
    transport, _ = fonoa(ok({"message": "Access denied"}, 401))
    with pytest.raises(CredentialsRejected):
        run(transport.check_access())
