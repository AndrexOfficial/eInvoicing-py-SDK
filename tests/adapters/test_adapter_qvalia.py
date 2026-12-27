"""Qvalia, contro le pagine di https://api.qvalia.io, lette il 2026-12-26: /api-documentation/apis/transaction-api
con /invoice-apis e /credit-note-apis, e …/apis/partner-api/webhooks/webhook-payload.

L'invio, la chiave di idempotenza e lo stato di una fattura sono in ``test_presets_networks.py``, il fornitore
simulato in ``test_adapter_qvalia_simulator.py``.
"""
from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime
from typing import Any

import httpx
import pytest

from einvoice import DocumentType
from einvoice.errors import (
    CredentialsRejected,
    NotSupported,
    OutcomeUnknown,
    ProviderError,
    ProviderUnreachable,
    ValidationError,
)
from einvoice.transport import transport_for_provider
from einvoice.transport.adapters.qvalia import QvaliaTransport
from einvoice.transport.base import TransportConfig
from einvoice.transport.presets.facts import InboxShape, ResponseShape
from einvoice.transport.registry import get_transport
from wire_tools import ScriptedWire, lost, ok, sale

PLACE = "/transaction/SE5567321707"
HOSTS = {"sandbox": "https://api-test.qvalia.com", "production": "https://api.qvalia.com"}
BASE = HOSTS["sandbox"] + PLACE
KEYS = {"api_key": "chiave", "company_id": "SE5567321707"}
LISTS = ("invoices", "creditnotes", "selfbillinginvoices", "selfbillingcreditnotes")

# ── le risposte delle pagine ───────────────────────────────────────────────
KEY = "29cca64f-a7dd-49fa-a5f4-29f157d9fbc0"
NOTHING = httpx.Response(204)
FORBIDDEN = {"status": "error", "type": "E_MISSING_PERMISSION", "data": "Missing permission", "metadata": {
    "debug_error_message": "The required integration feature is not enabled", "debug_error_code": 403}}
MISSING = {"status": "error", "type": "E_MISSING", "data": "Not found",
           "metadata": {"debug_error_message": "No such account", "debug_error_code": 404}}
INVALID = {"status": "error", "type": "E_VALIDATION", "data": "Invalid payload",
           "metadata": {"description": "Invoice does not conform to UBL 2.1", "details": {}}}
ANSWERED = {"status": "success", "data": {
    "message": "InvoiceResponse sent", "integrationId": "4725a033-e501-4e2f-afa5-3a5c24eb5e28"}}
ARRIVED = {"eventId": "4d1c9f84-3a2b-5c6d-9e0f-1a2b3c4d5e6f", "eventType": "new_document",
           "accountRegNo": "SE5560004755", "documentType": "Invoice", "direction": "incoming",
           "integrationId": "6b928ef1-fb0d-4b9a-a56f-b5dbca7a0fd4", "occurredAt": "2026-08-19T09:25:36.512Z",
           "documentId": "123456-INV", "globalTransactionId": "6b928ef1-fb0d-4b9a-a56f-b5dbca7a0fd4",
           "status": {"event": "message-log/create", "deliveryMethod": "peppol", "updatedAt": "2026-08-19T09:25:37.228Z"}}


def _listed(key: str = KEY, read_at: str | None = None, **status: Any) -> dict[str, Any]:
    """Una voce dell'elenco degli stati."""
    return {"integrationId": key, "globalTransactionId": None, "readAt": read_at, "metadata": {
        "status": {"event": "message-log/update", "status": "processed", "deliveryMethod": "peppol",
                   "updatedAt": "2026-09-28T10:15:12.932Z", **status}, "webhooks_dispatched": []}}


def _page(*entries: dict[str, Any]) -> httpx.Response:
    return ok({"status": "success", "data": list(entries)})


def _given(content: bytes, key: str | None = KEY) -> httpx.Response:
    """Un documento in XML: «integrationid. Only included as header in XML!»."""
    return httpx.Response(200, content=content, headers={
        "Content-Type": "application/xml", **({"integrationid": key} if key else {})})


def _read(key: str = KEY) -> httpx.Response:
    return _page({"Invoice": {"ID": "123456-INV"}, "integrationId": key})


def _transport(wire: Any, environment: str = "sandbox", **given: Any) -> Any:
    return transport_for_provider("qvalia", wire=wire, environment=environment, **{**KEYS, **given})


def run(work: Any) -> Any:
    return asyncio.run(work)


def _everything(transport: Any, **asked: Any) -> list[Any]:
    async def read() -> list[Any]:
        return [document async for document in transport.received(**asked)]
    return run(read())


def _asked(wire: ScriptedWire) -> list[str]:
    return [f"{one.method} {str(one.url).removeprefix(BASE)}" for one in wire.seen]


# ── l'accesso e lo stato di un invio ───────────────────────────────────────


@pytest.mark.parametrize("environment", ["sandbox", "production"])
def test_the_access_is_checked_on_the_light_list(environment):
    """Un account nuovo non ha ancora mandato niente: un 204 è un accesso buono."""
    wire = ScriptedWire(NOTHING)
    assert run(_transport(wire, environment).check_access()) is True
    request, = wire.seen
    assert (request.method, str(request.url)) == (
        "GET", f"{HOSTS[environment]}{PLACE}/invoices/outgoing/status?limit=1")
    assert request.headers["authorization"] == "chiave"


def test_the_status_of_a_credit_note_is_in_its_own_list():
    wire = ScriptedWire(NOTHING, _page(_listed()))
    found = run(_transport(wire).fetch_status(KEY))
    assert _asked(wire) == [f"GET /{name}/outgoing/status?integrationId={KEY}&includeRead=true"
                            for name in ("invoices", "creditnotes")]
    assert (found.status, found.sdi_status, found.provider_id) == ("delivered", "processed", KEY)


@pytest.mark.parametrize("empty", [NOTHING, _page()])
def test_a_document_in_no_list_has_no_status(empty):
    found = run(_transport(ScriptedWire(empty, empty)).fetch_status(KEY))
    assert (found.status, found.sdi_status) == ("unknown", None)
    assert "né fra le fatture né fra le note di credito" in found.message


def test_a_status_that_is_not_there_yet_is_unknown():
    """«No status reported for this event. Documents entering through the Public API announce themselves without
    one.»"""
    entry = _listed()
    del entry["metadata"]["status"]["status"]
    wire = ScriptedWire(_page(entry))
    found = run(_transport(wire).fetch_status(KEY))
    assert (found.status, found.message, len(wire.seen)) == ("unknown", None, 1)


def test_a_list_that_is_not_found_does_not_hide_the_other():
    found = run(_transport(ScriptedWire(ok(MISSING, 404), _page(_listed()))).fetch_status(KEY))
    assert found.status == "delivered"
    with pytest.raises(ProviderError, match="Not found") as failed:
        run(_transport(ScriptedWire(ok(MISSING, 404), NOTHING)).fetch_status(KEY))
    assert failed.value.raw["status_code"] == 404


def test_a_refused_access_is_not_a_missing_document():
    wire = ScriptedWire(ok(FORBIDDEN, 403))
    with pytest.raises(CredentialsRejected, match="Missing permission"):
        run(_transport(wire).fetch_status(KEY))
    assert len(wire.seen) == 1


def test_who_gives_a_status_path_has_only_that_one():
    path = "/transaction/{company_id}/invoices/outgoing/status?documentId={id}"
    wire = ScriptedWire(_page(_listed()))
    assert run(_transport(wire, extra={"status_path": path}).fetch_status("123")).status == "delivered"
    assert _asked(wire) == ["GET /invoices/outgoing/status?documentId=123"]


# ── gli elenchi ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("environment", ["sandbox", "production"])
def test_the_list_marks_nothing(environment):
    wire = ScriptedWire(_page(_listed(), _listed("altra", "2026-09-28T10:16:00.000Z")))
    page = run(_transport(wire, environment).list_received(limit=50))
    request, = wire.seen
    assert (request.method, str(request.url)) == (
        "GET", f"{HOSTS[environment]}{PLACE}/invoices/incoming/status?includeRead=true&limit=50&offset=0")
    assert [(one.provider_id, one.confirmed, one.raw["list"]) for one in page] == [
        (KEY, False, "invoices"), ("altra", True, "invoices")]
    assert page.next == "invoices:2" and page.documents[0].content is None


def test_the_four_lists_come_one_after_the_other():
    """Quante voci dà al massimo una pagina non è pubblicato: un elenco finisce con una pagina vuota."""
    wire = ScriptedWire(_page(_listed("a"), _listed("b")), NOTHING, _page(_listed("c")), _page(), NOTHING,
                        ok(FORBIDDEN, 403))
    transport, after, found, said = _transport(wire), None, [], []
    while True:
        page = run(transport.list_received(after=after, limit=2))
        found += [(one.provider_id, one.raw["list"]) for one in page]
        said.append(page.message)
        after = page.next
        if after is None:
            break
    assert found == [("a", "invoices"), ("b", "invoices"), ("c", "creditnotes")]
    assert _asked(wire) == [f"GET /{name}/incoming/status?includeRead=true&limit=2&offset={first}" for name, first in (
        ("invoices", 0), ("invoices", 2), ("creditnotes", 0), ("creditnotes", 1), ("selfbillinginvoices", 0),
        ("selfbillingcreditnotes", 0))]
    assert "non ha l'elenco «selfbillingcreditnotes»" in said[-1] and not any(said[:-1])


@pytest.mark.parametrize(("after", "code"), [(None, 403), ("creditnotes:0", 403), ("selfbillinginvoices:0", 401)])
def test_a_refused_list_is_an_error(after, code):
    with pytest.raises(CredentialsRejected):
        run(_transport(ScriptedWire(ok(FORBIDDEN, code))).list_received(after=after))


def test_the_filter_is_on_the_day():
    """«Filter on creation date, from this date inclusive»."""
    wire = ScriptedWire(_page())
    run(_transport(wire).list_received(since=date(2026, 9, 28)))
    assert _asked(wire) == ["GET /invoices/incoming/status?includeRead=true&limit=100&offset=0&from=2026-09-28"]


@pytest.mark.parametrize("after", ["7", "ordini:0", "invoices:due", "invoices:-1"])
def test_a_page_mark_of_somebody_else_is_refused(after):
    wire = ScriptedWire()
    with pytest.raises(ValueError, match="after"):
        run(_transport(wire).list_received(after=after))
    assert not wire.seen


def test_who_describes_a_call_has_only_that_one():
    own = {"inbox": InboxShape(path="/transaction/{company_id}/orders/incoming/status?limit={limit}", items="data",
                               id_field="integrationId", file_path="/transaction/{company_id}/orders/{id}",
                               confirm_path="/transaction/{company_id}/orders/{id}/read"),
           "responses": ResponseShape(path="/transaction/{company_id}/orders/{id}/{word}", words={"accepted": "ok"})}
    wire = ScriptedWire(_page(_listed()), _given(b"<Order/>"), ok(), ok())
    transport = _transport(wire, extra=own)
    assert run(transport.list_received(limit=5)).next is None
    assert run(transport.fetch_received(KEY)).content == b"<Order/>"
    run(transport.confirm_received(KEY))
    run(transport.send_response(KEY, "accepted"))
    assert _asked(wire) == ["GET /orders/incoming/status?limit=5", f"GET /orders/{KEY}", f"POST /orders/{KEY}/read",
                            f"POST /orders/{KEY}/ok"]


# ── un documento ───────────────────────────────────────────────────────────


def test_a_document_comes_in_xml_and_stays_unread():
    content = sale(renderer="ubl")[0].content
    wire = ScriptedWire(_given(content))
    found = run(_transport(wire).fetch_received(KEY))
    assert _asked(wire) == [f"GET /invoices/incoming?integrationId={KEY}&includeRead=true"]
    assert wire.seen[0].headers["accept"] == "application/xml"
    assert (found.content, found.filename, found.raw) == (content, f"{KEY}.xml", {"list": "invoices"})


def test_a_document_is_looked_for_in_every_list():
    content = sale(renderer="ubl", kind=DocumentType.CREDIT_NOTE)[0].content
    wire = ScriptedWire(NOTHING, NOTHING, ok(FORBIDDEN, 403), _given(content, KEY.upper()))
    assert run(_transport(wire).fetch_received(KEY)).raw == {"list": "selfbillingcreditnotes"}
    assert wire.calls == [f"GET {PLACE}/{name}/incoming" for name in LISTS]


def test_a_document_that_is_in_no_list():
    with pytest.raises(ProviderError, match="non ce n'è uno con questo identificativo"):
        run(_transport(ScriptedWire(*[NOTHING] * 4)).fetch_received(KEY))


@pytest.mark.parametrize(("reply", "said"), [
    (_given(b"<Invoice/>", "6b928ef1-fb0d-4b9a-a56f-b5dbca7a0fd4"), "porta un altro documento"),
    (httpx.Response(200, text="<html><body>Underhåll</body></html>"), "non porta un documento"),
    (_page(_listed()), "non porta un documento")])
def test_an_answer_with_something_else_is_not_the_document(reply, said):
    with pytest.raises(ProviderError, match=said):
        run(_transport(ScriptedWire(reply)).fetch_received(KEY))


@pytest.mark.parametrize("asked", ["fetch_received", "confirm_received"])
def test_an_empty_identifier_asks_nothing(asked):
    """Senza il filtro risponderebbe, e si segnerebbe, un documento qualunque."""
    wire = ScriptedWire()
    with pytest.raises(ProviderError, match="non ce n'è uno"):
        run(getattr(_transport(wire), asked)(""))
    assert not wire.seen


# ── il segno di lettura ────────────────────────────────────────────────────


def test_a_document_is_marked_by_reading_it_alone():
    """«Retrieve unread … and mark them as read»: una GET che scrive, con un documento solo."""
    wire = ScriptedWire(_read())
    assert run(_transport(wire).confirm_received(KEY)) is None
    assert _asked(wire) == [f"GET /invoices/incoming/readinvoices?integrationId={KEY}&limit=1"]


def test_every_list_has_its_own_reading():
    wire = ScriptedWire(NOTHING, NOTHING, NOTHING, _read())
    run(_transport(wire).confirm_received(KEY))
    assert wire.calls == [f"GET {PLACE}/{name}/incoming/read{name}" for name in LISTS]


def test_a_document_already_marked_stays_marked():
    wire = ScriptedWire(*[NOTHING] * 4, NOTHING, _page(_listed(read_at="2026-09-28T10:16:00.000Z")))
    assert run(_transport(wire).confirm_received(KEY)) is None
    assert _asked(wire)[4:] == [f"GET /{name}/incoming/status?integrationId={KEY}&includeRead=true"
                                for name in LISTS[:2]]


def test_a_document_that_does_not_exist_cannot_be_marked():
    with pytest.raises(ProviderError, match="non ce n'è uno con questo identificativo"):
        run(_transport(ScriptedWire(*[NOTHING] * 8)).confirm_received(KEY))


@pytest.mark.parametrize("reply", [_read("6b928ef1-fb0d-4b9a-a56f-b5dbca7a0fd4"), ok({"status": "success"}),
                                   httpx.Response(200, text="<html></html>")])
def test_a_mark_on_another_document_is_told(reply):
    with pytest.raises(ProviderError):
        run(_transport(ScriptedWire(reply)).confirm_received(KEY))


def test_who_confirms_reads_only_what_is_unread():
    """Senza, ogni giro scorrerebbe tutto l'archivio e consegnerebbe di nuovo i documenti già presi."""
    content = sale(renderer="ubl")[0].content
    waiting = [KEY]

    def listed(request: httpx.Request) -> httpx.Response:
        return _page(*(_listed(key) for key in waiting)) if request.url.params["offset"] == "0" else NOTHING

    def marked(_request: httpx.Request) -> httpx.Response:
        waiting.clear()
        return _read()

    wire = ScriptedWire(routes={
        "GET /invoices/incoming/status": listed, "GET /invoices/incoming": _given(content),
        "GET /invoices/incoming/readinvoices": marked, "GET /incoming/status": NOTHING})
    found, = _everything(_transport(wire), confirm=True)
    assert found.content == content and not waiting
    lists = [one.url.params for one in wire.seen if one.url.path.endswith("/status")]
    assert lists and not any("includeRead" in params for params in lists)

    waiting.append(KEY)
    transport = _transport(wire)
    wire.seen.clear()
    assert len(_everything(transport)) == 1
    lists = [one.url.params for one in wire.seen if one.url.path.endswith("/status")]
    assert lists and all(params["includeRead"] == "true" for params in lists)


# ── la notifica di un arrivo ───────────────────────────────────────────────


@pytest.mark.parametrize("kind", ["Invoice", "CreditNote"])
def test_an_arrival_is_announced(kind):
    found = _transport(ScriptedWire()).parse_received({**ARRIVED, "documentType": kind})
    assert (found.provider_id, found.number) == ("6b928ef1-fb0d-4b9a-a56f-b5dbca7a0fd4", "123456-INV")
    assert found.received_at == datetime(2026, 8, 19, 9, 25, 36, 512000, tzinfo=UTC)


@pytest.mark.parametrize("changed", [
    {"documentType": "Order"}, {"documentType": "InvoiceResponse"}, {"documentType": None}, {"direction": "outgoing"},
    {"eventType": "document_delivery"}, {"integrationId": None}])
def test_everything_else_is_not_an_invoice_that_arrived(changed):
    assert _transport(ScriptedWire()).parse_received({**ARRIVED, **changed}) is None


def test_an_arrival_is_not_the_status_of_a_sent_document():
    assert _transport(ScriptedWire()).parse_notification(ARRIVED) is None


# ── la risposta a una fattura ──────────────────────────────────────────────


def test_an_answer_goes_as_an_invoice_response():
    rendered, invoice = sale(renderer="ubl")
    wire = ScriptedWire(_given(rendered.content), ok(ANSWERED))
    run(_transport(wire).send_response(KEY, "refused", reason="REF", note="Manca l'ordine", on=date(2026, 12, 28)))
    request = wire.seen[1]
    assert (request.method, str(request.url)) == ("POST", f"{BASE}/invoiceresponses/outgoing")
    assert request.headers["content-type"] == "application/xml" and request.headers["accept"] == "application/json"
    assert request.headers["authorization"] == "chiave"
    text = request.content.decode()
    assert f"<cbc:ID>{request.headers['idempotency-key']}</cbc:ID>" in text
    for piece in ("<cbc:ResponseCode>RE</cbc:ResponseCode>", "<cbc:EffectiveDate>2026-12-28</cbc:EffectiveDate>",
                  '<cbc:StatusReasonCode listID="OPStatusReason">REF</cbc:StatusReasonCode>',
                  "<cbc:StatusReason>Manca l'ordine</cbc:StatusReason>", f"<cbc:ID>{invoice.number}</cbc:ID>"):
        assert piece in text


def test_after_a_lost_answer_the_same_one_goes_again():
    """La chiamata non porta una fattura: si dice che il fornitore non risponde, e si rifà con la stessa chiave."""
    content = sale(renderer="ubl")[0].content
    wire = ScriptedWire(_given(content), lost(), _given(content), ok(ANSWERED))
    transport = _transport(wire)
    with pytest.raises(ProviderUnreachable) as failed:
        run(transport.send_response(KEY, "accepted"))
    assert not isinstance(failed.value, OutcomeUnknown)
    run(transport.send_response(KEY, "accepted"))
    first, second = wire.seen[1], wire.seen[3]
    assert first.headers["idempotency-key"] == second.headers["idempotency-key"] and first.content == second.content


@pytest.mark.parametrize(("reply", "kind", "said"), [
    (ok(INVALID, 422), ProviderError, "Invalid payload: Invoice does not conform to UBL 2.1"),
    (ok(FORBIDDEN, 403), CredentialsRejected, "Missing permission"),
    (ok({"status": "success", "data": {"message": "InvoiceResponse sent"}}), ProviderError, "Mandarla di nuovo")])
def test_an_answer_that_did_not_go_is_told(reply, kind, said):
    wire = ScriptedWire(_given(sale(renderer="ubl")[0].content), reply)
    with pytest.raises(ProviderError, match=said) as failed:
        run(_transport(wire).send_response(KEY, "accepted"))
    assert type(failed.value) is kind and len(wire.seen) == 2


@pytest.mark.parametrize(("response", "reason", "kind"), [
    ("disputed", "REF", NotSupported), ("refused", "", ValueError), ("refused", "Manca l'ordine", ValueError)])
def test_an_answer_that_cannot_be_written_asks_nothing(response, reason, kind):
    wire = ScriptedWire()
    with pytest.raises(kind):
        run(_transport(wire).send_response(KEY, response, reason=reason))
    assert not wire.seen


def test_a_document_that_does_not_say_who_wrote_it_gets_no_answer():
    wire = ScriptedWire(_given(b"<Invoice/>"))
    with pytest.raises(ValidationError):
        run(_transport(wire).send_response(KEY, "accepted"))
    assert len(wire.seen) == 1


# ── la forma della 0.12 ────────────────────────────────────────────────────


@pytest.mark.filterwarnings("ignore::einvoice.errors.SandboxNotApplied")
def test_the_form_of_0_12_reads_and_finds_credit_notes_too():
    wire = ScriptedWire(_page(_listed()), NOTHING, _page(_listed()))
    transport = get_transport("hub", TransportConfig(name="qvalia", wire=wire, **KEYS))
    assert isinstance(transport, QvaliaTransport) and transport.operations >= {"receive", "confirm", "respond"}
    assert len(run(transport.list_received())) == 1
    assert run(transport.fetch_status(KEY)).status == "delivered"
    assert wire.calls[-1] == f"GET {PLACE}/creditnotes/outgoing/status"
