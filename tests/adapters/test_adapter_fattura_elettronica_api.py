"""Fattura Elettronica API riceve: l'elenco col file dentro, il dettaglio, le notifiche.

Richieste e risposte sono quelle di
https://www.fattura-elettronica-api.it/docs/fattura-elettronica-api.yaml e di
https://www.fattura-elettronica-api.it/documentazione/, lette il 2026-12-26. L'invio e lo stato
sono in ``tests/test_presets_italy.py``. In fondo, l'adattatore di fronte al servizio simulato.
"""
from __future__ import annotations

import asyncio
import base64
import json
from datetime import UTC, date, datetime, timedelta, timezone
from typing import Any
from urllib.parse import parse_qsl

import httpx
import pytest

from einvoice.errors import CredentialsRejected, NotSupported, ProviderError, ProviderUnreachable
from einvoice.mock import MockClock
from einvoice.mock.sdi import build_receipt
from einvoice.signer import sign_cades
from einvoice.simulator import simulated_wire
from einvoice.simulator.model import SimRequest
from einvoice.simulator.server import SimulatorServer
from einvoice.transport import TransportConfig, get_transport, transport_for_provider
from einvoice.transport.adapters.fattura_elettronica_api import FatturaElettronicaApiTransport
from einvoice.transport.generic_hub import GenericHubTransport
from test_signer import PASSPHRASE, _make_p12
from wire_tools import ScriptedWire, lost, ok, sale

KEY = "fattura_elettronica_api"
LIVE = "https://fattura-elettronica-api.it/ws2.0/prod"
XML = sale()[0].content
WINTER = timezone(timedelta(hours=1))
BASIC = "Basic " + base64.b64encode(b"cliente:segreto").decode()


def _encoded(content: bytes) -> str:
    return base64.b64encode(content).decode()


def _received(number: int = 1234, content: bytes = XML, **changed: Any) -> dict[str, Any]:
    """La prima voce dell'esempio di «Ricezione delle fatture e aggiornamenti»."""
    return {"ricezione": 1, "id": number, "partita_iva": "09876543217", "sdi_fattura_base64": _encoded(content),
            "sdi_fattura_xml": XML.decode(), "sdi_identificativo": 7712345678,
            "sdi_data_aggiornamento": "2026-12-20 23:50:10", "sdi_messaggio": None,
            "sdi_nome_file": "IT01234567897_00007.xml", "origine": "S",
            "dati_documento": {"num_allegati": 0, "num_corpi": 1}, **changed}


def _sent(number: int = 1233) -> dict[str, Any]:
    """La seconda: un aggiornamento su una fattura trasmessa."""
    return {"ricezione": 0, "id": number, "sdi_identificativo": 7712345677, "sdi_stato": "CONS", "sdi_messaggio": None}


def _fea(*replies: Any, environment: str = "production", **given: Any) -> tuple[Any, ScriptedWire]:
    wire = ScriptedWire(*replies)
    return transport_for_provider(KEY, environment=environment, username="cliente", password="segreto", wire=wire,
                                  **given), wire


def _run(work: Any) -> Any:
    return asyncio.run(work)


async def _all(documents: Any) -> list[Any]:
    return [document async for document in documents]


def _query(request: httpx.Request) -> dict[str, str]:
    return dict(parse_qsl(request.url.query.decode(), keep_blank_values=True))


def _address(request: httpx.Request) -> tuple[str, str]:
    return request.method, str(request.url).partition("?")[0]


# ── l'elenco (GET /fatture) ────────────────────────────────────────────────


@pytest.mark.parametrize(("environment", "base"), [
    ("production", LIVE), ("sandbox", "https://fattura-elettronica-api.it/ws2.0/test")])
def test_the_list_is_asked_as_the_page_says(environment, base):
    fea, wire = _fea(ok([_received()]), environment=environment)
    page = _run(fea.list_received(since=datetime(2026, 12, 20, 9, 30, tzinfo=UTC)))
    [asked] = wire.seen
    assert type(fea) is FatturaElettronicaApiTransport and _address(asked) == ("GET", f"{base}/fatture")
    assert asked.headers["authorization"] == BASIC and asked.content == b""
    assert _query(asked) == {"solo_ricezioni": "true", "per_page": "50", "page": "1", "date_from": "2026-12-20 09:30:00"}
    assert page.next is None and page.environment == environment


def test_every_entry_has_its_file():
    """«sdi_fattura_base64 — documento originale (con eventuale firma digitale del mittente)»: una
    seconda richiesta non serve. La data è quella del fornitore, sull'orologio italiano."""
    fea, wire = _fea(ok([_received()]))
    [found] = _run(_all(fea.received()))
    assert len(wire.seen) == 1 and "date_from" not in _query(wire.seen[0])
    assert (found.provider_id, found.sdi_id, found.filename, found.content) == (
        "1234", "7712345678", "IT01234567897_00007.xml", XML)
    assert found.received_at == datetime(2026, 12, 20, 23, 50, 10, tzinfo=WINTER)
    assert found.confirmed is None and [invoice.number for invoice in found.invoices()] == ["2026/0007"]
    assert found.raw["origine"] == "S" and "sdi_fattura_base64" not in found.raw and "sdi_fattura_xml" not in found.raw


def test_a_signed_invoice_keeps_its_envelope():
    """L'originale firmato, scritto in base64, somiglia già a una firma in testo: si conservano i byte."""
    signed = sign_cades(XML, _make_p12()[0], PASSPHRASE)
    fea, _ = _fea(ok([_received(content=signed, sdi_nome_file="IT01234567897_00007.xml.p7m")]),
                  ok(_received(content=signed, sdi_nome_file=None)))
    [found] = _run(_all(fea.received()))
    assert found.content == signed and found.signed and found.xml == XML
    again = _run(fea.fetch_received("1234"))
    assert again.content == signed and again.filename == "1234.xml.p7m", "senza un nome lo dice il contenuto"


def test_what_was_sent_is_not_received():
    """Il filtro c'è già nella richiesta: una voce con ``ricezione`` 0 non passa lo stesso, e conta fra
    quelle della pagina."""
    fea, wire = _fea(ok([_received(1), _sent(2)]), ok([_received(3)]))
    page = _run(fea.list_received(limit=2))
    assert [document.provider_id for document in page] == ["1"] and page.next == "2"
    assert [document.provider_id for document in _run(fea.list_received(after=page.next, limit=2))] == ["3"]
    assert [_query(request) for request in wire.seen] == [
        {"solo_ricezioni": "true", "per_page": "2", "page": page} for page in ("1", "2")]


def test_a_company_of_the_account_is_named_as_the_page_says():
    """«partita_iva — specifica di volere solo i documenti riguardanti un'azienda»."""
    fea, wire = _fea(ok([]), company_id="IT 09876543217")
    assert _run(fea.list_received()).documents == [] and _query(wire.seen[0])["partita_iva"] == "09876543217"
    assert _query(wire.seen[0])["solo_ricezioni"] == "true"


@pytest.mark.parametrize("company", ["la mia ditta", "9876543217", "09876543217,01234567897", "RSSMRA80A01H501U"])
def test_a_company_it_cannot_filter_by_is_said_before_calling(company):
    """Un'azienda che non conosce darebbe un elenco vuoto, che si legge «non è arrivato niente»."""
    fea, wire = _fea(company_id=company)
    with pytest.raises(ProviderError, match="company_id") as failed:
        _run(fea.list_received())
    assert not wire.seen and company not in str(failed.value)


def test_a_spoiled_file_does_not_hide_the_others():
    fea, wire = _fea(ok([_received(1, sdi_fattura_base64="???"), _received(2)]), ok(_received(1, sdi_fattura_base64="")))
    first, second = _run(_all(fea.received()))
    assert first.problem and first.content is None and first.provider_id == "1" and not first.raw.get("sdi_fattura_xml")
    assert second.content == XML and not second.problem and wire.calls[1] == "GET /ws2.0/prod/fatture/1"


@pytest.mark.parametrize("answer", [ok({"error": "Parametri errati"}), httpx.Response(200, content=b"manutenzione")])
def test_an_answer_that_is_not_the_list_does_not_mean_nothing_arrived(answer):
    with pytest.raises(ProviderError, match="elenco"):
        _run(_fea(answer)[0].list_received())


@pytest.mark.parametrize(("reply", "error"), [
    (ok({"error": "Utente o password errati"}, 401), CredentialsRejected), (lost(), ProviderUnreachable)])
def test_what_stops_the_reading_stops_it(reply, error):
    with pytest.raises(error):
        _run(_all(_fea(reply, reply, reply)[0].received()))


def test_nothing_says_how_to_mark_an_invoice_as_read():
    fea, wire = _fea()
    assert "confirm" not in fea.operations
    with pytest.raises(NotSupported):
        _run(_all(fea.received(confirm=True)))
    with pytest.raises(NotSupported):
        _run(fea.confirm_received("1234"))
    assert not wire.seen


# ── una fattura (GET /fatture/{id}) ────────────────────────────────────────


def test_one_invoice_is_asked_by_its_id():
    fea, wire = _fea(ok(_received()), company_id="09876543217")
    found = _run(fea.fetch_received("1234"))
    assert _address(wire.seen[0]) == ("GET", f"{LIVE}/fatture/1234") and _query(wire.seen[0]) == {}
    assert found.content == XML and found.filename == "IT01234567897_00007.xml" and found.environment == "production"
    assert found.received_at == datetime(2026, 12, 20, 23, 50, 10, tzinfo=WINTER)
    assert not {"sdi_fattura_base64", "sdi_fattura_xml"} & set(found.raw)


@pytest.mark.parametrize("told", [_sent(), {**_sent(), "sdi_fattura_base64": _encoded(XML)}])
def test_an_invoice_that_was_sent_is_refused(told):
    """Lo stesso indirizzo racconta anche quelle trasmesse: registrarne una fra gli acquisti
    sarebbe un errore."""
    with pytest.raises(ProviderError, match="inviata, non ricevuta"):
        _run(_fea(ok(told))[0].fetch_received("1233"))


# ── le notifiche ───────────────────────────────────────────────────────────


def _event(**changed: Any) -> dict[str, Any]:
    """L'esempio della pagina, coi suoi campi e basta."""
    return {"event": "fattura-ricezione", "fattura": {
        "id": 1234, "ricezione": 1, "sdi_stato": "CONS", "sdi_identificativo": "7712345678",
        "numero_documento": "2026/0007", "data_documento": "2026-12-19", "sdi_fattura_base64": _encoded(XML),
        "dati_documento": {}, **changed}}


def test_a_notification_brings_the_whole_invoice():
    fea, wire = _fea(environment="sandbox")
    found = fea.parse_received(_event())
    assert (found.provider_id, found.number, found.issued_on, found.sdi_id) == (
        "1234", "2026/0007", date(2026, 12, 19), "7712345678")
    assert found.content == XML and found.environment == "sandbox" and not wire.seen
    assert found.received_at is None, "la notifica d'esempio non dice quando: lo dice fetch_received"
    assert fea.parse_received(_event(sdi_fattura_base64=None)).content is None
    assert fea.parse_received({"event": "fattura-aggiornamento", "fattura": _sent()}) is None
    assert fea.parse_received({"event": "fattura-ricezione"}) is None and fea.parse_received({}) is None


def test_an_older_account_sends_a_list():
    """«il formato storico v1, in cui ogni chiamata trasmette nel body un array JSON con tutti gli
    aggiornamenti non ancora letti»: ci sono anche quelli delle fatture trasmesse."""
    fea, _ = _fea()
    found = fea.parse_received_all([_received(1), _sent(2), _received(3), {"ricezione": 1}])
    assert [(document.provider_id, document.content, document.environment) for document in found] == [
        ("1", XML, "production"), ("3", XML, "production")]
    assert fea.parse_received(_received(7)).provider_id == "7" and fea.parse_received(_sent(2)) is None
    assert [document.provider_id for document in fea.parse_received_all(_event())] == ["1234"]


# ── la notifica di SdI (GET /fatture/{id}/notifica) ────────────────────────


def test_the_file_of_sdi_is_downloaded_as_it_is():
    receipt = build_receipt("RC", flow="b2b", sdi_id="7712345677", invoice_filename="IT01234567897_00007.xml",
                            content=XML, received_at=datetime(2026, 12, 20, 9, 0, tzinfo=UTC)).content
    fea, wire = _fea(httpx.Response(200, content=receipt, headers={
        "Content-Type": "application/xml", "Content-Disposition": "attachment; filename=notifica.xml"}))
    [proof] = _run(fea.fetch_evidence("1233"))
    assert _address(wire.seen[0]) == ("GET", f"{LIVE}/fatture/1233/notifica")
    assert (proof.kind, proof.content, proof.filename) == ("receipt", receipt, "notifica.xml")
    assert proof.sdi_receipt().kind == "RC"


def test_before_sdi_speaks_there_is_no_file():
    assert _run(_fea(ok({"error": "Risorsa non trovata"}, 404))[0].fetch_evidence("1233")) == []
    with pytest.raises(CredentialsRejected):
        _run(_fea(ok({"error": "Non autorizzato"}, 401))[0].fetch_evidence("1233"))


# ── chi scrive come nella 0.12, chi porta la sua forma ─────────────────────


def _old(base_url: str | None = None, **extra: Any) -> tuple[Any, ScriptedWire]:
    wire = ScriptedWire(ok([_received()]))
    return get_transport("hub", TransportConfig(KEY, username="cliente", password="segreto", base_url=base_url,
                                                sandbox=False, extra=extra, wire=wire)), wire


def test_the_older_form_receives_too():
    transport, wire = _old()
    assert type(transport) is FatturaElettronicaApiTransport
    assert _run(transport.list_received()).documents[0].content == XML and wire.calls == ["GET /ws2.0/prod/fatture"]


def test_a_service_of_ones_own_keeps_the_plain_hub():
    assert type(_old("https://hub.example/api")[0]) is GenericHubTransport
    assert type(_old(upload_path="/mie")[0]) is GenericHubTransport


def test_a_shape_of_ones_own_is_left_alone():
    fea, wire = _fea(ok({"righe": [{"codice": "A1"}]}), company_id="la mia ditta", extra={"inbox": {
        "path": "/ricevute?da={since}", "file_path": "/ricevute/{id}", "items": "righe", "id_field": "codice",
        "notification_match": {"tipo": "arrivo"}, "notification_id_field": "codice"}})
    assert [document.provider_id for document in _run(fea.list_received(since=date(2026, 12, 1)))] == ["A1"]
    assert str(wire.seen[0].url) == f"{LIVE}/ricevute?da=2026-12-01"
    assert fea.parse_received({"tipo": "arrivo", "codice": "A2"}).provider_id == "A2"


# ── di fronte al servizio simulato ─────────────────────────────────────────

MONDAY = datetime(2026, 12, 21, 9, 0, tzinfo=UTC)
MINE = "09876543217"


def _simulated(company_id: str = "", **options: Any) -> tuple[Any, Any]:
    wire = simulated_wire(KEY, clock=MockClock(MONDAY), company_id=company_id, **options)
    return transport_for_provider(KEY, environment="simulator", wire=wire, company_id=company_id), wire


def _asked(query: str) -> SimRequest:
    """Una richiesta dell'elenco scritta a mano."""
    return SimRequest.build("GET", "https://fattura-elettronica-api.it.simulator.invalid/ws2.0/prod/fatture?"
                                   f"solo_ricezioni=true&{query}", {"Authorization": BASIC})


def test_the_whole_reading_in_the_simulator():
    fea, wire = _simulated()
    found = _run(_all(fea.received(since=date(2026, 12, 16))))
    assert [document.provider_id for document in found] == [
        "SIM-IN-20261216", "SIM-IN-20261217", "SIM-IN-20261218", "SIM-IN-20261221"]
    assert all(document.content and document.invoices() and document.environment == "simulator" for document in found)
    assert found[-1].received_at == datetime(2026, 12, 21, 8, 30, tzinfo=WINTER)
    first = _run(fea.list_received(limit=3, since=date(2026, 12, 16)))
    assert len(first.documents) == 3 and len(_run(fea.list_received(after=first.next, limit=3)).documents) == 3
    link = wire.provider.handle(_asked("per_page=3")).headers["Link"]
    assert link.endswith('rel="next"') and "page=2" in link and "per_page=3" in link


def test_the_simulator_keeps_the_companies_apart():
    fea, wire = _simulated(MINE)
    wire.arrive(sale("ALTRUI/1", on=date(2026, 12, 21))[0].content.replace(b"09876543217", b"11111111115"))
    mine = _run(_all(fea.received()))
    assert len(mine) == 6 and {document.raw["partita_iva"] for document in mine} == {MINE}
    everything = transport_for_provider(KEY, environment="simulator", wire=wire)
    assert len(_run(_all(everything.received()))) == 7


def test_the_simulator_announces_and_tells_apart():
    fea, wire = _simulated()
    hook = wire.arrival_webhooks()[-1]
    assert json.loads(hook.body)["event"] == "fattura-ricezione" and hook.headers["Authorization"].startswith("Bearer ")
    told = fea.parse_received(hook.payload)
    assert told.content == _run(fea.fetch_received(told.provider_id)).content
    sent = _run(fea.transmit(*sale(on=date(2026, 12, 21))))
    with pytest.raises(ProviderError, match="inviata, non ricevuta"):
        _run(fea.fetch_received(sent.provider_id))


@pytest.mark.parametrize("query", ["per_page=5000", "per_page=x", "page=0", "date_from=20/12/2026"])
def test_the_simulator_refuses_what_the_page_does_not_admit(query):
    assert _simulated()[1].provider.handle(_asked(query)).status == 400


def test_the_local_server_answers_the_same_way():
    with SimulatorServer(KEY) as server:
        fea = transport_for_provider(KEY, environment="simulator", sandbox_base_url=server.url)
        found = _run(_all(fea.received()))
    assert found and all(document.content for document in found)
