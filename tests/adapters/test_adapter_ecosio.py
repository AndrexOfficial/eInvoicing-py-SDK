"""ecosio, contro le pagine di https://connect.ecosio.com/reference, lette il 2026-12-26.

La casella: ``getmessagelist``, ``getreceivedmessage``, ``callback``. L'archivio di un invio:
``get_api-v1-documents-messageid``. L'invio e lo stato sono in ``test_presets_networks.py``.
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import zipfile
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx
import pytest

from einvoice.errors import CredentialsRejected, ProviderError, ProviderUnreachable, RateLimited
from einvoice.mock import MockClock
from einvoice.simulator import simulated_wire
from einvoice.simulator.model import SimRequest
from einvoice.transport import transport_for_provider
from einvoice.transport.adapters.ecosio import EcosioTransport
from einvoice.transport.base import TransportConfig
from einvoice.transport.generic_hub import GenericHubTransport
from einvoice.transport.registry import get_transport
from wire_tools import ScriptedWire, lost, ok, sale

HOSTS = {"sandbox": "https://api.test.ecosio-hub.com/api/v1", "production": "https://api.ecosio-hub.com/api/v1"}
KEYS = {"username": "utente", "password": "chiave-utente", "app_key": "chiave-app"}
BASIC = "Basic " + base64.b64encode(b"utente:chiave-utente").decode()
MONDAY = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)

# ── le risposte delle pagine ───────────────────────────────────────────────
KEY = "70d4ec9d-33f9-46c1-94fc-93548dad7612"
MESSAGE = {
    "messageId": KEY, "senderUuid": "45c2dae5-4235-45b0-98c2-c2342b10919f", "senderName": "ecosio API Test Sender",
    "receiverUuid": "4ac1e432-f900-424f-92ab-edd501812342", "receiverName": "ecosio API Test Receiver",
    "receivedAt": "2023-09-22T14:25:03Z", "state": "PROCESSED", "messageSize": 1212341,
    "documentTypeId": "XML_4p1_ebInterface", "mimeType": "XML", "charset": "UTF-8", "fileName": f"{KEY}.xml",
    "lastChanged": "2023-09-22T14:26:00Z", "reference": "4711"}
LISTED = {"messages": [MESSAGE], "availableMessages": "12"}
UNKNOWN = {"failure": {"errorCode": "160", "reason": "MESSAGE_RETRIEVAL_FAILED_MESSAGE_ID_UNKNOWN",
                       "details": "Unknown messageId", "reference": "0441e9b0-993f-11eb-943c-91d1a9b71250c"}}
NOT_READY = {"failure": {"errorCode": "364", "reason": "MESSAGE_NOT_IN_APPROPRIATE_STATE",
                         "details": "The message is not in a state where the documents can be processed."}}


def _transport(wire: Any, environment: str = "sandbox", **given: Any) -> Any:
    return transport_for_provider("ecosio", wire=wire, environment=environment, **{**KEYS, **given})


def run(work: Any) -> Any:
    return asyncio.run(work)


def _everything(transport: Any, **asked: Any) -> list[Any]:
    async def read() -> list[Any]:
        return [document async for document in transport.received(**asked)]
    return run(read())


def _file(content: bytes, key: str = KEY) -> httpx.Response:
    return ok({**MESSAGE, "messageId": key, "message": base64.b64encode(content).decode()})


def _archive() -> bytes:
    """I nomi dell'esempio pubblicato."""
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w") as archive:
        for part in ("ack.xml", "final.pdf", "final_signature.xml", "final.xml", "original.xml"):
            archive.writestr(f"a13cfd22-27b4-11ef-835a-45785384f543_{part}", b"<a/>")
    return packed.getvalue()


# ── la casella ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("environment", ["sandbox", "production"])
def test_the_list_of_the_page(environment):
    wire = ScriptedWire(ok(LISTED))
    page = run(_transport(wire, environment).list_received())
    request = wire.seen[0]
    assert (request.method, str(request.url)) == ("GET", f"{HOSTS[environment]}/fetch?limit=30&offset=0")
    assert request.headers["authorization"] == BASIC and request.headers["x-app-key"] == "chiave-app"
    found, = page
    assert (found.provider_id, found.sender, found.filename) == (KEY, "ecosio API Test Sender", f"{KEY}.xml")
    assert found.received_at == datetime(2023, 9, 22, 14, 25, 3, tzinfo=UTC)
    assert found.raw["documentTypeId"] == "XML_4p1_ebInterface" and found.content is None and page.next is None
    assert found.confirmed is None, "PROCESSED può voler dire solo consegnato: dipende dallo «state mode»"


def test_the_pages_start_at_multiples_of_thirty():
    """``offset``: «multipleOf 30». ``limit``: «Setting this value above 30 will have no effect»."""
    full = ok({"messages": [{**MESSAGE, "messageId": f"m-{n}"} for n in range(30)], "availableMessages": "31"})
    wire = ScriptedWire(full, full, ok({"messages": [], "availableMessages": "0"}))
    transport, after, asked = _transport(wire), None, []
    while True:
        page = run(transport.list_received(after=after, limit=7))
        asked.append(dict(wire.seen[-1].url.params))
        if page.next is None:
            break
        after = page.next
    assert asked == [{"limit": "30", "offset": str(first)} for first in (0, 30, 60)]


def test_the_day_is_looked_at_here():
    """L'elenco non ha un filtro sulla data: le pagine si leggono tutte."""
    old = {**MESSAGE, "messageId": "vecchio", "receivedAt": "2023-09-20T10:00:00Z"}
    wire = ScriptedWire(ok({"messages": [MESSAGE, old], "availableMessages": "0"}))
    page = run(_transport(wire).list_received(since=date(2023, 9, 22)))
    assert [one.provider_id for one in page] == [KEY] and "2023" not in str(wire.seen[0].url)


def test_a_message_brings_its_file():
    content = sale(renderer="ubl")[0].content
    wire = ScriptedWire(_file(content))
    found = run(_transport(wire).fetch_received(KEY))
    assert str(wire.seen[0].url) == f"{HOSTS['sandbox']}/msg/{KEY}"
    assert found.content == content and found.filename == f"{KEY}.xml"
    assert "message" not in found.raw and found.raw["reference"] == "4711"


def test_an_order_does_not_hide_the_invoice_after_it():
    """La casella porta anche messaggi EDIFACT: si dicono, e non si confermano da soli."""
    listed = [{**MESSAGE, "messageId": "ordine", "documentTypeId": "ORDERS"}, {**MESSAGE, "messageId": "fattura"}]
    wire = ScriptedWire(ok({"messages": listed, "availableMessages": "0"}), _file(b"UNB+UNOC:3+x'", "ordine"),
                        _file(b"<Invoice/>", "fattura"), httpx.Response(204),
                        ok({"messages": listed[:1], "availableMessages": "0"}))
    order, invoice = _everything(_transport(wire), confirm=True)
    assert "non porta un documento" in order.problem and order.raw["documentTypeId"] == "ORDERS"
    assert invoice.content == b"<Invoice/>" and not invoice.problem
    assert [call for call in wire.calls if "callback" in call] == ["POST /api/v1/callback/fattura"]


def test_the_confirmation_is_the_positive_callback():
    wire = ScriptedWire(httpx.Response(204))
    assert run(_transport(wire).confirm_received(KEY)) is None
    request, = wire.seen
    assert (request.method, str(request.url)) == ("POST", f"{HOSTS['sandbox']}/callback/{KEY}")
    assert json.loads(request.content) == {"result": True}
    assert request.headers["content-type"] == "application/json" and request.headers["x-app-key"] == "chiave-app"


@pytest.mark.parametrize("reply, kind", [
    (ok({"failure": {"errorCode": "200", "reason": "ARGUMENT_NULL", "details": "No id found"}}, 400), ProviderError),
    (ok({"failure": {"errorCode": "104", "reason": "USER_NOT_PERMITTED"}}, 403), CredentialsRejected),
    (lost(), ProviderUnreachable)])
def test_a_confirmation_that_did_not_work_is_told(reply, kind):
    """Una risposta persa non è un invio dall'esito sconosciuto: la conferma si rifà."""
    wire = ScriptedWire(reply)
    with pytest.raises(ProviderError) as found:
        run(_transport(wire).confirm_received(KEY))
    assert type(found.value) is kind and len(wire.seen) == 1


def test_too_many_requests_stop_the_reading():
    """«Every 5 minutes the cache will be cleared automatically»: quanto aspettare non lo dice la risposta."""
    refused = ok({"failure": {"errorCode": "130", "reason": "TOO_MANY_REQUESTS_RECEIVED"}}, 429)
    wire = ScriptedWire(ok(LISTED), routes={f"GET /msg/{KEY}": refused})
    with pytest.raises(RateLimited):
        _everything(_transport(wire))
    assert wire.calls[0] == "GET /api/v1/fetch" and set(wire.calls[1:]) == {f"GET /api/v1/msg/{KEY}"}


# ── i documenti di un invio ────────────────────────────────────────────────


def test_the_documents_of_a_message():
    wire = ScriptedWire(httpx.Response(200, content=_archive(), headers={"Content-Type": "application/zip"}))
    proof, = run(_transport(wire).fetch_evidence(KEY))
    request = wire.seen[0]
    assert str(request.url) == f"{HOSTS['sandbox']}/documents/{KEY}"
    assert request.headers["accept"] == "application/zip"
    assert (proof.kind, proof.filename, proof.provider_id) == ("original", f"{KEY}.zip", KEY)
    with zipfile.ZipFile(io.BytesIO(proof.content)) as archive:
        assert len(archive.namelist()) == 5


@pytest.mark.parametrize("reply", [httpx.Response(202), ok(NOT_READY, 409)])
def test_a_message_still_on_its_way_has_no_documents_yet(reply):
    """«The message is not yet in a final state. Please try again later»."""
    assert run(_transport(ScriptedWire(reply)).fetch_evidence(KEY)) == []


@pytest.mark.parametrize("reply, kind, told", [
    (ok(UNKNOWN, 404), ProviderError, "MESSAGE_RETRIEVAL_FAILED"),
    (ok({"failure": {"errorCode": "102", "reason": "CREDENTIALS_INVALID"}}, 401), CredentialsRejected, "401"),
    (httpx.Response(200, text="<html><body>Wartung</body></html>"), ProviderError, "non porta un documento")])
def test_what_is_wrong_is_not_a_not_yet(reply, kind, told):
    with pytest.raises(ProviderError) as found:
        run(_transport(ScriptedWire(reply)).fetch_evidence(KEY))
    assert type(found.value) is kind and told in str(found.value)


# ── la forma della 0.12 ────────────────────────────────────────────────────


@pytest.mark.filterwarnings("ignore::einvoice.errors.SandboxNotApplied")
def test_the_form_of_0_12_reads_the_inbox_too():
    config = {"username": "utente", "password": "chiave-utente", "extra": {"app_key": "chiave-app"}}
    wire = ScriptedWire(ok(LISTED))
    transport = get_transport("hub", TransportConfig(name="ecosio", wire=wire, **config))
    assert isinstance(transport, EcosioTransport) and transport.operations >= {"receive", "confirm", "evidence"}
    assert len(run(transport.list_received())) == 1
    assert str(wire.seen[0].url) == f"{HOSTS['sandbox']}/fetch?limit=30&offset=0"
    own = get_transport("hub", TransportConfig(name="ecosio", base_url="https://hub.example.com", **config))
    assert type(own) is GenericHubTransport


# ── il simulatore ──────────────────────────────────────────────────────────


def _simulated(scenario: str = "auto") -> tuple[Any, Any, MockClock]:
    clock = MockClock(MONDAY)
    wire = simulated_wire("ecosio", scenario=scenario, clock=clock)
    return transport_for_provider("ecosio", wire=wire, environment="simulator"), wire, clock


def test_the_inbox_without_the_network():
    transport, wire, _clock = _simulated()
    keys = [arrival.key for arrival in wire.arrivals]
    page = run(transport.list_received())
    assert [one.provider_id for one in page] == keys[::-1], "dal più recente"
    assert {one.raw["state"] for one in page} == {"DELIVERED"}
    run(transport.fetch_received(keys[0]))
    run(transport.fetch_received(keys[1]))
    run(transport.confirm_received(keys[1]))
    states = {one.provider_id: one.raw["state"] for one in run(transport.list_received())}
    assert [states[key] for key in keys[:3]] == ["FETCHED", "PROCESSED", "DELIVERED"]
    assert [arrival.confirmed for arrival in wire.arrivals[:3]] == [False, True, False]


def test_the_documents_arrive_with_the_outcome():
    transport, _wire, clock = _simulated("late_acceptance:1")
    sent = run(transport.transmit(*sale(renderer="ubl")))
    clock.advance(timedelta(days=2))
    assert run(transport.fetch_evidence(sent.provider_id)) == []
    assert run(transport.fetch_status(sent.provider_id)).status == "pending"
    assert run(transport.fetch_status(sent.provider_id)).status in ("delivered", "rejected")
    proof, = run(transport.fetch_evidence(sent.provider_id))
    with zipfile.ZipFile(io.BytesIO(proof.content)) as archive:
        assert archive.namelist() == [f"{sent.provider_id}_{part}.xml" for part in ("original", "final", "ack")]
        assert "simulatore" in archive.read(archive.namelist()[-1]).decode()
    with pytest.raises(ProviderError, match="Unknown messageId"):
        run(transport.fetch_evidence("SIM-altro"))


@pytest.mark.parametrize("query", ["limit=30&offset=7", "limit=30&offset=-30", "limit=0&offset=0", "state=PROCESSED"])
def test_a_list_asked_badly_is_refused(query):
    _hub, wire, _clock = _simulated()
    request = SimRequest.build("GET", f"https://api.ecosio-hub.com.simulator.invalid/api/v1/fetch?{query}",
                               {"Authorization": BASIC, "X-APP-KEY": "chiave-app"}, b"")
    answer = wire.provider.handle(request)
    assert answer.status == 400 and json.loads(answer.body)["failure"]["reason"] == "ARGUMENT_NULL"
