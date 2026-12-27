"""Le suite di compliance ricevono: ciò che arriva ad Avalara, chiesto e letto com'è scritto lì.

Richieste e risposte sono quelle di https://developer.avalara.com/products/e-invoicing/api/
(1.6) e delle sue guide, lette il 2026-12-26; accanto a ognuna c'è la pagina.
"""
from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx
import pytest

from einvoice.enums import NotificationType
from einvoice.errors import NotSupported
from einvoice.transport import transport_for_provider
from wire_tools import ScriptedWire, ok, sale

LIVE = "https://api.avalara.com/einvoicing"
TEST = "https://api.sbx.avalara.com/einvoicing"
SIGN_IN = ok({"access_token": "gettone", "expires_in": 3600, "token_type": "Bearer"})
UBL = sale(renderer="ubl")[0].content
#: L'esempio di ``GET /documents``, di un documento ricevuto.
ENTRY = {
    "id": "52f60401-44d0-4667-ad47-4afe519abb53", "companyId": "a5869a7b-4d5d-4ec1-9b29-fd272aa58ab2",
    "processDateTime": "2022-01-09T12:36:02", "status": "Complete", "businessStatus": "Approved",
    "authorityStatus": "Accepted", "supplierName": "Inposia GmbH", "customerName": "Avalara Inc.",
    "documentType": "ubl-invoice", "documentVersion": "2.1", "documentNumber": "8042091758",
    "documentDate": "2022-01-09", "flow": "in", "countryCode": "IT", "countryMandate": "IT-B2B-SDI",
    "interface": "SDI", "receiver": "0000000", "createdAt": "2025-01-09T12:36:02.000Z",
    "lastUpdatedAt": "2025-01-09T14:22:15.000Z",
    "additionalDocAttributes": {"identificativoSdI": "12345678901234"},
    "lastMediaTypeAddedAt": "2025-01-09T14:20:03.000Z"}
#: Il 404 di chi scarica troppo presto.
NOT_READY = ok({"error": "404", "message": "The requested media type has not been generated yet or is unavailable."},
               404)


def _avalara(*replies: Any, environment: str = "production") -> tuple[Any, ScriptedWire]:
    wire = ScriptedWire(SIGN_IN, *replies)
    return transport_for_provider(
        "avalara", environment=environment, wire=wire, client_id="app", client_secret="segreto",
        country_code="IT", country_mandate="IT-B2B-SDI"), wire


def _listed(*entries: dict[str, Any], link: str = "") -> Any:
    return ok({"@recordsetCount": str(len(entries)), "@nextLink": link, "value": list(entries)})


def _run(work: Any) -> Any:
    return asyncio.run(work)


async def _all(documents: Any) -> list[Any]:
    return [document async for document in documents]


def _told(event: str = "statusChange", flow: str = "in", status: str = "Complete") -> dict[str, Any]:
    """L'avviso di https://developer.avalara.com/products/e-invoicing/integration-guides/elr/ltb9326846416456/."""
    return {"id": "9d5cb5c5", "invocationTimestamp": "2025-07-30T09:55:17.946036441", "items": [{
        "tenantId": "t", "systemCode": "DES", "eventName": event,
        "message": {"id": "503b6e08-0001-41d2-9d05-c34b3d7b71d8", "companyId": "c", "status": status,
                    "processDateTime": "2025-07-30T09:55:07.020Z", "documentNumber": "PEPPOL-EU-1753869307-allow",
                    "documentType": "ubl-invoice", "documentVersion": "2.1", "flow": flow},
        "signature": {"value": "", "algorithm": "SHA-256"}}]}


@pytest.mark.parametrize(("environment", "base"), [("production", LIVE), ("sandbox", TEST)])
def test_the_list_is_asked_as_the_page_says(environment, base):
    """https://developer.avalara.com/products/e-invoicing/integration-guides/elr/qjf3208498323890/"""
    transport, wire = _avalara(_listed(ENTRY), environment=environment)
    page = _run(transport.list_received(since=datetime(2026, 1, 1, tzinfo=UTC)))
    asked = wire.seen[1]
    assert (asked.method, str(asked.url).partition("?")[0], asked.content) == ("GET", f"{base}/documents", b"")
    assert asked.headers["authorization"] == "Bearer gettone" and asked.headers["avalara-version"] == "1.6"
    query = dict(asked.url.params)
    until = datetime.strptime(query.pop("endDate"), "%Y-%m-%dT%H:%M:%S").replace(tzinfo=UTC)
    assert abs(until - datetime.now(UTC)) < timedelta(minutes=5), "anche i documenti di oggi"
    assert query == {"flow": "in", "startDate": "2026-01-01T00:00:00", "$orderBy": "createdAt", "$top": "100",
                     "$skip": "0"}
    (document,) = page.documents
    assert (document.provider_id, document.number, document.sender, document.issued_on, document.sdi_id) == (
        ENTRY["id"], "8042091758", "Inposia GmbH", date(2022, 1, 9), "12345678901234")
    assert document.received_at == datetime(2025, 1, 9, 12, 36, 2, tzinfo=UTC)
    assert document.confirmed is None and page.next is None and page.environment == environment


def test_the_pages_go_on_while_there_is_a_next_link():
    """«The response returns up to 200 records. Use the @nextlink property to retrieve the next set»."""
    sent = {**ENTRY, "id": "inviato", "flow": "out"}
    transport, wire = _avalara(_listed(ENTRY, sent, link=f"{LIVE}/documents?$skip=2"), _listed({**ENTRY, "id": "due"}))
    first = _run(transport.list_received(since=date(2026, 12, 1), limit=5000))
    second = _run(transport.list_received(after=first.next, since=date(2026, 12, 1), limit=5000))
    assert [document.provider_id for document in (*first, *second)] == [ENTRY["id"], "due"], "solo i ricevuti"
    assert [wire.seen[nth].url.params["$skip"] for nth in (1, 2)] == ["0", "2"] and second.next is None
    assert wire.seen[1].url.params["$top"] == "200"


def test_without_a_day_the_last_month_is_asked_and_told():
    transport, wire = _avalara(_listed())
    page = _run(transport.list_received())
    start = datetime.strptime(wire.seen[1].url.params["startDate"], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=UTC)
    assert timedelta(days=30) <= datetime.now(UTC) - start < timedelta(days=30, minutes=5)
    assert "ultimi 30 giorni" in page.message and not page.documents


def test_the_document_is_downloaded_as_ubl():
    """https://developer.avalara.com/products/e-invoicing/integration-guides/elr/xzy0852591847769/"""
    transport, wire = _avalara(httpx.Response(200, content=UBL))
    document = _run(transport.fetch_received(ENTRY["id"]))
    asked = wire.seen[1]
    assert (asked.method, str(asked.url)) == ("GET", f"{LIVE}/documents/{ENTRY['id']}/$download")
    assert asked.headers["accept"] == "application/vnd.oasis.ubl+xml"
    assert document.content == UBL and document.invoices()[0].number == "2026/0007"


def test_a_document_still_in_the_making_stays_in_the_list_with_its_problem():
    transport, wire = _avalara(_listed({**ENTRY, "status": "Pending"}), NOT_READY)
    (document,) = _run(_all(transport.received(since=date(2026, 12, 1))))
    assert document.provider_id == ENTRY["id"] and document.content is None and "404" in document.problem
    assert len(wire.seen) == 3


def test_a_notice_speaks_of_one_document_received_or_sent():
    transport, wire = _avalara()
    assert transport.parse_received(_told()).provider_id == "503b6e08-0001-41d2-9d05-c34b3d7b71d8"
    assert transport.parse_notification(_told()) is None, "non è un documento inviato"
    sent = transport.parse_notification(_told(flow="out"))
    assert (sent.type, sent.provider_id) == (NotificationType.DELIVERED, "503b6e08-0001-41d2-9d05-c34b3d7b71d8")
    assert transport.parse_notification(_told(flow="out", status="Error")).type == NotificationType.REJECTED
    assert transport.parse_notification(_told(flow="out", status="Pending")) is None, "non è ancora un esito"
    assert transport.parse_received(_told(flow="out")) is None
    assert transport.parse_received(_told(flow="")) is None and transport.parse_notification(_told(flow="")) is None
    assert wire.seen == []


@pytest.mark.parametrize("event", ["statusChange", "document.complete", "document.error", ""])
def test_the_name_of_the_event_does_not_hide_a_notice(event):
    """L'avviso pubblicato porta «statusChange». La guida uok1485876465723 si abbona a «document.complete»,
    «document.pending» e «document.error», e quale dei due nomi viaggi non è detto."""
    transport, _wire = _avalara()
    assert transport.parse_received(_told(event)).provider_id == "503b6e08-0001-41d2-9d05-c34b3d7b71d8"
    assert transport.parse_notification(_told(event, "out", "Error")).type == NotificationType.REJECTED


@pytest.mark.parametrize("ask", [
    lambda transport: transport.confirm_received("1"), lambda transport: transport.send_response("1", "accepted")])
def test_what_avalara_has_no_call_for_never_leaves(ask):
    transport, wire = _avalara()
    with pytest.raises(NotSupported):
        _run(ask(transport))
    assert wire.seen == []
