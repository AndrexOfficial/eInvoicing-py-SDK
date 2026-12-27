"""Sage: ciò che arriva, gli avvisi e le risposte, contro le sue pagine pubbliche.

Lette il 2026-12-26 sotto https://developer.sage.com/e-invoicing/docs/v1.15.0/:
guides/receive-e-invoices/{query-e-invoices,retrieve-an-e-invoice,download-attachments},
guides/notifications/{e-invoice-received,e-invoice-status-updated},
guides/invoice-lifecycle/{send-a-status-update,lifecycle-reason-codes}. L'invio è in ``test_adapter_sage.py``.
"""
from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import httpx
import pytest
from test_adapter_sage import ALL, BUCKET, KEY, LIVE, NOW, ONE, OTHER, SIGNED, _sage, _simulated, french, run

from einvoice.enums import NotificationType
from einvoice.errors import ProviderError, ValidationError
from einvoice.simulator import simulator_of
from wire_tools import ok, sale

STATUS = f"{LIVE}{ONE}/status"
JULY, DECEMBER = datetime(2026, 7, 1, tzinfo=UTC), datetime(2026, 12, 1, tzinfo=UTC)
TWO_RATES, ONE_RATE = french()[0].content, sale(renderer="ubl")[0].content
#: «Response body» di query-e-invoices.
LISTED = {
    "type": "e-Invoice", "id": "c9cfa769-a16c-4387-b595-20cfeee36f87", "attributes": {
        "eInvoiceTypeCode": "AP_Invoice", "availableAttachments": 2,
        "sender": {"accessPointAddressType": "fr.siren", "accessPointAddress": "025568524"}},
    "meta": {"createdAt": "2026-12-03T09:42:13.336145Z"}}
#: L'avviso di e-invoice-received.
ARRIVED = {
    "id": "244f4774-db27-4f4a-87f9-86e1b9f65a53", "source": "https://api.e-invoicing.network.sage.com",
    "specversion": "1.0", "time": "2021-12-21T16:15:23.3380884+01:00",
    "type": "com.sage.network.e-invoicing.api.einvoice.received", "subject": OTHER,
    "subscriptionid": "770c616e-7ae1-4ebe-bc56-0c7630bc7f4b", "accountid": "63c45eb0-1873-42f9-b8f5-85cfae95b352",
    "datasetid": "63c45eb0-1873-42f9-b8f5-85cfae95b351", "datacontenttype": "application/json",
    "data": {"accessPointId": "a9695646-54ee-4e41-ac46-c7572edc06e6", "errorCode": None}}


def _page(*records: dict[str, Any], link: str | None = None) -> httpx.Response:
    return ok({"data": list(records), "links": {"self": ALL, **({"next": link} if link else {})},
               "meta": {"count": len(records), "hasMore": link is not None}})


def _file(role: str, name: str, kind: str = "application/pdf") -> dict[str, Any]:
    return {"filename": name, "mimetype": kind, "filetype": role, "downloadUrl": f"{BUCKET}/documents/{name}?{SIGNED}"}


def _opened(*files: dict[str, Any], **attributes: Any) -> httpx.Response:
    """Una fattura arrivata, coi suoi file."""
    return ok({"data": {"type": "e-Invoice", "id": KEY, "attributes": {
        "eInvoiceTypeCode": "AP_Invoice", "attachments": list(files), "issuedDate": "2026-12-24", **attributes}}})


UBL = _file("UBL", "invoice.xml", "ubl-2.1/xml")


# ── l'elenco ───────────────────────────────────────────────────────────


def _asked(request: httpx.Request) -> str:
    return dict(request.url.params)["filter"]


def test_the_list_holds_what_came_in_with_its_sender():
    """Un elenco porta tutte le fatture del dataset: quelle inviate restano fuori."""
    own = {**LISTED, "id": OTHER, "attributes": {**LISTED["attributes"], "eInvoiceTypeCode": "AR_Invoice"}}
    # La pagina di riferimento mette gli stessi campi in attributes.documents[0].
    inner = {**LISTED, "id": KEY, "attributes": {"documents": [
        {**LISTED["attributes"], "issuedDate": "2026-12-02", "sender": {
            "accessPointAddress": "025568524", "accessPointAddressName": "Atelier Dubois SARL"}}]}}
    transport, wire = _sage(_page(LISTED, own, inner))
    page = run(transport.list_received(since=DECEMBER))

    assert _asked(wire.seen[1]) == "createdAt ge 2026-12-01T00:00:00Z and createdAt le 2026-12-26T10:00:00Z"
    first, second = page.documents
    assert (first.provider_id, first.sender) == (LISTED["id"], "025568524")
    assert first.received_at == datetime.fromisoformat("2026-12-03T09:42:13.336145Z")
    assert (second.provider_id, second.sender, second.issued_on) == (KEY, "Atelier Dubois SARL", date(2026, 12, 2))
    assert page.next is None


def test_an_invoice_issued_by_the_buyer_reaches_the_seller():
    """self-billing-france: «Inbound self-billed AR invoice», con documentTypeCode 389."""
    mine = {**LISTED, "attributes": {"eInvoiceTypeCode": "AR_Invoice", "documentTypeCode": "389"}}
    sent = {**LISTED, "id": OTHER, "attributes": {"eInvoiceTypeCode": "AP_Invoice", "documentTypeCode": "389"}}
    transport, _ = _sage(_page(mine, sent))
    assert [one.provider_id for one in run(transport.list_received(since=DECEMBER)).documents] == [mine["id"]]


def test_a_long_period_is_read_three_months_at_a_time():
    """«createdAt» e gli altri istanti si cercano per tre mesi al massimo."""
    transport, wire = _sage(_page(), _page(), _page())
    first = run(transport.list_received(since=JULY))
    second = run(transport.list_received(after=first.next))
    assert _asked(wire.seen[1]) == "createdAt ge 2026-07-01T00:00:00Z and createdAt le 2026-09-27T00:00:00Z"
    assert _asked(wire.seen[2]) == "createdAt ge 2026-09-27T00:00:00Z and createdAt le 2026-12-24T00:00:00Z"
    third = run(transport.list_received(after=second.next))
    assert _asked(wire.seen[3]) == "createdAt ge 2026-12-24T00:00:00Z and createdAt le 2026-12-26T10:00:00Z"
    assert third.next is None


def test_a_page_is_followed_by_its_own_link():
    link = f"{ALL}?filter=createdAt%20ge%202026-07-01T00%3A00%3A00Z&page[after]=abc%3D"
    transport, wire = _sage(_page(LISTED, link=link), _page({**LISTED, "id": KEY}), _page())
    first = run(transport.list_received(since=JULY))
    second = run(transport.list_received(after=first.next))
    assert dict(wire.seen[2].url.params)["page[after]"] == "abc=" and wire.seen[2].url.host in LIVE
    assert [one.provider_id for one in second.documents] == [KEY]
    # Finita quella pagina, il periodo ricomincia da dove era arrivato.
    run(transport.list_received(after=second.next))
    assert _asked(wire.seen[3]).startswith("createdAt ge 2026-09-27T00:00:00Z")


def test_a_link_to_another_host_is_not_followed():
    transport, wire = _sage(_page(LISTED, link="https://altrove.example/e-invoices?page[after]=2"))
    with pytest.raises(ProviderError):
        run(transport.list_received(since=DECEMBER))
    assert len(wire.seen) == 2


def test_without_a_start_the_list_says_how_far_it_goes():
    transport, _ = _sage(_page())
    assert "88 giorni" in run(transport.list_received()).message


# ── il file ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(("files", "taken"), [
    ([_file("Human_Readable", "copia.pdf"), _file("Original_Document", "TestFile.pdf"), UBL], "invoice.xml"),
    ([_file("Original_Document", "TestFile.pdf"), _file("FacturX", "invoice-facturx.pdf")], "invoice-facturx.pdf")])
def test_the_invoice_is_the_structured_file(files, taken):
    """«GET downloadUrl (no Authorization header)»."""
    content = french()[0].content
    transport, wire = _sage(_opened(*files), httpx.Response(200, content=content))
    found = run(transport.fetch_received(KEY))
    assert (found.content, found.filename, found.issued_on) == (content, taken, date(2026, 12, 24))
    assert str(wire.seen[1].url) == LIVE + ONE
    assert str(wire.seen[2].url) == f"{BUCKET}/documents/{taken}?{SIGNED}"
    assert "authorization" not in wire.seen[2].headers
    assert "X-Amz" not in repr(found.raw)


@pytest.mark.parametrize("files", [[], [_file("Human_Readable", "copia.pdf")], [{**UBL, "downloadUrl": ""}]])
def test_an_invoice_without_its_file_is_not_ready(files):
    transport, _ = _sage(_opened(*files))
    with pytest.raises(ProviderError, match="non è ancora disponibile") as error:
        run(transport.fetch_received(KEY))
    assert "X-Amz" not in repr(error.value.raw)


# ── gli avvisi ─────────────────────────────────────────────────────────


def test_a_notice_names_the_invoice_and_the_rest_is_read():
    transport, _ = _sage()
    assert transport.parse_received(ARRIVED).provider_id == OTHER
    assert transport.parse_notification(ARRIVED) is None

    changed = {**ARRIVED, "type": "com.sage.network.api.e-invoicing.einvoice.statusupdated", "data": {
        "id": "00000000-0000-0000-0000-500000000000", "createdAt": "2026-05-21T06:08:13.3286233Z"}}
    told = transport.parse_notification(changed)
    assert transport.parse_received(changed) is None
    # «Approved», ma gli avvisi si ripetono e arrivano in disordine: lo stato si rilegge.
    assert (told.type, told.provider_id) == (NotificationType.RECEIPT, OTHER)
    assert transport.parse_notification({"subject": OTHER, "type": "altro"}) is None


# ── le risposte ────────────────────────────────────────────────────────

SENT = ok({"data": {"type": "e-InvoiceStatus", "id": KEY, "attributes": {"status": "Refused"}}}, 201)
CODE = "00000000-0000-0000-0000-"
WRONG = "The recipient information is incorrect."


@pytest.mark.parametrize(("response", "given", "code", "attributes"), [
    ("acknowledged", {"note": "Prova"}, "400000000000", None), ("accepted", {}, "500000000000", None),
    ("refused", {"reason": "DEST_ERR", "note": WRONG}, "120000000000",
     {"rejectionData": [{"reasonCode": "DEST_ERR", "notes": WRONG}]}),
    ("refused", {"reason": "DEST_ERR"}, "120000000000",
     {"rejectionData": [{"reasonCode": "DEST_ERR", "notes": "DEST_ERR"}]}),
    ("disputed", {"reason": "QTE_ERR", "note": "Quantity mismatch"}, "700000000000",
     {"disputeData": [{"reasonCode": "QTE_ERR", "notes": "Quantity mismatch"}]}),
    ("under_query", {"reason": "JUSTIF_ABS", "note": "Waiting"}, "800000000000",
     {"suspendedData": {"reasonCode": "JUSTIF_ABS", "reasonText": "Waiting"}}),
    ("partly_accepted", {"reason": "PU_ERR", "note": "One line", "amount": Decimal("120.00")}, "600000000000",
     {"partiallyApprovedData": [{"motifCode": "PU_ERR", "motifNote": "One line", "approvedTotalAmount": 120.0}]})])
def test_a_response_is_a_status_with_its_reasons(response, given, code, attributes):
    """send-a-status-update, un corpo per ogni stato."""
    transport, wire = _sage(SENT)
    run(transport.send_response(KEY, response, **given))
    told: dict[str, Any] = {"statusCode": CODE + code}
    assert wire.body(1) == {"data": {"type": "e-InvoiceStatus", "attributes": {
        **told, **({"statusAttributes": attributes} if attributes else {})}}}
    assert (wire.seen[1].method, str(wire.seen[1].url)) == ("POST", STATUS)
    assert wire.seen[1].headers["content-type"] == "application/vnd.api+json"


@pytest.mark.parametrize(("content", "response", "amount", "parts"), [
    (TWO_RATES, "paid", None, [(200.0, 5.5), (800.0, 20.0)]),
    (TWO_RATES, "collected", Decimal("1171.00"), [(200.0, 5.5), (800.0, 20.0)]),
    (ONE_RATE, "collected", Decimal("61.00"), [(50.0, 22.0)])], ids=["all", "same", "half"])
def test_a_payment_is_told_net_for_each_rate(content, response, amount, parts):
    """«Payment Sent» vuole l'imponibile di ogni aliquota. L'importo che si passa è IVA compresa."""
    transport, wire = _sage(_opened(UBL), httpx.Response(200, content=content), SENT)
    run(transport.send_response(KEY, response, amount=amount))
    assert wire.body(3)["data"]["attributes"] == {
        "statusCode": CODE + {"paid": "900000000000", "collected": "110000000000"}[response], "statusAttributes": {
            "paymentData": [{"netAmount": net, "vatRate": rate, "currencyCode": "EUR"} for net, rate in parts]}}


def test_a_part_of_an_invoice_with_two_rates_is_not_guessed():
    transport, wire = _sage(_opened(UBL), httpx.Response(200, content=TWO_RATES))
    with pytest.raises(ValidationError, match="più aliquote"):
        run(transport.send_response(KEY, "paid", amount=Decimal("585.50")))
    assert len(wire.seen) == 3


@pytest.mark.parametrize(("response", "reason", "said"), [
    ("refused", "", "motivo"), ("partly_accepted", "", "motivo"), ("disputed", "", "motivo"),
    ("under_query", "", "motivo"),
    ("refused", "PU_ERR", "non va con"), ("under_query", "DOUBLON", "non va con"), ("forse", "", "sconosciuta")])
def test_a_reason_goes_with_its_response(response, reason, said):
    """lifecycle-reason-codes: ogni codice vale per certi stati."""
    transport, wire = _sage()
    with pytest.raises(ValueError, match=said):
        run(transport.send_response(KEY, response, reason=reason))
    assert wire.seen == []


def test_the_same_response_has_the_same_key():
    transport, wire = _sage(*[SENT] * 4)
    for day, note in ((None, ""), (None, ""), (date(2026, 12, 27), ""), (None, "seconda")):
        run(transport.send_response(KEY, "accepted", on=day, note=note))
    first, again, tomorrow, another = [seen.headers["idempotency-key"] for seen in wire.seen[1:]]
    assert first == again and len({first, tomorrow, another}) == 3


# ── il simulatore ──────────────────────────────────────────────────────


def test_the_simulator_gives_an_invoice_and_takes_the_responses():
    transport = _simulated(clock=lambda: NOW)
    found = run(transport.list_received()).documents
    assert found and all(one.sender for one in found)
    invoice = run(transport.fetch_received(found[0].provider_id)).invoices()[0]
    assert invoice.number

    run(transport.send_response(found[0].provider_id, "refused", reason="DEST_ERR"))
    assert run(transport.fetch_status(found[0].provider_id)).status == "rejected"
    # Una fattura rifiutata è chiusa: un'altra risposta non passa, e lo dice la cronologia.
    run(transport.send_response(found[0].provider_id, "accepted"))
    late = run(transport.fetch_status(found[0].provider_id))
    assert late.status == "rejected" and "ERR-SENDING-STATUS-008" in late.message
    assert len(simulator_of(transport).arrivals[0].responses) == 1
