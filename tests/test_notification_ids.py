"""Di quale invio parla una notifica: ``Notification.provider_id`` è
l'identificativo dato da ``transmit``, oppure ``None``. Uno sbagliato farebbe
segnare come respinta la fattura di un altro."""
import sys
from pathlib import Path

import pytest

from einvoice.enums import NotificationType
from einvoice.errors import ProviderConfigError
from einvoice.transport import TransportConfig, get_transport
from einvoice.transport.generic_hub import GenericHubTransport

sys.path.insert(0, str(Path(__file__).parent / "simulator"))
from sim_tools import PROVIDERS, send, simulated

#: Il cui messaggio dice sempre quale invio è, nella forma documentata.
NAMED = {"aruba", "b2brouter", "openapi_it", "sdicoop"}


@pytest.mark.parametrize("key", PROVIDERS)
def test_a_notification_never_names_another_document(key):
    transport, wire = simulated(key)
    result = send(transport, key)
    if not hasattr(wire, "webhooks"):
        return
    notes = [transport.parse_notification(hook.payload) for hook in wire.webhooks()]
    assert {note.provider_id for note in notes if note} <= {result.provider_id, None}
    if key in NAMED:
        assert [note.provider_id for note in notes if note] == [result.provider_id]


# ── dove lo mette ogni fornitore ───────────────────────────────────────────


def _hub(**extra):
    return GenericHubTransport(TransportConfig(
        name="prova", base_url="https://api.fornitore.example", api_key="chiave",
        environment="production", extra=extra))


def _read(note):
    return (note.type, note.positive, note.provider_id, note.sdi_id, note.message) if note else None


FEA = {"notification_status_field": "fattura.sdi_stato", "notification_id_field": "fattura.id",
       "notification_match": {"event": "fattura-aggiornamento"},
       "sdi_id_field": "sdi_identificativo", "message_field": "sdi_messaggio",
       "status_map": {"CONS": "delivered", "ERRO": "rejected", "ACCE": "accepted"}}
#: https://www.fattura-elettronica-api.it/documentazione/, letta il 2026-12-26.
FEA_NOTICE = {"id": 1234, "ricezione": 0, "sdi_identificativo": 99, "sdi_messaggio": "00404 duplicata"}
MAVENTA = {"notification_status_field": "event", "notification_id_field": "event_data.invoice_id",
           "status_map": {"DOCUMENTS.INVOICE.DELIVERED": "delivered", "DOCUMENTS.INVOICE.FAILED": "rejected"}}


@pytest.mark.parametrize("extra, payload, expected", [
    (FEA, {"event": "fattura-aggiornamento", "fattura": {**FEA_NOTICE, "sdi_stato": "ERRO"}},
     (NotificationType.REJECTED, False, "1234", "99", "00404 duplicata")),
    (FEA, {"event": "fattura-aggiornamento", "fattura": {**FEA_NOTICE, "sdi_stato": "ACCE"}},
     (NotificationType.OUTCOME, True, "1234", "99", "00404 duplicata")),
    # Una fattura ricevuta ha la stessa forma: il suo stato non è un esito nostro.
    (FEA, {"event": "fattura-ricezione", "fattura": {**FEA_NOTICE, "ricezione": 1, "sdi_stato": "CONS"}}, None),
    (MAVENTA, {"event": "DOCUMENTS.INVOICE.DELIVERED", "event_data": {"invoice_id": "u-1"}},
     (NotificationType.DELIVERED, True, "u-1", None, None)),
    (MAVENTA, {"event": "DOCUMENTS.INVOICE.RECEIVED", "event_data": {"invoice_id": "u-1"}}, None),
    ({"notification_status_field": "data.object.e_invoicing.status", "notification_id_field": "data.object.id",
      "status_map": {"refused": "rejected"}},
     {"id": "evt_1", "type": "customer_invoice.e_invoicing", "status": "delivered",
      "data": {"object": {"id": 555001, "e_invoicing": {"status": "refused"}}}},
     (NotificationType.REJECTED, False, "555001", None, None)),
], ids=["scartata", "accettata", "ricevuta", "maventa", "maventa-passiva", "pennylane"])
def test_the_provider_says_where_the_outcome_and_the_document_are(extra, payload, expected):
    assert _read(_hub(**extra).parse_notification(payload)) == expected


@pytest.mark.parametrize("field, payload, said", [
    ("event_data.error_message", {"event_data": {"error_message": "Receiver unknown"}, "message": "evento"},
     "Receiver unknown"),
    ("data.reasons.text", {"data": {"reasons": [{"text": "Riga 1"}, {"text": "Riga 2"}, {"text": "Riga 1"}]}},
     "Riga 1; Riga 2"),
    ("details", {"message": "evento"}, "evento"),
], ids=["campo", "elenco", "assente"])
def test_the_reason_is_where_the_provider_puts_it(field, payload, said):
    """https://documentation.maventa.com/integration-guide/integration-tools/webhooks/ e
    https://docs.b2brouter.net/en/developers/essential-guides/webhooks/."""
    hub = _hub(notification_status_field="state", notification_message_field=field, message_field="altrove")
    assert hub.parse_notification({"state": "rejected", **payload}).message == said


def test_where_the_place_is_documented_nothing_else_is_an_outcome():
    """``status`` alla radice può essere quello della consegna della notifica."""
    hub = _hub(notification_status_field="data.state")
    assert hub.parse_notification({"status": "rejected", "data": {"other": 1}}) is None
    assert hub.parse_notification({"status": "rejected", "data": {"state": "delivered"}}).positive


@pytest.mark.parametrize("payload, found", [
    ({"id": "evt-1", "status": "delivered"}, None),
    ({"id": "evt-1", "status": "delivered", "invoice_id": "D1"}, "D1"),
    ({"id": "evt-1", "status": "delivered", "data": {"documentId": "D1"}}, "D1"),
    ({"id": "evt-1", "status": "delivered", "invoice": {"id": 7}}, "7"),
])
def test_a_bare_id_is_the_one_of_the_event(payload, found):
    assert _hub().parse_notification(payload).provider_id == found
    assert _hub(id_field="id").parse_notification(payload).provider_id == found
    assert _hub(notification_id_field="id").parse_notification(payload).provider_id == "evt-1", "chi lo dice, sì"


def test_a_received_invoice_is_not_one_of_ours_for_aruba():
    aruba = get_transport("aruba", TransportConfig(
        name="aruba", username="utente", password="parola", environment="production"))
    notice = {"notifyType": "RC", "invoiceFileName": "IT01234567897_00001.xml.p7m", "inOut": "OUT"}
    assert aruba.parse_notification(notice).provider_id == "IT01234567897_00001.xml.p7m"
    received = aruba.parse_notification({**notice, "inOut": "IN"})
    assert received is None or received.provider_id is None


@pytest.mark.parametrize("knob", ["status_map", "notification_match"])
def test_a_map_that_is_not_one_stops_at_the_start(knob):
    with pytest.raises(ProviderConfigError, match=knob):
        _hub(**{knob: "event"})
