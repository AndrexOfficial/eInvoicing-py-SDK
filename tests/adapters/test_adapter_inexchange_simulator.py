"""L'InExchange simulato, con l'adattatore di produzione davanti e con richieste scritte a mano.

Le regole sono quelle delle pagine di https://api.inexchange.com/docs/, lette il 2026-12-26.
"""
from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import UTC, date, datetime
from typing import Any

import httpx

from einvoice import Payment, get_renderer
from einvoice.mock import MockClock
from einvoice.simulator import simulated_wire, simulator_of
from einvoice.simulator.model import SimRequest
from einvoice.transport import transport_for_provider
from wire_tools import sale

KEY, COMPANY = "chiave-di-chi-integra", "635604692357550266"
#: Un file e un documento che lì non ci sono.
FILE = "urn:inexchangedocument:4a149d3d-da2d-4d77-9046-694e4ef7b111"
RECEIVED = "b52566be-7e82-43f3-bd54-00f6c1111111"


def run(work: Any) -> Any:
    return asyncio.run(work)


def _everything(transport: Any, **asked: Any) -> list[Any]:
    async def read() -> list[Any]:
        return [document async for document in transport.received(**asked)]
    return run(read())


def _payable() -> tuple[Any, Any]:
    """Una fattura che la rete simulata non scarta: dice quando si paga (BR-CO-25)."""
    invoice = replace(sale(renderer="ubl")[1], payments=[Payment(due_date=date(2027, 1, 31))])
    return get_renderer("ubl").render(invoice), invoice


def _simulated() -> tuple[Any, Any]:
    clock = MockClock(datetime(2026, 12, 7, 9, 0, tzinfo=UTC))
    wire = simulated_wire("inexchange", clock=clock, credentials={"api_key": KEY, "company_id": COMPANY})
    return transport_for_provider("inexchange", wire=wire, environment="simulator", api_key=KEY, company_id=COMPANY,
                                  extra={"document_format": "svefaktura"}), wire


def test_the_simulator_refuses_what_is_not_of_the_guide():
    transport, wire = _simulated()
    run(transport.transmit(*_payable()))
    uploaded = json.loads(wire.log.of("send")[0].request_body)["document"]["documentUri"]

    def answer(path: str, body: Any = None, *, method: str = "POST", **headers: str) -> Any:
        given = {"ClientToken": transport._access._shelf.token.value, "Content-Type": "application/json", **headers}
        request = httpx.Request(method, f"https://api.inexchange.com/v1/api{path}", json=body)
        return wire.provider.handle(SimRequest.build(method, str(request.url), given, request.content))

    entry = {"erpId": COMPANY, "validTo": "2026-12-07T09:10:00"}
    signing = "/clienttokens/create"
    assert answer(signing, entry, APIKey=KEY).status == 200, "la pagina di riferimento lo scrive minuscolo"
    assert answer(signing, {"erpId": COMPANY}, APIKey=KEY).status == 200, "senza scadenza vale per sempre"
    assert answer(signing, entry, APIKey="altra").status == answer(signing, entry).status == 401
    assert answer(signing, {**entry, "erpId": "altra"}, APIKey=KEY).status == 400
    assert {answer(signing, {**entry, "validTo": until}, APIKey=KEY).status
            for until in ("2026-12-07T08:59:00Z", "domani")} == {400}

    document = {"documentFormat": "svefaktura", "documentUri": uploaded}
    asked = {"sendDocumentAs": {"type": "Electronic"}, "document": document}
    assert answer("/documents/outbound", asked).status == 200
    assert answer("/documents/outbound", asked, ClientToken="altro").status == 401
    assert answer("/documents").status == 400, "manca il file"
    for wrong in ({**asked, "sendDocumentAs": {"type": "Fax"}}, {**asked, "document": {"documentUri": uploaded}},
                  {**asked, "document": {**document, "documentUri": FILE}}):
        assert answer("/documents/outbound", wrong).status == 400
    assert answer("/documents/outbound/list", {"take": 0}).status == 400
    assert answer("/documents/outbound/altro", method="GET").status == 404
    assert answer("/documents/handled", [RECEIVED]).status == 400 and answer(
        "/documents/handled", {"documents": [RECEIVED]}).status == 404


def test_what_arrives_leaves_the_list_when_it_is_confirmed():
    transport, wire = _simulated()
    first, second, *others = _everything(transport)
    assert first.invoices() and first.raw["documentType"] == "Invoice"
    run(transport.confirm_received(first.provider_id))
    left = run(transport.list_received())
    assert [one.provider_id for one in left] == [one.provider_id for one in (second, *others)]
    assert [arrival.confirmed for arrival in wire.arrivals][:2] == [True, False]
    assert len(_everything(transport, confirm=True)) == len(left.documents)
    assert run(transport.list_received()).documents == []


def test_a_trial_needs_nothing():
    transport = transport_for_provider("inexchange", environment="simulator")
    document = _payable()
    result = run(transport.transmit(*document))
    assert result.status == "submitted" and simulator_of(transport).document(result.provider_id)
    assert run(transport.fetch_status(result.provider_id)).status == "delivered"
    assert run(transport.recover(*document)).result.provider_id == result.provider_id
    assert run(transport.check()).ready
