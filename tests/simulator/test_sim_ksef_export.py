"""I pacchetti di KSeF nel simulatore: stesse regole, chiavi vere, un altro host per le parti."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

pytest.importorskip("cryptography")

import httpx
from sim_tools import adapter, run

from einvoice.errors import ProviderError, ProviderUnreachable, RateLimited
from einvoice.mock import MockClock
from einvoice.simulator import simulated_wire
from einvoice.simulator.server import SimulatorServer
from einvoice.transport import _ksef_export
from einvoice.transport import ksef as adapter_module

KSEF, NIP = "ksef", "5260001246"
#: Un lunedì a mezzogiorno, avanti sull'orologio vero: nessun token sembra già scaduto.
MONDAY = datetime(2090, 1, 9, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    async def pause(seconds: float) -> None:
        return None

    monkeypatch.setattr(_ksef_export, "_sleep", pause)


def _buyer(wire=None, extra=None, **options):
    wire = wire or simulated_wire(KSEF, clock=MockClock(MONDAY), company_id=NIP, **options)
    return adapter(KSEF, wire=wire, company_id=NIP, extra=extra or {}), wire


async def _all(documents):
    return [document async for document in documents]


def _asked(wire, *operations):
    return [exchange.operation for exchange in wire.log if exchange.operation in operations]


def test_a_package_brings_what_the_single_files_bring():
    transport, wire = _buyer()
    one_by_one = run(_all(transport.received()))
    together, _wire = _buyer(wire, {"use_exports": True})
    found = run(_all(together.received()))
    assert len(found) == 6
    told = [[(d.provider_id, d.content, d.received_at, d.sender, d.number, d.issued_on, d.filename)
             for d in documents] for documents in (one_by_one, found)]
    assert told[0] == told[1]
    parts = _asked(wire, "export_part")
    assert len(parts) > 1 and _asked(wire, "export", "file") == ["file"] * 6 + ["export"]
    assert _asked(wire, "export_status") == ["export_status"] * len(parts), "un indirizzo nuovo per ogni parte"


def test_the_package_ends_where_the_archive_is_complete():
    clock = MockClock(MONDAY)
    transport, wire = _buyer(simulated_wire(KSEF, clock=clock, company_id=NIP))
    page = run(transport.export_received())
    assert page.complete_until == MONDAY - timedelta(minutes=1)
    empty = run(transport.export_received(since=MONDAY))
    assert len(empty) == 0 and empty.complete_until == MONDAY, "l'archivio non è completo fino a lì"
    clock.advance(minutes=30)
    wire.arrive(page.documents[0].content)
    assert len(run(transport.export_received(since=page.complete_until))) == 0, "è di quest'ultimo minuto"
    clock.advance(minutes=2)
    assert len(run(transport.export_received(since=page.complete_until))) == 1


def test_a_cut_package_is_continued():
    transport, wire = _buyer(extra={"use_exports": True})
    wire.provider.service.exports.most = 2
    found = run(_all(transport.received()))
    assert [d.provider_id for d in found] == [arrival.key for arrival in wire.arrivals]
    assert _asked(wire, "export") == ["export"] * 5, "ogni pacchetto ripete l'ultima del precedente"


def test_the_package_takes_its_time():
    clock = MockClock(MONDAY)
    transport, wire = _buyer(simulated_wire(KSEF, clock=clock, company_id=NIP, step=90), {"export_wait": 0})
    with pytest.raises(ProviderUnreachable, match="ancora preparando"):
        run(transport.export_received())
    clock.advance(seconds=90)
    assert len(run(transport.export_received())) == 6
    assert _asked(wire, "export") == ["export"]


def test_ten_packages_at_a_time():
    transport, _wire = _buyer(extra={"export_wait": 0}, step=3600)
    for day in range(10):
        with pytest.raises(ProviderUnreachable):
            run(transport.export_received(since=MONDAY - timedelta(days=day + 1)))
    with pytest.raises(ProviderError, match="21182"):
        run(transport.export_received(since=MONDAY - timedelta(days=11)))


def test_twenty_packages_an_hour():
    clock = MockClock(MONDAY)
    transport, _wire = _buyer(simulated_wire(KSEF, clock=clock, company_id=NIP, provider_limits=True))
    for _ in range(20):
        run(transport.export_received())
        clock.advance(seconds=30)
    with pytest.raises(RateLimited):
        run(transport.export_received())


def test_a_key_that_cannot_be_read_is_told_by_the_state(monkeypatch):
    transport, _wire = _buyer()
    monkeypatch.setattr(adapter_module, "encrypt_session_key", lambda key, certificate: "AAAA")
    with pytest.raises(ProviderError, match="415"):
        run(transport.export_received())


def _ask(transport, method, path, **options):
    async def ask():
        async with transport._client() as client:
            return await transport._call(client, method, path, **options)
    return run(ask())


def _order(transport, **changes):
    async def ask():
        async with transport._client() as client:
            _key, _iv, encryption = await transport._encryption(client)
            period = {"dateType": "PermanentStorage", "from": "2090-01-01T00:00:00Z"}
            return await transport._call(client, "POST", "/invoices/exports", json={
                "encryption": encryption, "filters": {"subjectType": "Subject2", "dateRange": period}, **changes})
    return run(ask())["referenceNumber"]


@pytest.mark.parametrize(("changes", "code"), [
    ({"encryption": {}}, 21405), ({"encryption": None}, 21405), ({"filters": None}, 21405),
    ({"filters": {"subjectType": "Subject2", "dateRange": {"dateType": "PermanentStorage"}}}, 21405),
    ({"filters": {"subjectType": "Subject2", "dateRange": {
        "dateType": "PermanentStorage", "from": "2089-09-01T00:00:00Z"}}}, 21405)])
def test_an_order_outside_the_documented_limits_is_refused(changes, code):
    transport, _wire = _buyer()
    with pytest.raises(ProviderError, match=str(code)):
        _order(transport, **changes)


def test_the_state_lasts_a_week_and_belongs_to_who_ordered():
    clock = MockClock(MONDAY)
    transport, wire = _buyer(simulated_wire(KSEF, clock=clock))
    reference = _order(transport)
    other = adapter(KSEF, wire=wire, company_id="1111111111")
    with pytest.raises(ProviderError, match="21175"):
        _ask(other, "GET", f"/invoices/exports/{reference}")
    package = _ask(transport, "GET", f"/invoices/exports/{reference}")["package"]
    assert package["invoiceCount"] == 6 and package["compressionType"] == "Zip" and not package["isTruncated"]
    clock.advance(days=2)
    assert _ask(transport, "GET", f"/invoices/exports/{reference}")["status"]["code"] == 210
    clock.advance(days=6)
    with pytest.raises(ProviderError, match="410"):
        _ask(transport, "GET", f"/invoices/exports/{reference}")


def test_the_parts_answer_to_their_address_only():
    clock = MockClock(MONDAY)
    transport, wire = _buyer(simulated_wire(KSEF, clock=clock))
    package = _ask(transport, "GET", f"/invoices/exports/{_order(transport)}")["package"]
    url = package["parts"][0]["url"]
    assert httpx.URL(url).host == "ksef-api-storage.simulator.invalid"

    def get(address, headers=None):
        async def ask():
            async with wire.http(timeout=5) as client:
                return (await client.get(address, headers=headers)).status_code
        return run(ask())

    assert get(url) == 200
    assert get(url, {"Authorization": "Bearer x"}) == 400, "il token non va mandato lì"
    assert get(url.partition("?")[0]) == get(url.replace("-001.", "-002.")) == 403
    clock.advance(minutes=31)
    assert get(url) == 403


def test_a_fault_on_a_part_does_not_lose_the_order():
    transport, wire = _buyer(scenario="unreachable*3@export_part")
    with pytest.raises(ProviderUnreachable):
        run(transport.export_received())
    assert len(run(transport.export_received())) == 6 and _asked(wire, "export") == ["export"]


def test_the_simulator_behind_a_port_gives_the_parts_itself():
    with SimulatorServer(KSEF, company_id=NIP) as server:
        transport = adapter(KSEF, environment="simulator", sandbox_base_url=server.url, company_id=NIP)
        page = run(transport.export_received())
        assert len(page) >= 5 and all(document.content for document in page)
        assert _asked(server.wire, "export_part")
