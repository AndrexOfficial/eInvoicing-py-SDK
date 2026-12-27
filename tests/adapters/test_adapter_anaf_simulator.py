"""L'e-Factura simulata, con l'adattatore di produzione davanti e i testi di ANAF.

Le frasi sono quelle delle pagine https://mfinante.gov.ro/static/10/eFactura/{upload,staremesaj,
listamesaje,descarcare}.html, lette il 2026-12-26.
"""
from __future__ import annotations

import io
import zipfile
from dataclasses import replace
from typing import Any

import pytest
from test_adapter_anaf import ABROAD, CONSUMER, NOON, _sale, run

from einvoice.errors import DocumentRejected, OutcomeUnknown, ProviderError
from einvoice.mock import MockClock
from einvoice.simulator import simulated_wire, simulator_of
from einvoice.simulator.model import SimRequest
from einvoice.transport import transport_for_provider


def _simulated(scenario: str = "auto", **options: Any) -> tuple[Any, Any]:
    given = {key: options.pop(key) for key in ("company_id", "extra") if key in options}
    wire = simulated_wire("efactura_anaf", scenario=scenario, clock=MockClock(NOON), **options)
    return transport_for_provider("efactura_anaf", wire=wire, **given), wire


def test_the_whole_life_of_an_invoice():
    transport, wire = _simulated()
    document = _sale(ABROAD)
    sent = run(transport.transmit(*document))
    assert run(transport.fetch_status(sent.provider_id)).status == "delivered"
    proof, = run(transport.fetch_evidence(sent.provider_id))
    with zipfile.ZipFile(io.BytesIO(proof.content)) as archive:
        assert proof.kind == "original" and archive.read(f"{sent.provider_id}.xml") == document[0].content
    assert [one.operation for one in wire.log] == ["send", "status", "status", "evidence"]
    transport, _ = _simulated("rejected")
    refused = run(transport.transmit(*_sale()))
    proof, = run(transport.fetch_evidence(refused.provider_id))
    assert proof.kind == "receipt" and proof.raw["errors"]


def test_an_answer_lost_in_the_simulator():
    for scenario, state in (("timeout_after", "received"), ("timeout_before", "unknown")):
        transport, _ = _simulated(scenario)
        with pytest.raises(OutcomeUnknown) as unknown:
            run(transport.transmit(*_sale()))
        assert run(transport.recover(*_sale(), raw=unknown.value.raw)).state == state


def test_the_pages_of_the_simulator(monkeypatch):
    monkeypatch.setattr("einvoice.simulator.services.anaf.AnafService.per_page", 2)
    transport, wire = _simulated(company_id="RO14388698")

    async def every() -> list[Any]:
        return [one async for one in transport.received()]

    found = run(every())
    assert sorted(one.provider_id for one in found) == sorted(one.key for one in wire.arrivals) and len(found) > 2
    assert len(wire.log.of("inbox")) == 3 and not [one.problem for one in found if one.problem]
    run(transport.send_response(found[0].provider_id, "disputed", note="Manca un collo"))
    answered, = [one for one in wire.arrivals if one.responses]
    assert answered.key == found[0].provider_id and answered.responses == [{"word": "RASP", "note": "Manca un collo"}]


def test_the_limits_of_a_day_in_the_simulator():
    transport, wire = _simulated(provider_limits=True)
    key = wire.arrivals[0].key
    for _ in range(10):
        run(transport.fetch_received(key))
    with pytest.raises(ProviderError, match="S-au facut deja 10 descarcari de mesaj in cursul zilei"):
        run(transport.fetch_received(key))
    wire.provider.network.environment.clock.advance(days=1)
    assert run(transport.fetch_received(key)).content


UPLOAD, LIST = "/prod/FCTEL/rest/upload", "/prod/FCTEL/rest/listaMesajeFactura"


@pytest.mark.parametrize("method, path, body, status, why", [
    ("POST", f"{UPLOAD}?standard=UBL", b"<a/>", 400, "Parametrii standard si cif sunt obligatorii"),
    ("POST", f"{UPLOAD}?standard=UBL&cif=1", b"", 400, "Trebuie sa aveti atasat in request un fisier de tip xml"),
    ("POST", f"{UPLOAD}?standard=XX&cif=1", b"<a/>", 200, "standard sunt UBL, CN, CII sau RASP"),
    ("POST", f"{UPLOAD}?standard=UBL&cif=123a", b"<a/>", 200, "CIF introdus= 123a nu este un numar"),
    ("POST", f"{UPLOAD}?standard=UBL&cif=1", b"<Invoice1/>", 200, "Cannot find the declaration of element"),
    ("POST", f"{UPLOAD}?standard=UBL&cif=1&extern=NU", b"<Invoice/>", 200, "valoarea acceptata este DA"),
    ("POST", f"{UPLOAD}?standard=RASP&cif=1", b'<header index_incarcare="1"/>', 200, "nu este valid"),
    ("GET", LIST, b"", 400, "Parametrii zile si cif sunt obligatorii"),
    ("GET", f"{LIST}?zile=61&cif=1", b"", 200, "Numarul de zile trebuie sa fie intre 1 si 60"),
    ("GET", f"{LIST}?zile=5&cif=1&filtru=X", b"", 200, "filtru sunt E, T, P sau R"),
    ("GET", f"{LIST}?zile=5&cif=1&filtru=T", b"", 200, "Nu exista mesaje in ultimele 5 zile"),
    ("GET", "/prod/FCTEL/rest/listaMesajePaginatieFactura?startTime=1&endTime=2&cif=1&pagina=1", b"", 200,
     "nu poate fi mai vechi de 60 de zile"),
    ("GET", "/prod/FCTEL/rest/stareMesaj?id_incarcare=15000", b"", 200, "Nu exista factura cu id_incarcare= 15000"),
    ("GET", "/prod/FCTEL/rest/descarcare", b"", 400, "Parametrul id este obligatoriu"),
    ("GET", "/prod/FCTEL/rest/descarcare?id=21", b"", 200, "Pentru id=21 nu exista inregistrata nici o factura"),
])
def test_the_simulator_refuses_in_the_words_of_anaf(method, path, body, status, why):
    _, wire = _simulated()
    answer = wire.provider.handle(SimRequest.build(
        method, f"https://api.anaf.ro{path}", {"Authorization": "Bearer x"}, body))
    assert answer.status == status and why in answer.body.decode()


def test_the_simulator_sees_the_wrong_service():
    for buyer, extra, why in ((ABROAD, {"extern": False}, "manca extern=DA"),
                              (replace(CONSUMER, tax_code="0" * 13), {"b2c": False}, "va su /uploadb2c")):
        transport, _ = _simulated(extra=extra)
        with pytest.raises(DocumentRejected, match=why):
            run(transport.transmit(*_sale(buyer)))
    assert simulator_of(transport_for_provider("efactura_anaf", environment="simulator")).arrivals
