"""Pennylane riceve e risponde, contro le pagine di https://pennylane.readme.io.

Lette il 2026-12-26: reference/getsupplierinvoices, reference/getsupplierinvoice,
reference/putsupplierinvoiceeinvoicestatus, reference/getcustomerinvoices,
reference/createcustomerinvoiceeinvoiceimport e reference/supplier_invoicee_invoicing_received.
L'invio e lo stato sono in ``tests/test_presets_platforms.py``.
"""
from __future__ import annotations

import asyncio
import json
from datetime import UTC, date, datetime
from typing import Any

import httpx
import pytest

from einvoice.errors import (
    CredentialsRejected,
    NotSupported,
    OutcomeUnknown,
    ProviderError,
    ProviderUnreachable,
    RateLimited,
)
from einvoice.simulator import simulated_wire, simulator_of
from einvoice.transport import TransportConfig, get_transport, transport_for_provider
from einvoice.transport.adapters.pennylane import PennylaneTransport
from wire_tools import ScriptedWire, lost, ok, sale

BASE = "https://app.pennylane.com/api/external/v2"
UBL = sale(renderer="ubl")[0].content
#: Gli esempi di ``source_file_url`` e ``public_file_url``.
SOURCE = "https://app.pennylane.com/rails/active_storage/blobs/redirect/abc123/invoice.xml"
PUBLIC = "https://app.pennylane.com/public/invoice/pdf?encrypted_id=bzjoVJe...3D%3D"
STORED = "https://magazzino.example/a1b2?X-Amz-Expires=300&X-Amz-Signature=f00d%2Bf00d"


def _invoice(number: int = 123, **changes: Any) -> dict[str, Any]:
    """Una voce dell'elenco, coi valori d'esempio della pagina."""
    return {"id": number, "label": "Demo label", "invoice_number": "F20230001", "currency": "EUR",
            "amount": "230.32", "date": "2023-08-30", "deadline": "2023-09-30", "filename": "my_file.pdf",
            "public_file_url": PUBLIC, "source_file_url": SOURCE,
            "supplier": {"id": 456, "url": f"{BASE}/suppliers/42"}, "archived_at": None,
            "e_invoicing": {"status": None, "reason": None, "flow": {"id": "0190c3b2"}, "source_file_url": SOURCE,
                            "electronic_billing_address": None},
            "created_at": "2023-08-30T10:08:08.146343Z", "updated_at": "2023-08-30T10:08:08.146343Z", **changes}


def _page(*items: dict[str, Any], cursor: str | None = None) -> httpx.Response:
    return ok({"has_more": cursor is not None, "next_cursor": cursor, "items": list(items)})


def _file(content: bytes = UBL, **headers: str) -> httpx.Response:
    return httpx.Response(200, content=content, headers={k.replace("_", "-"): v for k, v in headers.items()})


def _moved(where: str, status: int = 302) -> httpx.Response:
    return httpx.Response(status, headers={"Location": where})


def _pennylane(*replies: Any, environment: str = "production", **given: Any) -> tuple[Any, ScriptedWire]:
    wire = ScriptedWire(*replies)
    declared = {"confirm_test_credentials": True} if environment == "sandbox" else {}
    return transport_for_provider(
        "pennylane", environment=environment, api_key="gettone-segreto", wire=wire, **declared, **given), wire


def run(work: Any) -> Any:
    return asyncio.run(work)


async def _all(documents: Any) -> list[Any]:
    return [document async for document in documents]


# ── l'elenco ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("environment", ["production", "sandbox"])
def test_the_list_is_asked_as_the_page_says(environment):
    transport, wire = _pennylane(_page(_invoice()), environment=environment)
    page = run(transport.list_received())
    (asked,) = wire.seen
    assert (asked.method, str(asked.url), asked.content) == ("GET", f"{BASE}/supplier_invoices?limit=100", b"")
    assert asked.headers["authorization"] == "Bearer gettone-segreto"
    (document,) = page.documents
    assert (document.provider_id, document.number, document.issued_on) == ("123", "F20230001", date(2023, 8, 30))
    assert document.received_at == datetime(2023, 8, 30, 10, 8, 8, 146343, tzinfo=UTC)
    assert document.confirmed is None and page.next is None and page.environment == environment
    assert "http" not in json.dumps({**document.raw, "supplier": None}), "un indirizzo apre il file a chi lo legge"


def test_an_invoice_entered_by_hand_is_not_a_received_one():
    """«This field is only present for invoices received through e-invoicing.»"""
    transport, wire = _pennylane(_page(_invoice(9, e_invoicing=None), cursor="bmV4dA=="), _page(_invoice(8)))
    first = run(transport.list_received(limit=1))
    assert not first.documents and first.next == "bmV4dA==", "la pagina dopo può averne"
    assert [one.provider_id for one in run(transport.list_received(after=first.next, limit=1))] == ["8"]
    assert dict(wire.seen[1].url.params) == {"limit": "1", "cursor": "bmV4dA=="}


def test_the_reading_ends_where_the_invoices_are_older():
    """L'elenco non si filtra per giorno di arrivo ed è dalla più recente (``sort``: «-id»)."""
    def at(number: int, day: str) -> dict[str, Any]:
        return _invoice(number, created_at=f"{day}T10:00:00Z")

    transport, wire = _pennylane(
        _page(at(5, "2026-12-26"), at(4, "2026-12-20"), cursor="a"), _file(), _page(at(3, "2026-12-19"), cursor="b"))
    wire.replies[1:1] = [ok(at(5, "2026-12-26"))]
    found = run(_all(transport.received(since=date(2026, 12, 25))))
    assert [document.provider_id for document in found] == ["5"] and found[0].content == UBL
    assert len(wire.seen) == 4 and not wire.replies, "la pagina «b» non si chiede"


def test_a_firm_token_names_the_company():
    """«X-Company-Id … Required when authenticating with a firm token.»"""
    transport, wire = _pennylane(_page(), extra={"headers": {"X-Company-Id": "12345"}})
    run(transport.list_received())
    assert wire.seen[0].headers["x-company-id"] == "12345"


# ── il file ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("environment", ["production", "sandbox"])
def test_the_original_is_downloaded_without_the_token(environment):
    transport, wire = _pennylane(ok(_invoice()), _moved(STORED), _file(), environment=environment)
    document = run(transport.fetch_received("123"))
    assert [str(request.url) for request in wire.seen] == [f"{BASE}/supplier_invoices/123", SOURCE, STORED]
    assert [request.headers.get("authorization") for request in wire.seen] == ["Bearer gettone-segreto", None, None]
    assert document.content == UBL and document.filename == "invoice.xml"
    assert document.invoices()[0].number == "2026/0007" and document.environment == environment
    assert SOURCE not in str(document.raw) and STORED not in str(transport.addresses())


def test_the_name_of_the_file_comes_with_it():
    transport, _wire = _pennylane(ok(_invoice()), _file(
        Content_Disposition='attachment; filename="../FA 2026-7.xml"'))
    assert run(transport.fetch_received("123")).filename == "FA 2026-7.xml"


def test_where_there_is_no_original_the_copy_of_pennylane_is_the_file():
    """``source_file_url``: «null when Pennylane kept no separate original file»."""
    pdf = b"%PDF-1.7\nuna fattura"
    transport, wire = _pennylane(ok(_invoice(source_file_url=None)), _file(pdf))
    document = run(transport.fetch_received("123"))
    assert wire.seen[1].url.raw_path == b"/public/invoice/pdf?encrypted_id=bzjoVJe...3D%3D", "la firma resta intera"
    assert document.content == pdf and document.filename == "123.pdf"


@pytest.mark.parametrize("fields", [
    {"source_file_url": None, "public_file_url": None}, {"source_file_url": "http://app.pennylane.com/a.xml"},
    {"source_file_url": "file:///etc/passwd"}])
def test_an_invoice_without_a_file_to_open_says_so(fields):
    transport, wire = _pennylane(ok(_invoice(**fields)))
    with pytest.raises(ProviderError):
        run(transport.fetch_received("123"))
    assert len(wire.seen) == 1


@pytest.mark.parametrize(("reply", "kind"), [
    (httpx.Response(403, text="scaduto"), ProviderError), (httpx.Response(410), ProviderError),
    (httpx.Response(429, headers={"Retry-After": "60"}), RateLimited), (lost(), ProviderUnreachable),
    (_file(b"<html><body>Accesso</body></html>"), ProviderError), (_moved(""), ProviderError)])
def test_a_file_that_does_not_open_never_tells_its_address(reply, kind):
    transport, _wire = _pennylane(ok(_invoice()), *([reply] * 5))
    with pytest.raises(ProviderError) as failed:
        run(transport.fetch_received("123"))
    assert type(failed.value) is kind, "il token è buono: non sono le credenziali"
    assert "abc123" not in str(failed.value) + repr(failed.value.raw) and failed.value.__cause__ is None


def test_an_expired_token_is_another_matter():
    transport, _wire = _pennylane(ok({"error": "The access token is invalid", "status": 401}, 401))
    with pytest.raises(CredentialsRejected):
        run(_all(transport.received()))


# ── le risposte ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(("response", "reason", "body"), [
    ("disputed", "incorrect_vat_rate", {"status": "disputed", "reason": "incorrect_vat_rate"}),
    ("refused", "duplicate_invoice", {"status": "refused", "reason": "duplicate_invoice"}),
    ("accepted", "", {"status": "approved"}), ("accepted", "chiarito", {"status": "approved"})])
def test_the_answer_is_written_as_the_page_says(response, reason, body):
    """``additionalProperties: false``: «Undispute» ha solo lo stato."""
    transport, wire = _pennylane(ok(_invoice()))
    run(transport.send_response("123", response, reason=reason, note="una nota"))
    (sent,) = wire.seen
    assert (sent.method, str(sent.url)) == ("PUT", f"{BASE}/supplier_invoices/123/e_invoice_status")
    assert wire.body() == body and sent.headers["content-type"] == "application/json"


def test_an_answer_that_cannot_leave_stops_before():
    transport, wire = _pennylane()
    for response in ("disputed", "refused"):
        with pytest.raises(ValueError, match="motivo"):
            run(transport.send_response("123", response))
    for response in ("paid", "collected", "acknowledged"):
        with pytest.raises(NotSupported):
            run(transport.send_response("123", response))
    assert wire.seen == []


def test_a_transition_that_is_not_allowed_is_an_error():
    """«Returns 422 if the transition is not allowed given the current status.»"""
    transport, _wire = _pennylane(ok({"error": "Invoice is not disputed", "status": 422}, 422))
    with pytest.raises(ProviderError, match="not disputed") as refused:
        run(transport.send_response("123", "accepted"))
    assert not isinstance(refused.value, OutcomeUnknown)


# ── le notifiche ───────────────────────────────────────────────────────────


def test_a_notice_says_which_invoice_has_arrived():
    transport, wire = _pennylane()
    told = {"id": 987654, "event": "supplier_invoice.e_invoicing_received", "retry_count": 0,
            "created": 1657875952369, "data": {
                "context": {"company_id": "abc-123", "firm_id": "firm-456"},
                "object": {"id": 789, "created_at": "2024-06-01T10:30:00Z", "credit_note": False}}}
    assert transport.parse_received(told).provider_id == "789" and transport.parse_notification(told) is None
    assert transport.parse_received({**told, "event": "customer_invoice.e_invoicing_status_updated"}) is None
    assert wire.seen == []


# ── un invio dall'esito sconosciuto ────────────────────────────────────────


@pytest.mark.parametrize(("found", "state"), [
    ([{"id": 42, "invoice_number": "2026/0007", "date": "2026-12-26"}], "received"),
    ([{"id": 42, "invoice_number": "2026/0007", "date": "2025-12-26"}], "unknown"),
    ([{"id": 42, "invoice_number": "2026/0007", "date": None}], "unknown"), ([], "unknown")])
def test_a_lost_answer_is_looked_for_by_number(found, state):
    """``filter`` ammette ``invoice_number`` con ``eq``. Che manchi non prova niente: «The invoice
    is then parsed asynchronously»."""
    transport, wire = _pennylane(lost(), _page(*found))
    document = sale(renderer="ubl")
    with pytest.raises(OutcomeUnknown) as unknown:
        run(transport.transmit(*document))
    recovery = run(transport.recover(*document, raw=unknown.value.raw))
    asked = wire.seen[1]
    assert (asked.method, asked.url.path) == ("GET", "/api/external/v2/customer_invoices")
    assert json.loads(asked.url.params["filter"]) == [
        {"field": "invoice_number", "operator": "eq", "value": "2026/0007"}]
    assert recovery.state == state and not recovery.safe_to_resend
    if state == "received":
        assert recovery.result.provider_id == "42"


# ── le due strade di sempre ────────────────────────────────────────────────


@pytest.mark.parametrize("warnings, said", [
    (["Riga 2 senza conto", "Sconto ignorato"],
     "XML caricato su pennylane. Una parte dei dati non è passata: Riga 2 senza conto; Sconto ignorato"),
    ([], "XML caricato su pennylane"), (None, "XML caricato su pennylane"), ("x", "XML caricato su pennylane")])
def test_what_pennylane_left_out_is_said(warnings, said):
    """«The invoice was created, but part of the data could not be applied.»"""
    transport, _wire = _pennylane(ok({"id": 42, "url": f"{BASE}/customer_invoices/42", "warnings": warnings}, 201))
    result = run(transport.transmit(*sale(renderer="ubl")))
    assert (result.status, result.provider_id, result.message) == ("submitted", "42", said)


def test_who_wrote_it_before_has_the_same_adapter():
    """La forma della 0.12: il nome del preset, senza dire l'ambiente."""
    wire = ScriptedWire(_page(_invoice()))
    transport = get_transport("hub", TransportConfig(name="pennylane", api_key="gettone", wire=wire))
    assert isinstance(transport, PennylaneTransport) and len(run(transport.list_received()).documents) == 1


def test_the_simulator_answers_a_sending_with_every_field():
    transport = transport_for_provider("pennylane", environment="simulator", wire=simulated_wire("pennylane"))
    result = run(transport.transmit(*sale(renderer="ubl")))
    assert result.raw["id"] == result.provider_id and result.raw["warnings"] == []
    assert result.raw["url"].endswith(f"/customer_invoices/{result.provider_id}")


def test_the_simulator_gives_the_original_and_moves_the_status():
    wire = simulated_wire("pennylane")
    transport = transport_for_provider("pennylane", environment="simulator", wire=wire)
    documents = run(_all(transport.received()))
    assert {one.provider_id for one in documents} == {one.key for one in simulator_of(transport).arrivals}
    assert all(one.invoices() and not one.problem for one in documents)
    key = documents[0].provider_id
    with pytest.raises(ProviderError, match="422"):
        run(transport.send_response(key, "accepted"))
    run(transport.send_response(key, "refused", reason="duplicate_invoice"))
    with pytest.raises(ProviderError, match="422"):
        run(transport.send_response(key, "disputed", reason="delivery_issue"))
    assert run(transport.list_received()).documents[0].raw["e_invoicing"]["status"] == "refused"
