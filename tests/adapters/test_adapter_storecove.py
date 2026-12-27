"""Storecove: chi emette, la coda degli avvisi, le prove di un invio, le risposte.

La pagina, letta il 2026-12-26:
https://web.archive.org/web/20260716232240/https://www.storecove.com/docs/. Gli avvisi sono quelli dei
§3.3.4 e §3.4.2, la prova di un'autorità quella dell'AEAT; le altre risposte sono scritte dalle
tabelle dei campi (§5.1.8, §5.2.43, §5.2.45, §5.2.46, §5.2.53, §5.2.57, §5.2.102, §5.2.108, §5.2.109).
"""
from __future__ import annotations

import asyncio
import base64
import json
from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import httpx
import pytest

from einvoice import Address, Party, Payment, get_renderer
from einvoice.errors import (
    CredentialsRejected,
    DocumentRejected,
    NotSupported,
    OutcomeUnknown,
    ProviderConfigError,
    ProviderError,
)
from einvoice.mock import MockClock
from einvoice.simulator import simulated_wire
from einvoice.transport import transport_for_provider
from einvoice.transport.adapters.storecove import StorecoveTransport
from einvoice.transport.base import TransportConfig
from einvoice.transport.generic_hub import GenericHubTransport
from einvoice.transport.registry import get_transport
from wire_tools import ScriptedWire, lost, ok, sale

DOCUMENT, NOTICE = "f4624435-7fc4-4fc2-9379-dcb641d593dc", "0b9c1a52-6a1d-4b0f-9a55-3c1f0c7f2a10"
SENT = "c65d43d1-4b44-40a9-8926-6743f9fc90b2"
#: §3.4.2, «Received Document Webhook».
RECEIVED = {"event_type": "received_document", "event_group": "invoice", "event": "received",
            "document_guid": DOCUMENT, "processing_notes": [], "tenant_id": "YourTenantId", "parseable": True}
FAILED = {"event_type": "received_document", "event_group": "unknown", "event": "failed",
          "receive_guid": "d9d395f8-771d-4b93-b0a5-11e9a7d7d6f5", "document_guid": None,
          "processing_notes": [{"noted_at": "2023-10-18 10:24:08+00:00", "note": "Processing started"}],
          "tenant_id": "YourTenantId"}
#: §3.3.4, «Webhooks for Sending».
OUTCOME = {"event_type": "document_submission", "event_group": "invoice", "event": "succeeded", "v_delivery": True,
           "details": "", "response_document": None, "guid": SENT,
           "idempotencyGuid": "7305ebe5-9a39-4981-9f98-c64e340f2886", "tenant_id": "YourTenantId"}
FILE = "https://files.storecove.example/d/1?sig=abc"


def run(work: Any) -> Any:
    return asyncio.run(work)


def _raw(content: bytes = b"", status: int = 200) -> httpx.Response:
    """Una risposta che non è in JSON: un file, o niente."""
    return httpx.Response(status, content=content)


def hub(wire: Any, **config: Any) -> StorecoveTransport:
    found = transport_for_provider("storecove", wire=wire, **{
        "environment": "production", "api_key": "chiave", "company_id": "100000", **config})
    assert isinstance(found, StorecoveTransport)
    return found


def _queued(payload: Any, key: str = NOTICE) -> Any:
    return ok({"guid": key, "body": json.dumps(payload)})


async def _all(received: Any) -> list[Any]:
    return [document async for document in received]


# ── l'invio ────────────────────────────────────────────────────────────────


def test_the_company_is_the_legal_entity():
    """§5.2.45: «Either legalEntityId or forDocumentGuid is mandatory», un numero."""
    document = sale(renderer="ubl")
    wire = ScriptedWire(ok({"guid": SENT}))
    assert run(hub(wire).transmit(*document)).provider_id == SENT
    body = wire.body()
    assert body.pop("idempotencyGuid") and body == {"legalEntityId": 100000, "document": {
        "documentType": "invoice", "rawDocumentData": {
            "parseStrategy": "ubl", "document": base64.b64encode(document[0].content).decode()}}}


@pytest.mark.parametrize("company", [None, "IT01234567897"])
def test_without_the_legal_entity_nothing_leaves(company):
    wire = ScriptedWire()
    with pytest.raises((ProviderError, ProviderConfigError), match="company_id") as caught:
        run(hub(wire, company_id=company).transmit(*sale(renderer="ubl")))
    assert wire.seen == [] and not isinstance(caught.value, OutcomeUnknown)


def test_a_refusal_says_the_field():
    """§5.2.53: un 422 è un elenco di ``source`` e ``details``."""
    wire = ScriptedWire(ok([{"source": "legalEntityId", "details": "can't be blank"}], 422))
    with pytest.raises(DocumentRejected, match="can't be blank"):
        run(hub(wire).transmit(*sale(renderer="ubl")))


# ── la coda ────────────────────────────────────────────────────────────────


def test_the_invoice_in_front_of_the_queue():
    wire = ScriptedWire(_queued(RECEIVED))
    page = run(hub(wire).list_received())
    assert wire.calls == ["GET /api/v2/webhook_instances/"]
    assert wire.seen[0].headers["authorization"] == "Bearer chiave"
    document, = page.documents
    assert (document.provider_id, document.received_at, document.raw) == (f"{DOCUMENT}/{NOTICE}", None, RECEIVED)
    assert page.next is None and "una voce per volta" in page.message


def test_an_empty_queue_is_a_204():
    """§5.1.8: «When a 204 is received, the queue is empty»."""
    transport = hub(ScriptedWire(_raw(status=204), _raw(status=204)))
    assert run(transport.list_received()).documents == [] and run(transport.next_notice()) is None


def test_the_file_and_the_notice_have_their_own_identifiers():
    content = sale(renderer="ubl")[0].content
    wire = ScriptedWire(ok({"direction": "in", "guid": DOCUMENT, "legalEntityId": 100000,
                            "original": base64.b64encode(content).decode()}), _raw(status=204))
    transport = hub(wire)
    document = run(transport.fetch_received(f"{DOCUMENT}/{NOTICE}"))
    assert (document.provider_id, document.content, document.filename) == (
        f"{DOCUMENT}/{NOTICE}", content, f"{DOCUMENT}.xml")
    assert "original" not in document.raw
    run(transport.confirm_received(document.provider_id))
    assert wire.calls == [f"GET /api/v2/received_documents/{DOCUMENT}/original",
                          f"DELETE /api/v2/webhook_instances/{NOTICE}"]


def test_an_original_written_as_it_is():
    """«Process this as a blob»: il tipo del campo è un testo."""
    content = sale(renderer="ubl")[0].content
    wire = ScriptedWire(ok({"guid": DOCUMENT, "original": content.decode("utf-8")}))
    assert run(hub(wire).fetch_received(DOCUMENT)).content == content


def test_every_invoice_is_taken_one_at_a_time():
    content = base64.b64encode(sale(renderer="ubl")[0].content).decode()
    second = {**RECEIVED, "document_guid": "seconda"}
    wire = ScriptedWire(_queued(RECEIVED), ok({"original": content}), _raw(status=204),
                        _queued(second, "avviso-2"), ok({"original": content}), _raw(status=204), _raw(status=204))
    found = run(_all(hub(wire).received(confirm=True)))
    assert [one.provider_id for one in found] == [f"{DOCUMENT}/{NOTICE}", "seconda/avviso-2"]
    assert [call.partition("/api/v2")[2] for call in wire.calls if call.startswith("DELETE")] == [
        f"/webhook_instances/{NOTICE}", "/webhook_instances/avviso-2"]


def test_an_outcome_in_front_is_never_taken_for_an_empty_queue():
    """Le fatture stanno dietro: «non è arrivato niente» sarebbe falso."""
    wire = ScriptedWire(_queued(OUTCOME))
    with pytest.raises(ProviderError, match="next_notice") as caught:
        run(_all(hub(wire).received(confirm=True)))
    assert caught.value.raw == OUTCOME and wire.calls == ["GET /api/v2/webhook_instances/"]


def test_the_notices_are_read_in_order():
    wire = ScriptedWire(_queued(OUTCOME), _raw(status=204), _queued(RECEIVED), _raw(status=204))
    transport = hub(wire)
    outcome = run(transport.next_notice())
    told = transport.parse_notification(outcome.payload)
    assert outcome.provider_id == f"/{NOTICE}" and told is not None and transport.parse_received(outcome.payload) is None
    run(transport.confirm_received(outcome.provider_id))
    arrived = run(transport.next_notice())
    assert transport.parse_received(arrived.payload).provider_id == DOCUMENT
    assert transport.parse_notification(arrived.payload) is None
    assert wire.calls[1] == f"DELETE /api/v2/webhook_instances/{NOTICE}"


def test_a_document_that_storecove_could_not_read_is_shown_and_stays():
    wire = ScriptedWire(_queued(FAILED))
    document, = run(_all(hub(wire).received(confirm=True)))
    assert document.provider_id == f"/{NOTICE}" and "processing_notes" in document.problem
    assert document.raw == FAILED and wire.calls == ["GET /api/v2/webhook_instances/"]


@pytest.mark.parametrize("body", [{"guid": NOTICE, "body": "non è JSON"}, {"guid": NOTICE, "body": "[1]"},
                                  {"guid": NOTICE}, {"body": json.dumps(RECEIVED)}, {}])
def test_a_notice_that_cannot_be_read_is_an_error(body):
    with pytest.raises(ProviderError, match="non si legge"):
        run(hub(ScriptedWire(ok(body))).list_received())


def test_who_is_called_by_storecove_has_nothing_to_remove():
    """L'avviso mandato a un indirizzo dell'applicazione porta solo il documento."""
    wire = ScriptedWire()
    transport = hub(wire)
    arrived = transport.parse_received(RECEIVED)
    assert arrived is not None and arrived.provider_id == DOCUMENT
    run(transport.confirm_received(arrived.provider_id))
    assert wire.seen == []


# ── le prove ───────────────────────────────────────────────────────────────


def _proof(network: str, documents: list[dict[str, str]], **evidence: Any) -> dict[str, Any]:
    return {"guid": SENT, "sender": "0106:60881119", "receiver": "0208:0759529202", "documents": documents,
            "evidence": evidence, "network": network}


def test_the_delivery_on_the_network_and_the_file_that_left():
    """§5.2.46: l'XML dell'access point che ha ricevuto, e il documento a un indirizzo che scade."""
    content = sale(renderer="ubl")[0].content
    told = _proof("peppol", [{"document": FILE, "expires_at": "2025-11-05 12:20:41+00:00",
                              "mime_type": "application/xml"}],
                  message_id="busta-1", receiving_accesspoint="POP000001", xml="<Receipt/>")
    wire = ScriptedWire(ok(told), _raw(content), _raw(status=404))
    receipt, summary, original = run(hub(wire).fetch_evidence(SENT))
    assert wire.calls == [f"GET /api/v2/document_submissions/{SENT}/evidence/sending", "GET /d/1",
                          f"GET /api/v2/document_submissions/{SENT}/evidence/clearing"]
    assert str(wire.seen[1].url) == FILE and "authorization" not in wire.seen[1].headers
    assert (receipt.kind, receipt.content, receipt.filename) == ("delivery", b"<Receipt/>", f"{SENT}-sending.xml")
    assert (summary.kind, summary.filename) == ("delivery", f"{SENT}-sending.json")
    assert json.loads(summary.content) == {name: value for name, value in told.items() if name != "documents"}
    assert (original.kind, original.content) == ("original", content)
    assert not [one for one in (receipt, summary, original) if "sig=abc" in str(one.raw)]


def test_the_clearing_of_an_authority():
    """L'esempio dell'AEAT, dove per l'invio non c'è una prova."""
    told = {"guid": SENT, "sender": "9920:ESB99999999", "receiver": "AEAT",
            "documents": [{"mime_type": "application/pdf", "document": FILE, "expires_at": "2025-11-05 12:20:41+00:00"}],
            "evidence": {"tax_authority_deep_link": "https://prewww2.aeat.es/wlpl/TIKE-CONT/ValidarQR?nif=B53625547"},
            "network": "es-aeat-verifactu"}
    wire = ScriptedWire(_raw(status=404), ok(told), _raw(b"%PDF-1.4"))
    summary, original = run(hub(wire).fetch_evidence(SENT))
    assert (summary.kind, summary.filename) == ("receipt", f"{SENT}-clearing.json")
    assert summary.raw["evidence"] == told["evidence"]
    assert (original.kind, original.content) == ("original", b"%PDF-1.4")


def test_an_email_has_its_summary_and_not_the_whole_message():
    """§5.2.46: «the raw email in RFC822 format is also included»."""
    told = _proof("email", [{"document": FILE, "mime_type": "message/rfc822"}], message_id="<1@x>",
                  smtp_response="250 OK", timestamp="2025-11-05T12:20:41+00:00")
    wire = ScriptedWire(ok(told), _raw(status=404))
    summary, = run(hub(wire).fetch_evidence(SENT))
    assert summary.at == datetime(2025, 11, 5, 12, 20, 41, tzinfo=UTC) and len(wire.seen) == 2
    assert json.loads(summary.content)["evidence"]["smtp_response"] == "250 OK"


def test_without_a_proof_the_list_is_empty():
    assert run(hub(ScriptedWire(_raw(status=404), _raw(status=404))).fetch_evidence(SENT)) == []


@pytest.mark.parametrize("answer, kind", [(_raw(status=401), CredentialsRejected), (ok({"x": 1}), ProviderError)])
def test_an_answer_without_a_proof_is_not_an_empty_list(answer, kind):
    with pytest.raises(kind):
        run(hub(ScriptedWire(answer)).fetch_evidence(SENT))


def test_a_file_that_expired_does_not_show_its_address():
    told = _proof("peppol", [{"document": FILE, "mime_type": "application/xml"}], message_id="busta-1")
    with pytest.raises(ProviderError, match="non si scarica") as caught:
        run(hub(ScriptedWire(ok(told), _raw(status=403))).fetch_evidence(SENT))
    assert "sig=abc" not in f"{caught.value}{caught.value.raw}" and not isinstance(caught.value, CredentialsRejected)


# ── le risposte ────────────────────────────────────────────────────────────


def test_an_invoice_is_refused_with_its_reason():
    """«the invoice was rejected (RE) with reason "REF"» (§3.3.3)."""
    wire = ScriptedWire(ok({"guid": "risposta"}))
    run(hub(wire).send_response(f"{DOCUMENT}/{NOTICE}", "refused", reason="REF", note="Ordine assente",
                                on=date(2026, 12, 24)))
    assert wire.calls == ["POST /api/v2/document_submissions"]
    assert wire.body() == {"forDocumentGuid": DOCUMENT, "document": {
        "documentType": "invoice_response", "invoiceResponse": {
            "responseCode": "RE", "note": "Ordine assente", "effectiveDate": "2026-12-24", "clarifications": [
                {"clarificationCode": "REF", "clarificationCodeType": "OPStatusReason",
                 "clarification": "Ordine assente"}]}}}


@pytest.mark.parametrize("response, code", [("acknowledged", "AB"), ("in_process", "IP"), ("accepted", "AP"),
                                            ("paid", "PD")])
def test_an_answer_that_needs_no_reason(response, code):
    wire = ScriptedWire(ok({"guid": "risposta"}))
    run(hub(wire).send_response(DOCUMENT, response, on=date(2026, 12, 24)))
    assert wire.body()["document"]["invoiceResponse"] == {"responseCode": code, "effectiveDate": "2026-12-24"}


def test_an_action_comes_from_its_own_list():
    """https://docs.peppol.eu/poacc/upgrade-3/codelist/OPStatusAction/"""
    wire = ScriptedWire(ok({"guid": "risposta"}))
    run(hub(wire).send_response(DOCUMENT, "under_query", reason="NIN"))
    assert wire.body()["document"]["invoiceResponse"]["clarifications"] == [
        {"clarificationCode": "NIN", "clarificationCodeType": "OPStatusAction"}]


@pytest.mark.parametrize("response, reason", [("refused", ""), ("under_query", ""), ("partly_accepted", ""),
                                              ("refused", "PREZZO"), ("boh", "")])
def test_a_reason_peppol_does_not_know_does_not_leave(response, reason):
    wire = ScriptedWire()
    with pytest.raises(ValueError):
        run(hub(wire).send_response(DOCUMENT, response, reason=reason))
    assert wire.seen == []


def test_a_french_invoice_is_declared_collected(monkeypatch):
    """§5.2.45, §5.2.102 e §6.1.8, «Encaissement (Encaissée)». A Parigi è già il giorno dopo."""
    monkeypatch.setattr(StorecoveTransport, "_now", lambda self: datetime(2026, 12, 26, 23, 30, tzinfo=UTC))
    wire = ScriptedWire(lost(), ok({"guid": "incasso"}), ok({"guid": "un altro"}))
    with pytest.raises(ProviderError):
        run(hub(wire).send_response(SENT, "collected"))
    run(hub(wire).send_response(SENT, "collected", on=date(2026, 12, 27)))
    run(hub(wire).send_response(DOCUMENT, "collected"))
    assert wire.calls == ["POST /api/v2/document_submissions"] * 3
    first, again, other = (json.loads(request.content) for request in wire.seen)
    key = first.pop("idempotencyGuid")
    assert first == {"forDocumentSubmissionGuid": SENT, "document": {
        "documentType": "payment_received_notification", "paymentReceivedNotification": {"mode": "auto"}}}
    # Chi non ha avuto risposta riprova, e l'incasso resta uno.
    assert len(key) == 36 and again == {**first, "idempotencyGuid": key} and other["idempotencyGuid"] != key


@pytest.mark.parametrize("told", [{"amount": Decimal("50")}, {"on": date(2026, 11, 30)}])
def test_a_part_or_another_day_is_not_declared(told):
    """Storecove prende gli importi dalla fattura: una parte passerebbe per il tutto."""
    wire = ScriptedWire()
    with pytest.raises(NotSupported, match="vale per tutta la fattura"):
        run(hub(wire).send_response(SENT, "collected", **told))
    assert wire.seen == []


@pytest.mark.parametrize("key, response", [(DOCUMENT, "accepted"), (SENT, "collected")])
@pytest.mark.parametrize("told", [b"<!doctype html><html><body>Maintenance</body></html>", b"", b"{}"],
                         ids=["page", "nothing", "empty"])
def test_an_answer_that_left_has_its_guid(key, response, told):
    """``DocumentSubmissionResult`` (§5.2.49). Una pagina di manutenzione risponde 200, e non è un sì."""
    with pytest.raises(ProviderError, match="non si sa se la risposta è arrivata") as unsure:
        run(hub(ScriptedWire(_raw(told))).send_response(key, response))
    assert not isinstance(unsure.value, OutcomeUnknown)


def test_an_answer_lost_is_not_an_invoice_that_may_have_left():
    with pytest.raises(ProviderError) as caught:
        run(hub(ScriptedWire(lost())).send_response(DOCUMENT, "accepted"))
    assert not isinstance(caught.value, OutcomeUnknown)


# ── chi scrive come prima ──────────────────────────────────────────────────


def test_the_form_of_0_12_sends_as_before_and_has_the_queue():
    wire = ScriptedWire(ok({"guid": SENT}), _queued(RECEIVED))
    transport = get_transport("hub", TransportConfig(name="storecove", sandbox=False, api_key="chiave",
                                                     company_id="100000", wire=wire))
    assert run(transport.transmit(*sale(renderer="ubl"))).provider_id == SENT
    assert set(wire.body()) == {"document", "idempotencyGuid"}
    assert len(run(transport.list_received()).documents) == 1


def test_who_writes_the_path_keeps_the_configurable_hub():
    content = sale(renderer="ubl")[0].content
    wire = ScriptedWire(ok({"original": base64.b64encode(content).decode()}), _raw(status=204), _queued(RECEIVED))
    found = transport_for_provider("storecove", environment="production", api_key="k", company_id="1", wire=wire,
                                   extra={"upload_path": "/mio"})
    assert type(found) is GenericHubTransport
    assert run(found.fetch_received(DOCUMENT)).content == content
    assert run(found.list_received()).documents == []
    with pytest.raises(ProviderError):  # la voce la sa aprire solo l'adattatore: niente va perso
        run(found.list_received())


# ── col simulatore ─────────────────────────────────────────────────────────


def _simulated(scenario: str = "delivered") -> tuple[StorecoveTransport, Any]:
    wire = simulated_wire("storecove", scenario=scenario, clock=MockClock(datetime(2026, 12, 26, 9, 30, tzinfo=UTC)))
    return hub(wire, environment="simulator"), wire


def _sent(transport: StorecoveTransport, number: str) -> Any:
    _, invoice = sale(number, renderer="ubl")
    invoice = replace(invoice, payments=[Payment(due_date=date(2027, 1, 31))])
    return run(transport.transmit(get_renderer("ubl").render(invoice), invoice))


def test_the_whole_queue_with_the_simulator():
    """Gli esiti e le fatture nella stessa coda, come nell'esempio di ``next_notice``."""
    transport, wire = _simulated("accepted")
    sent = _sent(transport, "2026/0101")
    wire.arrive(sale("F-1", renderer="ubl")[0].content)

    async def everything() -> tuple[list[str], list[str]]:
        outcomes, numbers = [], []
        while (notice := await transport.next_notice()) is not None:
            if (outcome := transport.parse_notification(notice.payload)) is not None:
                assert notice.payload["guid"] == sent.provider_id
                outcomes.append(outcome.type.value)
            elif (arrived := transport.parse_received(notice.payload)) is not None:
                numbers.append((await transport.fetch_received(arrived.provider_id)).invoices()[0].number)
            await transport.confirm_received(notice.provider_id)
        return outcomes, numbers

    outcomes, numbers = run(everything())
    assert outcomes and len(numbers) == 2 and "F-1" in numbers
    assert run(transport.list_received()).documents == []


def test_an_outcome_hides_the_invoices_until_someone_removes_it():
    transport, wire = _simulated()
    run(_all(transport.received(confirm=True)))  # la fattura d'esempio
    _sent(transport, "2026/0102")
    arrival = wire.arrive(sale("F-2", renderer="ubl")[0].content, at=datetime(2026, 12, 26, 9, 31, tzinfo=UTC))
    with pytest.raises(ProviderError, match="next_notice"):
        run(transport.list_received())
    while (notice := run(transport.next_notice())) is not None and notice.provider_id.startswith("/"):
        run(transport.confirm_received(notice.provider_id))
    assert [one.provider_id for one in run(transport.list_received()).documents] == [arrival.key]


def test_the_proofs_with_the_simulator():
    transport, _wire = _simulated()
    sent = _sent(transport, "2026/0103")
    proofs = run(transport.fetch_evidence(sent.provider_id))
    assert [one.kind for one in proofs] == ["delivery", "delivery", "original"]
    assert b"2026/0103" in proofs[2].content
    transport, _wire = _simulated("not_delivered")
    assert run(transport.fetch_evidence(_sent(transport, "2026/0104").provider_id)) == []


def test_the_answers_with_the_simulator():
    transport, wire = _simulated()
    arrival = wire.arrive(sale("F-3", renderer="ubl")[0].content)
    run(transport.send_response(arrival.key, "refused", reason="PRI", note="Prezzo diverso"))
    assert arrival.responses == [{"word": "RE", "reason": "PRI", "note": "Prezzo diverso"}]
    with pytest.raises(ProviderError, match="sconosciuto"):
        run(transport.send_response("mai-visto", "accepted"))


def test_an_invoice_is_collected_once_and_only_in_france():
    transport, wire = _simulated()
    seller = Party(name="Exemple SA", vat_number="FR40303265045", registration_number="303 265 045", country_code="FR",
                   address=Address("Rue 1", "75001", "Paris", country="FR"))
    invoice = replace(sale("F-2026-1", renderer="ubl")[1], seller=seller, payments=[Payment(due_date=date(2027, 1, 31))])
    french = run(transport.transmit(get_renderer("ubl").render(invoice), invoice))
    run(transport.send_response(french.provider_id, "collected"))
    assert wire.document(french.provider_id).notes["responses"] == [{"word": "payment_received_notification"}]
    with pytest.raises(ProviderError, match="già usato"):
        run(transport.send_response(french.provider_id, "collected"))
    for key in (_sent(transport, "2026/0105").provider_id, wire.arrivals[0].key.partition("/")[0]):
        with pytest.raises(ProviderError, match="francese inviata"):
            run(transport.send_response(key, "collected"))


def test_the_simulator_refuses_what_storecove_would():
    transport, _wire = _simulated()
    with pytest.raises(ProviderError):
        run(transport.fetch_received("mai-visto"))
    with pytest.raises(ProviderError):
        run(transport.confirm_received("mai/visto"))
    written = {"legalEntityId": "100000", "document": {"documentType": "invoice",
                                                       "rawDocumentData": {"parseStrategy": "ubl"}}}
    transport = hub(simulated_wire("storecove"), environment="simulator", extra={"extra_fields": written})
    with pytest.raises(DocumentRejected, match="legalEntityId"):  # un testo al posto del numero
        run(transport.transmit(*sale(renderer="ubl")))
