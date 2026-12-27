"""Le notifiche degli access point: da chi vengono, di quale invio parlano, che cosa dicono.

I corpi sono quelli delle pagine dei fornitori, lette il 26/12/2026:

* B2Brouter: https://docs.b2brouter.net/en/developers/essential-guides/webhooks/
* Qvalia: https://api.qvalia.io/api-documentation/apis/partner-api/webhooks
* Maventa: https://documentation.maventa.com/integration-guide/integration-tools/webhooks/
* Storecove: https://www.storecove.com/docs/, §3.3.4 e §3.4.2 (copia archiviata del 16/07/2026)
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from datetime import UTC, datetime
from typing import Any

import pytest

from einvoice.enums import NotificationType
from einvoice.transport import transport_for_provider
from einvoice.transport.presets.networks import PRESETS
from einvoice.transport.webhooks import WebhookRejected, verify_webhook
from wire_tools import ScriptedWire

WHEN = datetime(2026, 12, 26, 10, 0, tzinfo=UTC)

CREDENTIALS: dict[str, dict[str, Any]] = {
    "b2brouter": {"api_key": "test_1f0a", "company_id": "78234"},
    "qvalia": {"api_key": "chiave", "company_id": "SE5560004755"},
    "maventa": {"client_id": "app", "client_secret": "segreto", "vendor_api_key": "software"},
    "storecove": {"api_key": "chiave", "company_id": "100000", "confirm_test_credentials": True},
    "billit": {"api_key": "chiave", "company_id": "1005721"},
}


def _b2brouter(state: str, *reasons: str, code: str = "issued_invoice.state_change") -> dict[str, Any]:
    return {"code": code, "triggered_at": 1732530071, "data": {
        "account_id": 78234, "invoice_id": 85373, "event_id": 381690, "state": state, "notes": None,
        "reasons": [{"code": "PU_ERR", "text": text} for text in reasons]}}


def _qvalia(event: str, status: dict[str, str], **more: Any) -> dict[str, Any]:
    return {"eventId": "8b3e1a07-6c5d-5e4f-9a2b-7c8d9e0f1a2b", "eventType": event, "accountRegNo": "SE5560004755",
            "documentType": "Invoice", "direction": "outgoing", "integrationId": "6b928ef1",
            "status": {"event": "message-log/update", "deliveryMethod": "peppol", **status}, **more}


def _maventa(event: str, **more: str) -> dict[str, Any]:
    return {"event": f"DOCUMENTS.INVOICE.{event}", "company_id": "e05d", "event_timestamp": "2019-11-23T12:03:48+02:00",
            "event_data": {"invoice_id": "8354", "invoice_number": "1003", "destination": "PEPPOL", **more}}


def _storecove(event: str, details: str = "", group: str = "invoice") -> dict[str, Any]:
    return {"event_type": "document_submission", "event_group": group, "event": event, "v_delivery": True,
            "details": details, "response_document": None, "guid": "f4624435", "idempotencyGuid": "7305ebe5",
            "tenant_id": "YourTenantId"}


DELIVERED, REJECTED = NotificationType.DELIVERED, NotificationType.REJECTED
NOT_DELIVERED, OUTCOME = NotificationType.NOT_DELIVERED, NotificationType.OUTCOME


@pytest.mark.parametrize("key, payload, kind, provider_id, reason", [
    ("b2brouter", _b2brouter("registered"), DELIVERED, "85373", None),
    ("b2brouter", _b2brouter("accepted"), OUTCOME, "85373", None),
    ("b2brouter", _b2brouter("refused", "Prix unitaire erroné", "TVA"), REJECTED, "85373", "Prix unitaire erroné; TVA"),
    ("qvalia", _qvalia("document_delivery", {"status": "processed"}), DELIVERED, "6b928ef1", None),
    ("qvalia", _qvalia("document_error", {"status": "error"}, error="Peppol validation failed"),
     NOT_DELIVERED, "6b928ef1", "Peppol validation failed"),
    ("maventa", _maventa("DELIVERED"), DELIVERED, "8354", None),
    ("maventa", _maventa("DELIVERY_CONFIRMED"), DELIVERED, "8354", None),
    ("maventa", _maventa("FAILED", error_message="Error that happened"), NOT_DELIVERED, "8354", "Error that happened"),
    ("storecove", _storecove("succeeded"), DELIVERED, "f4624435", None),
    ("storecove", _storecove("under_query", "Numero d'ordine assente"), DELIVERED, "f4624435",
     "Numero d'ordine assente"),
    ("storecove", _storecove("accepted"), OUTCOME, "f4624435", None),
    ("storecove", _storecove("rejected", "Prezzo errato"), REJECTED, "f4624435", "Prezzo errato"),
    ("storecove", _storecove("failed"), NOT_DELIVERED, "f4624435", None),
    ("storecove", _storecove("no_action_taken"), NOT_DELIVERED, "f4624435", None),
])
def test_a_notification_says_what_happened_to_which_document_and_why(key, payload, kind, provider_id, reason):
    note = _read(key, payload)
    assert (note.type, note.provider_id, note.message) == (kind, provider_id, reason)
    assert note.positive is (kind is not REJECTED) and note.raw == payload


@pytest.mark.parametrize("key, payload", [
    # Un passo intermedio non è un esito.
    ("b2brouter", _b2brouter("sent")),
    ("b2brouter", _b2brouter("annotated")),
    ("qvalia", _qvalia("document_delayed", {"status": "delayed"})),
    ("qvalia", _qvalia("new_document", {})),
    ("storecove", _storecove("cleared")),
    # Un altro oggetto: il registro fiscale, un documento ricevuto, la risposta mandata a un fornitore.
    ("b2brouter", _b2brouter("registered", code="ledger.state_change")),
    ("qvalia", _qvalia("document_delivery", {"status": "processed"}) | {"direction": "incoming"}),
    ("maventa", _maventa("RECEIVED")),
    ("storecove", _storecove("succeeded", group="invoice_response")),
    ("storecove", {"event_type": "received_document", "event_group": "invoice", "event": "received",
                   "document_guid": "f4624435", "processing_notes": [], "tenant_id": "YourTenantId",
                   "parseable": True}),
])
def test_what_is_not_the_outcome_of_a_sent_document_is_not_read_as_one(key, payload):
    assert _read(key, payload) is None


def test_who_is_understood_when_it_notifies_says_so():
    read = {key for key, preset in PRESETS.items() if preset.extra.get("notification_status_field")}
    assert read == {key for key, preset in PRESETS.items() if "notify" in preset.supports} == {
        "b2brouter", "qvalia", "maventa", "storecove", "galaxygw", "tickstar"}


@pytest.mark.parametrize("key", ["storecove", "billit"])
def test_a_status_nobody_publishes_is_not_asked_for(key):
    """Storecove manda notifiche, Billit risponde all'invio: una chiamata per rileggere lo stato non c'è."""
    wire = ScriptedWire()
    transport = transport_for_provider(key, wire=wire, environment="sandbox", **CREDENTIALS[key])
    found = asyncio.run(transport.fetch_status("f4624435"))
    assert (found.status, found.provider_id, wire.seen) == ("unknown", "f4624435", [])
    assert found.message


def _read(key: str, payload: dict[str, Any]) -> Any:
    transport = transport_for_provider(key, wire=ScriptedWire(), environment="sandbox", **CREDENTIALS[key])
    return transport.parse_notification(payload)


@pytest.mark.parametrize("key, header, field, payload", [
    ("b2brouter", "X-B2Brouter-Signature", "s", _b2brouter("registered")),
    ("qvalia", "X-Qvalia-Signature", "v1", _qvalia("document_delivery", {"status": "processed"})),
    ("billit", "Billit-Signature", "s", {"UpdatedEntityID": 1127664, "UpdatedEntityType": "Message"}),
])
def test_a_notification_is_verified_as_the_provider_documents(key, header, field, payload):
    """HMAC-SHA256 di «istante.corpo», in esadecimale, nell'intestazione ``t=…,<campo>=…``.
    Per Billit: https://docs.billit.be/docs/verify-signature."""
    body, stamp = json.dumps(payload).encode(), str(int(WHEN.timestamp()))
    digest = hmac.new(b"segreto", stamp.encode() + b"." + body, hashlib.sha256).hexdigest()
    signed = {header: f"t={stamp},{field}={digest}"}
    found = verify_webhook(key, body=body, headers=signed, secret="segreto", now=WHEN)
    assert found.json() == payload and found.signed_at == WHEN
    with pytest.raises(WebhookRejected):
        verify_webhook(key, body=body + b" ", headers=signed, secret="segreto", now=WHEN)
