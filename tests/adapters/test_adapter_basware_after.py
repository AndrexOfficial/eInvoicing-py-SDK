"""Basware, Network API: ciò che viene dopo l'invio. Una coda sola porta gli esiti delle fatture mandate e l'annuncio di
quelle ricevute; ciò che si conferma ne esce. Il giro col simulatore sta in ``test_adapter_basware_simulated.py``.

Le notifiche, lette il 2026-12-26, sono quelle di
https://web.archive.org/web/20250117085442/https://network-developer.basware.com/api/ («API for Notifications v2»,
«Notification details»).
"""
from __future__ import annotations

import asyncio
import json
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import httpx
import pytest
from test_adapter_basware import API, BUM_ID, basware, failed
from test_adapter_basware_reading import PUBLISHED

from einvoice.enums import NotificationType
from einvoice.errors import CredentialsRejected, NotSupported, ProviderError
from einvoice.transport.adapters.basware import BaswareTransport, QueuedNotice
from wire_tools import ScriptedWire, ok

SENT, ACK = "7de91997-70de-51b8-84e1-41cc473eeee7", "7de91997-70de-51b8-84e1-41cc473ebeef"
#: Il documento ricevuto è quello dell'esempio di ``GET /v3/invoices/{bumId}``.
ARRIVED, TAKEN = "c6d7067f-eb67-4289-89ec-819446078a3a", "0c5b0a30-0b0c-4a0e-9d5e-5f1d6c1f7a11"

#: Le due notifiche dell'esempio, senza i collegamenti. La seconda parla di un anticipo su fattura, un servizio di
#: Basware: «BusinessReject» lì non dice che la fattura è stata rifiutata.
DELIVERED = {
    "resourceId": SENT, "notificationType": "BusinessDocument", "resourceType": "Invoice", "acknowledgementId": ACK,
    "responseCode": "TechnicalAccept", "responseType": "BCN:responsecode-v1", "actionCode": "Delivered",
    "actionType": "BCN:actioncode-v1",
    "additionalActionProperties": [{"name": "DeliveryMeansCode", "value": "ElectronicDelivery"}],
    "notificationCreated": "1334578485000", "description": "Document delivered successfully",
    "detailedDescription": "Document delivered"}
REPAYMENT = {
    "resourceId": "19757736-6ddb-47d3-8d35-79b3eb18c20a", "notificationType": "BusinessDocument",
    "resourceType": "Invoice", "acknowledgementId": "78a25143-68de-5131-a4e2-56756756eeee",
    "responseCode": "BusinessReject", "responseType": "BCN:responsecode-v1", "actionCode": "RepaymentFailed",
    "actionType": "BCN:actioncode-v1", "notificationCreated": "1334578587000", "description": "Repayment has failed"}
AT = datetime(2012, 4, 16, 12, 14, 45, tzinfo=UTC)


def run(work: Any) -> Any:
    return asyncio.run(work)


def notice(word: str, *, seconds: int = 0, bum_id: str = SENT, kind: str = "Invoice", **more: Any) -> dict[str, Any]:
    """Una notifica: ``seconds`` dopo quella dell'esempio."""
    return {**DELIVERED, "resourceId": bum_id, "resourceType": kind, "actionCode": word, "description": f"It is {word}",
            "acknowledgementId": f"{word}-{seconds}", "notificationCreated": str(1334578485000 + seconds * 1000),
            "detailedDescription": "", "additionalActionProperties": [], **more}


def arrival(number: int = 0, *, kind: str = "Invoice") -> dict[str, Any]:
    """L'annuncio di un documento ricevuto."""
    return notice("Received", seconds=number, bum_id=ARRIVED, kind=kind, responseCode="TechnicalInformation",
                  acknowledgementId=TAKEN if not number else f"{TAKEN[:-2]}{number:02d}")


def page(*notices: dict[str, Any], more: bool = False) -> httpx.Response:
    return ok({"hasMoreItems": more, "notifications": list(notices)})


def reader(*replies: Any, **routes: Any) -> tuple[BaswareTransport, ScriptedWire]:
    wire = ScriptedWire(*replies, routes=routes.get("routes"))
    return basware(wire), wire


# ── la coda ────────────────────────────────────────────────────────────────


def test_the_queue_is_read_without_taking_anything():
    transport, wire = reader(page(REPAYMENT, DELIVERED))
    found = run(transport.pending_notices())
    assert found == [QueuedNotice(f"{SENT}/{ACK}", DELIVERED),
                     QueuedNotice(f"{REPAYMENT['resourceId']}/{REPAYMENT['acknowledgementId']}", REPAYMENT)]
    request, = wire.seen
    assert (request.method, str(request.url)) == ("GET", f"{API}/v2/notifications?page=1&pageSize=1000")
    assert BUM_ID.fullmatch(request.headers["x-bw-request-id"]) and request.headers["accept"] == "application/json"


def test_the_pages_of_the_queue():
    transport, wire = reader(page(DELIVERED, more=True), page(REPAYMENT))
    assert len(run(transport.pending_notices())) == 2
    assert [request.url.params["page"] for request in wire.seen] == ["1", "2"]
    # Una pagina vuota chiude la coda, qualunque cosa dica: senza, non si finirebbe più.
    transport, wire = reader(page(DELIVERED, more=True), page(more=True))
    assert len(run(transport.pending_notices())) == 1 and len(wire.seen) == 2


def test_an_endless_queue_is_said():
    """Letta a metà, direbbe che un esito non c'è."""
    transport, wire = reader(routes={"GET /v2/notifications": page(DELIVERED, more=True)})
    with pytest.raises(ProviderError, match="più di 100000 notifiche"):
        run(transport.fetch_status(SENT))
    assert len(wire.seen) == 100


@pytest.mark.parametrize("reply", [ok({}), httpx.Response(200, text="<html/>"), ok({"notifications": 1})])
def test_an_answer_without_the_queue_is_not_an_empty_queue(reply):
    for ask in (BaswareTransport.pending_notices, BaswareTransport.list_received):
        with pytest.raises(ProviderError, match="non porta l'elenco"):
            run(ask(reader(reply)[0]))
    assert run(reader(ok({"hasMoreItems": False}))[0].pending_notices()) == []


# ── lo stato di una fattura mandata ────────────────────────────────────────


@pytest.mark.parametrize("word, status, kind, positive", [
    ("ReceivedForProcessing", "submitted", NotificationType.RECEIPT, True),
    ("DeliveryDelayed", "pending", NotificationType.RECEIPT, True),
    ("Delivered", "delivered", NotificationType.DELIVERED, True),
    ("Undelivered", "not_delivered", NotificationType.NOT_DELIVERED, True),
    ("InvalidContent", "rejected", NotificationType.REJECTED, True),
    ("DocumentAccepted", "accepted", NotificationType.OUTCOME, True),
    ("ReadyForPayment", "accepted", NotificationType.OUTCOME, True),
    ("TransferredToPayment", "accepted", NotificationType.OUTCOME, True),
    ("PaymentInitiated", "accepted", NotificationType.OUTCOME, True),
    ("Paid", "accepted", NotificationType.OUTCOME, True),
    ("DocumentRejected", "rejected", NotificationType.OUTCOME, False)])
def test_every_word_of_a_sent_invoice(word, status, kind, positive):
    told = notice(word, detailedDescription="Perché")
    found = run(reader(page(told))[0].fetch_status(SENT))
    assert (found.provider_id, found.status, found.sdi_status, found.message, found.raw) == (
        SENT, status, word, f"It is {word}: Perché", told)
    event = basware(ScriptedWire()).parse_notification(told)
    assert event is not None
    assert (event.type, event.positive, event.provider_id, event.at, event.message) == (
        kind, positive, SENT, AT, f"It is {word}: Perché")


@pytest.mark.parametrize("words, status", [
    (("ReceivedForProcessing", "Delivered"), "delivered"), (("DeliveryDelayed", "ReceivedForProcessing"), "submitted"),
    # «some interoperability channels may return a rejection after several days»
    (("Delivered", "InvalidContent"), "rejected"), (("DeliveryDelayed", "Undelivered", "Delivered"), "delivered"),
    # La risposta del cliente conta più della consegna, in qualunque ordine arrivino.
    (("DocumentAccepted", "Delivered"), "accepted"), (("DocumentRejected", "Delivered"), "rejected"),
    (("DocumentRejected", "DocumentAccepted"), "accepted"), (("DocumentAccepted", "Paid"), "accepted")])
def test_the_word_that_counts(words, status):
    told = [notice(word, seconds=number) for number, word in enumerate(words)]
    for listed in (told, told[::-1]):
        assert run(reader(page(*listed))[0].fetch_status(SENT)).status == status


def test_the_words_of_another_document_are_not_its_own():
    others = [notice("DocumentRejected", bum_id=ARRIVED), notice("DocumentRejected", kind="Order"),
              notice("RepaymentFailed", responseCode="BusinessReject"), arrival()]
    transport, wire = reader(page(*others, notice("Delivered", kind="CreditNode")))
    assert run(transport.fetch_status(f"{SENT}/{ACK}")).status == "delivered"
    assert [call.partition(" ")[0] for call in wire.calls] == ["GET"], "leggere lo stato non toglie niente"
    for one in others[1:]:
        assert transport.parse_notification(one) is None


def test_without_words_the_document_is_looked_for():
    transport, wire = reader(page(), httpx.Response(200, content=PUBLISHED))
    found = run(transport.fetch_status(SENT))
    assert (found.status, wire.calls[-1]) == ("submitted", f"GET /v3/invoices/{SENT}")
    assert "in coda non ci sono esiti" in str(found.message)
    missing = run(reader(page(), failed(404, "Error.003.0001"))[0].fetch_status(SENT))
    assert missing.status == "unknown" and "non ha un documento" in str(missing.message)


def test_an_expired_password_is_said():
    with pytest.raises(CredentialsRejected):
        run(reader(failed(401))[0].fetch_status(SENT))


# ── le prove ───────────────────────────────────────────────────────────────


def test_the_delivery_is_the_notice_that_says_it():
    transport, _wire = reader(page(notice("ReceivedForProcessing"), DELIVERED, notice("Delivered", bum_id=ARRIVED)))
    proof, = run(transport.fetch_evidence(SENT))
    assert (proof.kind, proof.provider_id, proof.at, proof.filename) == ("delivery", SENT, AT, f"{SENT}-delivered.json")
    assert json.loads(proof.content) == DELIVERED == proof.raw
    assert run(reader(page(notice("ReceivedForProcessing")))[0].fetch_evidence(SENT)) == []


def test_the_network_says_what_is_wrong_in_a_file():
    """«ValidationFileReference», con ``InvalidContent`` o ``Delivered``."""
    more = [{"name": "ValidationFileReference", "value": "539a78446842ed4025464947d"}]
    told = notice("InvalidContent", additionalActionProperties=more)
    transport, wire = reader(page(told, {**told, "acknowledgementId": "x"}), httpx.Response(
        200, content=b"<?xml version='1.0'?><report/>", headers={"Content-Type": "application/xml; charset=UTF-8"}))
    file, = run(transport.fetch_validation(SENT))
    assert (file.filename, file.mime, file.content) == (
        "539a78446842ed4025464947d.xml", "application/xml", b"<?xml version='1.0'?><report/>")
    assert wire.calls == ["GET /v2/notifications", "GET /v2/files/539a78446842ed4025464947d"]
    assert run(reader(page(notice("InvalidContent")))[0].fetch_validation(SENT)) == []


# ── ciò che arriva ─────────────────────────────────────────────────────────


def test_the_received_ones_are_told_apart_from_the_outcomes():
    transport, wire = reader(page(DELIVERED, arrival(), arrival(1, kind="CreditNode"), arrival(2, kind="Order"),
                                  arrival(3, kind="Catalogue"), more=True))
    listed = run(transport.list_received())
    assert [one.provider_id for one in listed] == [f"{ARRIVED}/{TAKEN}", f"{ARRIVED}/{TAKEN[:-2]}01"]
    assert (listed.documents[0].received_at, listed.documents[0].content, listed.next) == (AT, None, "2")
    assert str(wire.seen[0].url) == f"{API}/v2/notifications?page=1&pageSize=100"
    wire.replies = [page()]
    assert run(transport.list_received(after=listed.next, limit=50)).next is None
    assert str(wire.seen[1].url) == f"{API}/v2/notifications?page=2&pageSize=50"


def test_what_a_notice_announces():
    transport = basware(ScriptedWire())
    found = transport.parse_received(arrival())
    assert found is not None
    assert (found.provider_id, found.received_at, found.content, found.environment) == (
        f"{ARRIVED}/{TAKEN}", AT, None, "production")
    for other in (DELIVERED, REPAYMENT, arrival(kind="Order"), {**arrival(), "acknowledgementId": ""}, {}):
        assert transport.parse_received(other) is None


def test_a_received_invoice_is_the_json_of_the_network():
    transport, wire = reader(httpx.Response(200, content=PUBLISHED))
    found = run(transport.fetch_received(f"{ARRIVED}/{TAKEN}"))
    request, = wire.seen
    assert (request.method, str(request.url)) == ("GET", f"{API}/v3/invoices/{ARRIVED}")
    assert (found.provider_id, found.content, found.filename) == (f"{ARRIVED}/{TAKEN}", PUBLISHED, f"{ARRIVED}.json")
    assert (found.sender, found.number, found.issued_on) == ("Acme Supplier Inc.", "56328230", date(2017, 5, 15))
    assert set(found.raw) == {"bumId", "documentType", "fileRefs", "origin"}
    invoice, = found.invoices()
    assert (invoice.number, invoice.lines_total()) == ("56328230", Decimal("95.10"))


@pytest.mark.parametrize("reply, said", [
    (failed(404, "Error.003.0001"), "non ha un documento"), (httpx.Response(200, text="<html/>"), "non porta"),
    (httpx.Response(200, content=b""), "non porta")])
def test_a_received_invoice_that_does_not_come(reply, said):
    with pytest.raises(ProviderError, match=said):
        run(reader(reply)[0].fetch_received(f"{ARRIVED}/{TAKEN}"))


def test_what_is_confirmed_leaves_the_queue_after_it_is_read():
    async def take(transport: BaswareTransport) -> list[Any]:
        return [one async for one in transport.received(confirm=True)]

    transport, wire = reader(page(DELIVERED, arrival()), httpx.Response(200, content=PUBLISHED),
                             httpx.Response(200), page(DELIVERED))
    document, = run(take(transport))
    assert document.content == PUBLISHED and document.received_at == AT
    assert wire.calls == ["GET /v2/notifications", f"GET /v3/invoices/{ARRIVED}", f"DELETE /v2/notifications/{TAKEN}",
                          "GET /v2/notifications"]
    # Un documento che non si scarica resta in coda.
    transport, wire = reader(page(arrival()), failed(404, "Error.003.0001"))
    lost_one, = run(take(transport))
    assert lost_one.problem and not [call for call in wire.calls if call.startswith("DELETE")]


@pytest.mark.parametrize("reply", [httpx.Response(200), httpx.Response(204), failed(404)])
def test_a_notice_is_taken_away_by_its_own_identifier(reply):
    transport, wire = reader(reply)
    run(transport.confirm_received(f"{ARRIVED}/{TAKEN}"))
    assert [(request.method, str(request.url)) for request in wire.seen] == [
        ("DELETE", f"{API}/v2/notifications/{TAKEN}")]


def test_a_confirmation_that_fails_is_said():
    transport, wire = reader(failed(500, "Error.001.0006"))
    with pytest.raises(ProviderError):
        run(transport.confirm_received(f"{ARRIVED}/{TAKEN}"))
    # Con il solo identificativo del documento non si sa quale notifica togliere.
    with pytest.raises(ValueError, match="documento/notifica"):
        run(transport.confirm_received(ARRIVED))
    assert len(wire.seen) == 1


def test_the_files_of_a_received_invoice():
    transport, wire = reader(
        httpx.Response(200, content=PUBLISHED),
        httpx.Response(200, content=b"%PDF-1.7", headers={"Content-Type": "application/pdf", "X-BW-BUM-ID": ARRIVED,
                                                          "X-BW-FILE-TYPE": "imageFile"}),
        httpx.Response(200, content=b"a;b", headers={"Content-Type": "text/csv; charset=UTF-8",
                                                     "Content-Disposition": 'attachment; filename="../ore.csv"'}))
    files = run(transport.fetch_attachments(f"{ARRIVED}/{TAKEN}"))
    assert [(file.filename, file.mime, file.content, file.description) for file in files] == [
        ("539a78446842ed4025464947d.pdf", "application/pdf", b"%PDF-1.7", "imageFile"),
        ("ore.csv", "text/csv", b"a;b", "attachmentFile")]
    assert wire.calls[1:] == ["GET /v2/files/539a78446842ed4025464947d", "GET /v2/files/539a785684edd4025415947d"]
    assert [request.headers["accept"] for request in wire.seen] == ["application/json", "*/*", "*/*"]


# ── rispondere a chi ha emesso ─────────────────────────────────────────────


def test_an_invoice_is_approved_in_their_words(monkeypatch):
    monkeypatch.setattr(BaswareTransport, "_now", lambda _self: AT)
    transport, wire = reader(httpx.Response(200, content=PUBLISHED), httpx.Response(201))
    run(transport.send_response(f"{ARRIVED}/{TAKEN}", "accepted"))
    request = wire.seen[1]
    assert (request.method, str(request.url)) == ("POST", f"{API}/v2/notifications")
    assert request.headers["content-type"] == "application/json"
    assert wire.body() == {
        "resourceId": ARRIVED, "notificationType": "BusinessDocument", "resourceType": "Invoice",
        "responseType": "BCN:responsecode-v1", "responseCode": "BusinessAccept", "actionType": "BCN:actioncode-v1",
        "actionCode": "DocumentAccepted", "notificationCreated": "1334578485000",
        "description": "The recipient has accepted the business document"}


def test_a_refusal_carries_its_reasons():
    credit = json.dumps({**json.loads(PUBLISHED), "documentType": "CreditNote"}).encode()
    transport, wire = reader(httpx.Response(200, content=credit), httpx.Response(201))
    run(transport.send_response(ARRIVED, "refused", reason="REF", note="Manca l'ordine", amount=Decimal("10.50"),
                                on=date(2026, 12, 26)))
    told = wire.body()
    assert (told["responseCode"], told["actionCode"]) == ("BusinessReject", "DocumentRejected")
    assert told["resourceType"] == "CreditNode", "scritto così in tutta la documentazione"
    assert told["detailedDescription"] == "REF; Manca l'ordine; Amount: 10.50; Date: 2026-12-26"


def test_a_page_is_not_an_answer_that_left():
    """Un servizio fermo risponde 200: preso per un sì, il rifiuto sembrerebbe dato."""
    page = httpx.Response(200, content=b"<!doctype html><html><body>Service Offline</body></html>")
    transport, _wire = reader(httpx.Response(200, content=PUBLISHED), page)
    with pytest.raises(ProviderError, match="una pagina web"):
        run(transport.send_response(ARRIVED, "refused", reason="REF"))


@pytest.mark.parametrize("response", ["paid", "disputed", "partly_accepted", "in_process"])
def test_an_answer_that_only_the_network_gives(response):
    transport, wire = reader()
    with pytest.raises(NotSupported):
        run(transport.send_response(ARRIVED, response))
    assert wire.seen == []


def test_only_an_invoice_has_an_answer():
    other = json.dumps({**json.loads(PUBLISHED), "documentType": "PaymentReceipt"}).encode()
    transport, wire = reader(httpx.Response(200, content=other), failed(404, "Error.003.0001"))
    with pytest.raises(NotSupported, match="Si risponde solo a una fattura"):
        run(transport.send_response(ARRIVED, "accepted"))
    with pytest.raises(ProviderError, match="non ha un documento"):
        run(transport.send_response(ARRIVED, "accepted"))
    assert all(call.startswith("GET") for call in wire.calls)
