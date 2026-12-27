"""L'Apix simulato, con l'adattatore di produzione davanti e con richieste scritte a mano.

Le regole sono quelle di https://wiki.apix.fi/rest-api-for-external-usage e
https://wiki.apix.fi/sha-256-usage-in-apix-webservices-api, lette il 2026-12-26.
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import zipfile
from dataclasses import replace
from datetime import UTC, date, datetime
from typing import Any
from urllib.parse import quote

from einvoice import Payment, get_renderer
from einvoice.mock import MockClock
from einvoice.simulator import simulated_wire, simulator_of
from einvoice.simulator.model import SimRequest
from einvoice.transport import transport_for_provider
from wire_tools import sale

OWNER, KEY = "18984859858", "8874926028"
INTERFACE = {"software": "Demosoft", "software_version": "1.0"}


def run(work: Any) -> Any:
    return asyncio.run(work)


def _everything(transport: Any, **asked: Any) -> list[Any]:
    async def read() -> list[Any]:
        return [document async for document in transport.received(**asked)]
    return run(read())


def _signed(*values: str) -> str:
    return "SHA-256:" + hashlib.sha256("+".join(values).encode()).hexdigest()


def _archive(**files: bytes) -> bytes:
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w") as archive:
        for name, content in files.items():
            archive.writestr(name.replace("__", "."), content)
    return packed.getvalue()


def _payable() -> Any:
    """Una fattura che la rete simulata non scarta: dice quando si paga (BR-CO-25)."""
    invoice = replace(sale(renderer="ubl")[1], payments=[Payment(due_date=date(2027, 1, 31))])
    return get_renderer("ubl").render(invoice), invoice


def _told(response: Any) -> str:
    """Il codice di una risposta del simulatore, o «vuota»."""
    text = response.body.decode("utf-8", "replace")
    return text.partition("<StatusCode>")[2].partition("<")[0] or ("vuota" if not text else "file")


def test_the_simulator_refuses_what_apix_would():
    clock = MockClock(datetime(2026, 12, 7, 9, 0, tzinfo=UTC))
    wire = simulated_wire("apix", clock=clock, credentials={"username": OWNER, "password": KEY})
    transport = transport_for_provider("apix", wire=wire, environment="simulator", username=OWNER,
                                       password=KEY, extra=INTERFACE)
    document = _payable()
    assert is_batch(run(transport.transmit(*document)).provider_id)
    archive = wire.log.of("send")[0].request_body

    def answer(body: bytes = archive, kind: str = "application/octet-stream", key: str = KEY,
               at: str = "20261207090000", **changes: str | None) -> str:
        values = {"soft": "Demosoft", "ver": "1.0", "TraID": OWNER, "t": at}
        query = {**values, "d": _signed(*values.values(), key), **changes}
        address = "https://api.apix.fi/invoices?" + "&".join(
            f"{name}={quote(value, safe='')}" for name, value in query.items() if value is not None)
        return _told(wire.provider.handle(SimRequest.build("PUT", address, {"Content-Type": kind}, body)))

    assert answer() == "1000"
    assert answer(key="altra") == answer(TraID="altro") == answer(soft="Altro") == "1004", "la firma non torna"
    assert answer(at="20261207080000") == answer(at="ieri") == "1004", "un istante di un'ora fa"
    assert answer(soft=None) == answer(d=None) == answer(t="") == "1012", "manca un parametro"
    assert answer(kind="application/xml") == "1012"
    assert answer(document[0].content) == answer(b"") == "1001", "non è uno ZIP"
    assert answer(_archive(a__xml=b"<a/>", b__xml=b"<b/>")) == answer(
        _archive(a__pdf=b"%PDF")) == "1001"


def is_batch(value: str | None) -> bool:
    return bool(value and value.startswith("SIM-"))


def test_the_terminal_of_the_simulator():
    """Una firma sbagliata riceve niente, e uno scarico che non dice ``markreceived`` segna il documento."""
    clock = MockClock(datetime(2026, 12, 7, 9, 0, tzinfo=UTC))
    wire = simulated_wire("apix", clock=clock)
    transport = transport_for_provider("apix", wire=wire)
    first, second, *_ = _everything(transport)
    assert not any(arrival.confirmed for arrival in wire.arrivals) and first.invoices()

    def download(storage: str, key: str) -> str:
        at = "20261207090000"
        return _told(wire.provider.handle(SimRequest.build(
            "GET", f"https://terminal.apix.fi/download?SID={storage}&t={at}&d={_signed(storage, at, key)}")))

    assert download(first.provider_id, "sbagliata") == download("altro", "x") == "vuota"
    assert download(first.provider_id, transport._keys[first.provider_id]) == "file"
    assert [arrival.confirmed for arrival in wire.arrivals][:2] == [True, False]
    run(transport.confirm_received(second.provider_id))
    assert [one.confirmed for one in run(transport.list_received())][:3] == [True, True, False]


def test_a_trial_needs_nothing():
    transport = transport_for_provider("apix", environment="simulator")
    result = run(transport.transmit(*_payable()))
    assert result.status == "submitted" and simulator_of(transport).document(result.provider_id)
    assert run(transport.check()).ready and _everything(transport)
