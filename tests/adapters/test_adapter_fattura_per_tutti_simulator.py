"""Il Fattura per tutti simulato, con l'adattatore di produzione davanti e con richieste scritte a mano.

Le regole sono quelle di https://fatturapertutti.it/Portals/1/Demo%20api%20fxt%20V1_3_21.html, letta il
2026-12-26 (la pagina è descritta in ``test_adapter_fattura_per_tutti.py``).
"""
from __future__ import annotations

import asyncio
import base64
import json
from typing import Any

import pytest

from einvoice.errors import CredentialsRejected, DocumentRejected
from einvoice.simulator import simulated_wire
from einvoice.simulator.model import SimRequest
from einvoice.transport import transport_for_provider
from wire_tools import sale

BASE = "https://api.fatturapertutti.it"
#: Con i segni che in un percorso vanno scritti in un altro modo.
KEY, PASSWORD = "Chiave-9f3c/2b", "Pa ss%word#1"
WRITTEN = "Chiave-9f3c%2F2b/Pa%20ss%25word%231"
CONTENT = sale()[0].content


def run(work: Any) -> Any:
    return asyncio.run(work)


async def _all(documents: Any) -> list[Any]:
    return [document async for document in documents]


def _simulated(**options: Any) -> tuple[Any, Any]:
    wire = simulated_wire("fattura_per_tutti", **options)
    return transport_for_provider("fattura_per_tutti", wire=wire, api_key=KEY, password=PASSWORD), wire


def test_a_whole_cycle_in_the_simulator():
    transport, wire = _simulated(credentials={"api_key": KEY, "password": PASSWORD}, scenario="delivered")
    sent = run(transport.transmit(*sale()))
    assert sent.provider_id == "2026-12-26/2026/0007" == wire.documents[0].key
    status = run(transport.fetch_status(sent.provider_id))
    assert (status.status, status.sdi_status, status.sdi_id) == (
        "delivered", "consegnato", wire.documents[0].network_id)
    found = run(_all(transport.received()))
    assert [document.provider_id for document in found] == [arrival.key for arrival in wire.arrivals]
    (kept,) = run(transport.fetch_evidence(sent.provider_id))
    assert (kept.kind, kept.content, kept.environment) == ("original", CONTENT, "simulator")
    assert run(transport.recover(*sale())).result.provider_id == sent.provider_id
    with pytest.raises(DocumentRejected, match="già presente"):
        run(transport.transmit(*sale()))


def test_the_simulator_wants_the_two_credentials():
    for wrong in ({"api_key": "altra"}, {"password": "altra"}):
        wire = simulated_wire("fattura_per_tutti", credentials={"api_key": KEY, "password": PASSWORD})
        transport = transport_for_provider("fattura_per_tutti", wire=wire, **{
            "api_key": KEY, "password": PASSWORD, **wrong})
        with pytest.raises(CredentialsRejected):
            run(transport.transmit(*sale()))
        assert wire.documents == []


def _asked(wire: Any, path: str, body: Any) -> dict[str, Any]:
    return wire.provider.handle(SimRequest.build(
        "POST", BASE + path, {"Content-Type": "application/json"}, json.dumps(body).encode())).json()


def test_the_simulator_refuses_what_the_page_refuses():
    _transport, wire = _simulated()
    file = "data:text/xml;base64," + base64.b64encode(CONTENT).decode()
    twice = CONTENT.replace(b"</FatturaElettronicaBody>", b"</FatturaElettronicaBody><FatturaElettronicaBody/>")
    cases = [("/upload//p/2", {"fileName": "a.xml", "fileXml": file}, -5),
             ("/upload/k/p/3", {"fileName": "a.xml", "fileXml": file}, -25),
             ("/upload/k/p/2", {"fileXml": file}, -2),
             ("/upload/k/p/2", {"fileName": "a.xml", "fileXml": base64.b64encode(CONTENT).decode()}, -15),
             ("/upload/k/p/2", {"fileName": "a.xml", "fileXml": "data:text/xml;base64,PGEvPg=="}, -15),
             ("/upload/k/p/2", {"fileName": "a.xml",
                                "fileXml": "data:text/xml;base64," + base64.b64encode(twice).decode()}, -15),
             ("/statodocumento/k/p", {"data": "2026-12-26", "numero": "9"}, -28),
             ("/statodocumento/k/p", {"data": "26/12/2026", "numero": "9"}, -2),
             ("/listadocumenti/k/p", {"ciclo": "V", "numero": "9", "fileXml": True}, -28),
             ("/listadocumenti/k/p", {}, -2),
             ("/listadocumenti/k/p", {"ciclo": "A", "dataDal": "2026-01-01T00:00:00"}, -2),
             ("/listadocumenti/k/p", {"ciclo": "A", "dataDal": "2024-01-01T00:00:00",
                                      "dataAl": "2026-01-01T00:00:00"}, -2)]
    for path, body, code in cases:
        assert _asked(wire, path, body)["errorCode"] == code, path
    assert wire.documents == []
    assert _asked(wire, "/upload/k/p/2", {"fileName": "a.xml", "fileXml": file})["errorCode"] == 0


def test_the_saved_log_of_the_simulator_has_no_credentials(tmp_path):
    transport, wire = _simulated()
    run(transport.transmit(*sale()))
    saved = wire.log.save(tmp_path / "log.json").read_text()
    assert KEY not in saved and PASSWORD not in saved and WRITTEN.partition("/")[0] not in saved
    shown = wire.provider.service.shown(SimRequest.build("POST", f"{BASE}/upload/{WRITTEN}/2"))
    assert shown.path == "/upload/{apiKey}/{password}/2"
