"""Le due forme piccole, che non hanno una documentazione pubblica: Peppol e Zucchetti."""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import date, timedelta

import pytest
from sim_tools import START, run, sale_for, send, simulated

from einvoice import DocumentReference, DocumentType, get_renderer
from einvoice.errors import CredentialsRejected, DocumentRejected
from einvoice.lifecycle import InvoiceState
from einvoice.mock import MockClock
from einvoice.simulator import simulated_wire
from einvoice.transport.base import TransportConfig
from einvoice.transport.registry import get_transport
from test_mock_environment import _eu, _it

# ── Peppol ─────────────────────────────────────────────────────────────────


def _access_point(scenario="auto", **extra):
    wire = simulated_wire("peppol", scenario=scenario)
    return get_transport("peppol", TransportConfig(name="peppol", wire=wire, extra=extra)), wire


def _to(country: str, **options):
    invoice = replace(_eu(country), **options)
    return get_renderer("ubl").render(invoice), invoice


@pytest.mark.parametrize(("scenario", "word", "status", "state"), [
    ("delivered", "delivered", "delivered", InvoiceState.DELIVERED),
    ("rejected", "rejected", "rejected", InvoiceState.REJECTED),
    ("not_delivered", "failed", "rejected", InvoiceState.REJECTED),
    ("unknown_recipient", "failed", "rejected", InvoiceState.REJECTED)])
def test_an_access_point_tells_the_way_of_a_message(scenario, word, status, state):
    transport, wire = _access_point(scenario, receiver_scheme="9930")
    result = run(transport.transmit(*_to("DE")))
    read = run(transport.fetch_status(result.provider_id))
    assert (read.sdi_status, read.status) == (word, status)
    last = transport.parse_notification(wire.webhooks()[-1].payload)
    assert last.target_state() is state


def test_a_delivery_tried_again_has_not_failed_yet():
    wire = simulated_wire("peppol", scenario="not_delivered", step=60, clock=MockClock(START))
    transport = get_transport("peppol", TransportConfig(name="peppol", wire=wire, extra={"receiver_scheme": "9930"}))
    result = run(transport.transmit(*_to("DE")))
    read = []
    for _step in range(3):
        read.append((run(transport.fetch_status(result.provider_id)).status, len(wire.webhooks())))
        wire.advance(minutes=1)
    assert read == [("pending", 0), ("pending", 0), ("rejected", 1)]


@pytest.mark.parametrize("country", ["DE", "BE", "AT", "FR"])
def test_the_message_goes_to_the_participant_written_in_the_invoice(country):
    transport, wire = _access_point()
    rendered, invoice = _to(country)
    run(transport.transmit(rendered, invoice))
    sent = json.loads(wire.log.of("send")[0].request_body)
    assert sent["receiver"] == ":".join(invoice.buyer.peppol_endpoint())


def test_a_participant_that_is_not_in_the_invoice_is_not_found():
    transport, wire = _access_point(receiver_scheme="0088")
    with pytest.raises(DocumentRejected, match="9930:DE136695976"):
        run(transport.transmit(*_to("DE")))
    assert wire.documents == []


def test_a_credit_note_says_it_is_one():
    transport, wire = _access_point(receiver_scheme="9930")
    earlier = DocumentReference("invoice", "106", date(2026, 12, 1))
    run(transport.transmit(*_to("DE", document_type=DocumentType.CREDIT_NOTE, references=[earlier])))
    assert json.loads(wire.log.of("send")[0].request_body)["documentTypeId"].endswith("CreditNote-2::CreditNote")


# ── Zucchetti ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize(("scenario", "public", "word", "status"), [
    ("delivered", False, "DELIVERED", "delivered"), ("not_delivered", False, "NOT_DELIVERED", "not_delivered"),
    ("rejected", False, "DISCARDED", "rejected"), ("accepted", True, "ACCEPTED", "accepted"),
    ("refused", True, "REJECTED", "rejected"), ("deadline_passed", True, "ACCEPTED", "accepted")])
def test_every_outcome_has_a_word_of_the_digital_hub(scenario, public, word, status):
    transport, wire = simulated("zucchetti", scenario)
    result = send(transport, "zucchetti", public=public)
    read = run(transport.fetch_status(result.provider_id))
    assert (read.sdi_status, read.status) == (word, status)
    assert read.sdi_id == wire.documents[0].network_id
    assert wire.webhooks() == [], "delle notifiche non c'è documentazione pubblica"


def test_the_key_can_travel_in_its_own_header():
    extra = {"auth_scheme": "apikey"}
    wire = simulated_wire("zucchetti", extra=extra, credentials={"api_key": "giusta"})
    good, bad = (get_transport("zucchetti", TransportConfig(name="zucchetti", api_key=key, extra=extra, wire=wire))
                 for key in ("giusta", "sbagliata"))
    with pytest.raises(CredentialsRejected):
        run(bad.transmit(*sale_for("zucchetti")))
    assert run(good.transmit(*sale_for("zucchetti"))).status == "submitted"
    assert "authorization" not in wire.log.exchanges[-1].request_headers
    assert len(wire.documents) == 1


def test_before_the_outcome_the_document_is_on_its_way():
    transport, wire = simulated("zucchetti", clock=MockClock(START.replace(year=2090)), step="nominal")
    result = send(transport, "zucchetti")
    assert run(transport.fetch_status(result.provider_id)).status == "pending"
    wire.advance(timedelta(days=1))
    assert run(transport.fetch_status(result.provider_id)).status == "delivered"


def test_a_file_without_a_name_gets_a_new_one_each_time():
    """SdI scarta un nome già usato: due file senza nome sono due nomi."""
    transport, wire = simulated("zucchetti")
    for number in ("1", "2"):
        invoice = replace(_it(), number=number)
        rendered = get_renderer("fatturapa").render(invoice)
        run(transport.transmit(replace(rendered, filename=""), invoice))
    assert len({document.submission.filename for document in wire.documents}) == 2
    assert not any(document.rejected for document in wire.documents)
