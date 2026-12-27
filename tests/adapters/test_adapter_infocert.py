"""InfoCert riceve: l'elenco di tutto l'account, i lotti, il file firmato, le notifiche di SdI.

Richieste e risposte sono quelle di https://devportal.infocert.digital/linv/documentation/sdigate
(1.0.4) e di https://devportal.infocert.digital/linv/summary/3/4/webhook, lette il 2026-12-26.
L'invio e lo stato sono in ``tests/test_presets_italy.py``. In fondo, l'adattatore di fronte al
servizio simulato.
"""
from __future__ import annotations

import asyncio
import base64
import json
from datetime import UTC, date, datetime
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
from einvoice.transport.adapters.infocert import InfocertTransport
from einvoice.transport.generic_hub import GenericHubTransport
from test_signer import PASSPHRASE, _make_p12
from wire_tools import ScriptedWire, lost, ok, sale

KEY = "infocert"
LIVE = "https://api.infocert.digital/einvoicing/sdigate/v1"
SIT = "https://apisit.infocert.digital/einvoicing/sdigate/v1"
XML = sale()[0].content
MINE = "09876543217"


def _entry(number: int = 123456, *, sdi: str = "100", file: str = "IT01234567890_11111.xml.p7m", place: int = 0,
           process: dict[str, Any] | None = None, **invoice: Any) -> dict[str, Any]:
    """``invoice``, con gli esempi della pagina."""
    return {"datiFattura": {"partitaIvaEmittente": "07945211006", "codiceFiscaleEmittente": "00702150153",
                            "dataFattura": "2017-04-30", "partitaIvaDestinatario": MINE,
                            "codiceFiscaleDestinatario": "00471260031", "numeroDocumento": "134", **invoice},
            "datiProcesso": {"invoiceId": number, "stato": "RICEVUTO", "attivaPassiva": "PASSIVA",
                             "posizioneLotto": place, "identificativoSdi": sdi, "nomeFile": file,
                             "requestId": "0123AB", "dataRicezione": "2018-07-05T16:11:52", **(process or {})},
            "datiAggiuntivi": {}}


def _page(*entries: dict[str, Any], page: int = 0, pages: int = 1) -> httpx.Response:
    return ok({"data": list(entries), "pagination": {"index": page, "pagesCount": pages, "itemsCount": len(entries),
                                                     "itemsPerPage": 20}})


def _file(content: bytes = XML, name: str | None = "IT01234567890_11111.xml.p7m") -> httpx.Response:
    """``attachment``: il contenuto in base64 e il suo nome."""
    return ok({"attachment": base64.b64encode(content).decode(), "nome": name})


def _infocert(*replies: Any, environment: str = "production", **given: Any) -> tuple[Any, ScriptedWire]:
    wire = ScriptedWire(*replies)
    return transport_for_provider(KEY, environment=environment, api_key="chiave", wire=wire, **given), wire


def _run(work: Any) -> Any:
    return asyncio.run(work)


async def _all(documents: Any) -> list[Any]:
    return [document async for document in documents]


def _query(request: httpx.Request) -> dict[str, str]:
    return dict(parse_qsl(request.url.query.decode(), keep_blank_values=True))


def _address(request: httpx.Request) -> tuple[str, str]:
    return request.method, str(request.url).partition("?")[0]


# ── l'elenco (GET /documents/invoices/passive) ─────────────────────────────


@pytest.mark.parametrize(("environment", "base"), [("production", LIVE), ("sandbox", SIT)])
def test_the_list_is_asked_as_the_page_says(environment, base):
    """«invoices whose reception date (respect to Infocert) is not before the one provided», che è
    un giorno; le pagine partono da 0."""
    infocert, wire = _infocert(_page(_entry()), environment=environment)
    page = _run(infocert.list_received(since=date(2018, 7, 5)))
    [asked] = wire.seen
    assert type(infocert) is InfocertTransport and _address(asked) == ("GET", f"{base}/documents/invoices/passive")
    assert asked.headers["x-api-key"] == "chiave" and "authorization" not in asked.headers and asked.content == b""
    assert _query(asked) == {"data_inizio_ricezione": "2018-07-05", "indice_pagina": "0", "oggetti_per_pagina": "20"}
    [found] = page.documents
    assert (found.provider_id, found.sender, found.sdi_id, found.filename, found.number, found.issued_on) == (
        "123456", "07945211006", "100", "IT01234567890_11111.xml.p7m", "134", date(2017, 4, 30))
    assert page.next is None and page.message == "" and page.environment == environment and found.content is None


def test_the_date_is_on_the_italian_clock():
    """«local-date-time»: alle 23:30 del 31 dicembre a Roma sono le 22:30 a Greenwich, e il giorno
    decide l'anno della detrazione."""
    summer, winter = _entry(), _entry(2, process={"dataRicezione": "2026-12-31T23:30:00"})
    first, second = _run(_infocert(_page(summer, winter))[0].list_received())
    assert first.received_at == datetime(2018, 7, 5, 14, 11, 52, tzinfo=UTC)
    assert second.received_at == datetime(2026, 12, 31, 22, 30, tzinfo=UTC)
    assert second.received_at.date() == date(2026, 12, 31)


def test_who_has_only_a_fiscal_code_is_named_by_it():
    infocert, _ = _infocert(_page(_entry(partitaIvaEmittente=None, codiceFiscaleEmittente="RSSMRA80A01H501U"),
                                  _entry(2, partitaIvaEmittente=None, codiceFiscaleEmittente=None)))
    assert [found.sender for found in _run(infocert.list_received())] == ["RSSMRA80A01H501U", None]


def test_the_pages_are_as_many_as_the_answer_says():
    """Quante voci ha una pagina lo decide il servizio: una corta non è l'ultima, una piena può esserlo."""
    infocert, wire = _infocert(_page(_entry(1), page=0, pages=3), _page(page=1, pages=3),
                               _page(*(_entry(n) for n in range(10, 30)), page=2, pages=3))
    found = _run(_all(_entries(infocert)))
    assert [_query(request)["indice_pagina"] for request in wire.seen] == ["0", "1", "2"] and len(found) == 21


async def _entries(transport: Any) -> Any:
    """Le voci di tutte le pagine, come le segue chi legge l'elenco da sé."""
    after = None
    while True:
        page = await transport.list_received(after=after)
        for document in page:
            yield document
        if page.next is None:
            return
        after = page.next


@pytest.mark.parametrize("reply", [
    ok({"code": "Forbidden", "message": "Boh"}, 403), ok({"message": "Limit Exceeded"}, 429),
    ok({"code": "BadRequest", "message": "Boh"}, 400), ok({"message": "senza elenco"}), lost()])
def test_an_answer_without_a_list_does_not_mean_nothing_arrived(reply):
    with pytest.raises((ProviderError, ProviderUnreachable)):
        _run(_infocert(reply, reply, reply)[0].list_received())


# ── di quale azienda ───────────────────────────────────────────────────────


def test_the_company_is_looked_for_in_every_entry():
    """``piva_cliente`` non troverebbe chi ha dato al fornitore il solo codice fiscale."""
    person = {"partitaIvaDestinatario": None, "codiceFiscaleDestinatario": "rssmra80a01h501u"}
    infocert, wire = _infocert(
        _page(_entry(1), _entry(2, partitaIvaDestinatario="11111111115"), _entry(3, **person), pages=2),
        _page(_entry(4, partitaIvaDestinatario="11111111115", codiceFiscaleDestinatario=None), page=1, pages=2),
        company_id="IT09876543217, RSSMRA80A01H501U")
    first = _run(infocert.list_received())
    second = _run(infocert.list_received(after=first.next))
    assert [found.provider_id for found in first] == ["1", "3"] and first.message == ""
    assert list(second) == [] and second.next is None
    assert "piva_cliente" not in _query(wire.seen[0]) and "company_id" not in _query(wire.seen[0])


def test_an_entry_that_does_not_name_its_recipient_is_said():
    nobody = {"partitaIvaDestinatario": None, "codiceFiscaleDestinatario": None}
    page = _run(_infocert(_page(_entry(1), _entry(2, **nobody)), company_id=MINE)[0].list_received())
    assert [found.provider_id for found in page] == ["1"] and "1" in page.message and "destinatario" in page.message
    everyone = _run(_infocert(_page(_entry(1), _entry(2, **nobody)))[0].list_received())
    assert len(everyone) == 2 and everyone.message == ""


def test_the_company_number_of_infocert_is_not_a_company_here():
    infocert, wire = _infocert(company_id="4711")
    with pytest.raises(ProviderError, match="company_id") as failed:
        _run(infocert.list_received())
    assert not wire.seen and "4711" not in str(failed.value)


# ── una fattura e il suo file ──────────────────────────────────────────────


def test_the_file_is_the_original_and_the_date_is_in_the_detail():
    """«'original' returns the signed content»: l'XML di una firma sarebbe un altro file."""
    signed = sign_cades(XML, _make_p12()[0], PASSPHRASE)
    infocert, wire = _infocert(ok(_entry()), _file(signed))
    found = _run(infocert.fetch_received("123456"))
    assert [_address(request) for request in wire.seen] == [
        ("GET", f"{LIVE}/documents/invoices/123456"), ("GET", f"{LIVE}/documents/invoices/123456/content")]
    assert _query(wire.seen[0]) == {} and _query(wire.seen[1]) == {"contentType": "original"}
    assert all(request.headers["x-api-key"] == "chiave" for request in wire.seen)
    assert found.content == signed and found.xml == XML and found.filename == "IT01234567890_11111.xml.p7m"
    assert (found.received_at, found.sdi_id, found.sender, found.number) == (
        datetime(2018, 7, 5, 14, 11, 52, tzinfo=UTC), "100", "07945211006", "134")
    assert found.raw == _entry() and "attachment" not in found.raw


def test_the_name_of_the_file_is_the_one_of_sdi_or_the_one_it_comes_with():
    bare = _entry(process={"nomeFile": None})
    infocert, _ = _infocert(ok(bare), _file(name="IT01234567890_22222.xml"), ok(bare), _file(name=None))
    assert _run(infocert.fetch_received("123456")).filename == "IT01234567890_22222.xml"
    assert _run(infocert.fetch_received("123456")).filename == "123456.xml"


def test_an_invoice_that_was_sent_is_not_a_received_one():
    infocert, wire = _infocert(ok(_entry(process={"attivaPassiva": "ATTIVA"})))
    with pytest.raises(ProviderError, match="inviata"):
        _run(infocert.fetch_received("123456"))
    assert len(wire.seen) == 1, "il file di una fattura inviata non si scarica"


def test_a_lot_is_downloaded_once():
    """Una voce per fattura, e l'originale è il file intero: chi lo registra due volte raddoppia il costo."""
    lot = [_entry(n, sdi="900", file="IT01234567890_LOT01.xml", place=place, numeroDocumento=str(n))
           for place, n in enumerate((7, 8, 9), 1)]
    other = _entry(10, sdi="901", file="IT01234567890_SOLO1.xml")
    infocert, wire = _infocert(_page(*lot[:2], pages=2), ok(lot[0]), _file(name="IT01234567890_LOT01.xml"),
                               _page(lot[2], other, page=1, pages=2), ok(other), _file(name="IT01234567890_SOLO1.xml"))
    found = _run(_all(infocert.received()))
    assert [document.provider_id for document in found] == ["7", "10"] and len(wire.seen) == 6
    assert len(_run(_infocert(_page(*lot))[0].list_received())) == 3, "l'elenco le dice tutte"


def test_two_files_without_a_number_are_two_files():
    nameless = [_entry(n, sdi="", file="IT01234567890_11111.xml", process={"identificativoSdi": None}) for n in (1, 2)]
    infocert, _ = _infocert(_page(*nameless), ok(nameless[0]), _file(), ok(nameless[1]), _file())
    assert len(_run(_all(infocert.received()))) == 2


def test_a_file_that_does_not_come_does_not_hide_the_others():
    entries = [_entry(n, sdi=str(n)) for n in (1, 2, 3)]
    infocert, _ = _infocert(_page(*entries), ok({"code": "NotFound", "message": "Boh"}, 404),
                            ok(entries[1]), ok({"attachment": None, "nome": None}), ok(entries[2]), _file())
    first, second, third = _run(_all(infocert.received()))
    assert first.problem and second.problem and first.content is None and second.content is None
    assert third.content == XML and first.received_at == datetime(2018, 7, 5, 14, 11, 52, tzinfo=UTC)


def test_there_is_no_mark_of_what_was_read():
    infocert, wire = _infocert()
    assert "confirm" not in infocert.operations and "receive" in infocert.operations
    with pytest.raises(NotSupported):
        _run(_all(infocert.received(confirm=True)))
    assert not wire.seen


# ── la notifica di una fattura arrivata ────────────────────────────────────

ARRIVED = {"path": "/documents/invoices/22644", "resourceId": "22644", "stato": "RICEVUTO", "type": "INVOICE",
           "action": "NEW_PASSIVE_INVOICE", "customAttributes": {}}


def test_the_webhook_says_which_invoice_to_ask():
    """Porta il solo identificativo: la data di ricezione è nel dettaglio."""
    infocert, wire = _infocert(ok(_entry(22644)), _file())
    told = infocert.parse_received(ARRIVED)
    assert (told.provider_id, told.received_at, told.content, told.raw) == ("22644", None, None, ARRIVED)
    assert infocert.parse_notification(ARRIVED) is None, "non è lo stato di una fattura inviata"
    assert not wire.seen and _run(infocert.fetch_received(told.provider_id)).received_at is not None


@pytest.mark.parametrize("changed", [
    {"action": "INVOICE_STATUS_UPDATING"}, {"type": "NOTICE"}, {"resourceId": None}, {"action": None}])
def test_the_webhook_of_something_else_is_not_an_invoice(changed):
    assert _infocert()[0].parse_received({**ARRIVED, **changed}) is None


# ── le notifiche di SdI di una fattura inviata ─────────────────────────────


def _receipt(kind: str, flow: str = "b2b") -> Any:
    return build_receipt(kind, flow=flow, sdi_id="100", invoice_filename="IT01234567890_11111.xml", content=XML,
                         received_at=datetime(2026, 12, 20, 9, 0, tzinfo=UTC))


def _notice(number: str = "15152", kind: str = "RC", **changed: Any) -> dict[str, Any]:
    """``notice``, con gli esempi della pagina."""
    return {"noticeId": number, "nomeFile": f"IT01234567890_11111_{kind}_001.xml", "tipologia": {
        "codice": kind, "descrizione": "Boh"}, "identificativoSdi": "100", "nomeFileFattura": "IT01234567890_11111.xml",
        "dataOraRicezione": "2013-06-06T12:00:00Z", "dataOraConsegna": "2013-06-06T10:00:00Z", **changed}


def _sent(**process: Any) -> httpx.Response:
    return ok(_entry(process={"attivaPassiva": "ATTIVA", "stato": "CONSEGNATO_DEST", **process}))


def test_the_receipts_are_asked_with_the_number_of_the_invoice():
    """L'invio si conosce col requestId («invoiceId or requestId»), le notifiche con l'invoiceId."""
    receipt, outcome = _receipt("RC", "pa"), _receipt("NE", "pa")
    infocert, wire = _infocert(
        _sent(), ok([_notice(), _notice("15153", "NE", dataOraConsegna=None)]),
        _file(receipt.content, "IT01234567890_11111_RC_001.xml"), _file(outcome.content, None))
    first, second = _run(infocert.fetch_evidence("0123AB"))
    assert [_address(request) for request in wire.seen] == [("GET", f"{LIVE}/documents/{path}") for path in (
        "invoices/0123AB", "invoices/123456/notices", "notices/15152/content", "notices/15153/content")]
    assert (first.provider_id, first.kind, first.content, first.filename) == (
        "0123AB", "receipt", receipt.content, "IT01234567890_11111_RC_001.xml")
    assert first.at == datetime(2013, 6, 6, 10, 0, tzinfo=UTC), "l'ora della consegna"
    assert second.at == datetime(2013, 6, 6, 12, 0, tzinfo=UTC) and second.filename == "IT01234567890_11111_NE_001.xml"
    assert [proof.sdi_receipt().kind for proof in (first, second)] == ["RC", "NE"] and first.raw == _notice()


@pytest.mark.parametrize(("told", "hour"), [("2026-07-06T12:00:00", 10), ("2026-12-06T12:00:00", 11)])
def test_the_hour_of_a_receipt_without_a_zone_is_italian(told, hour):
    """Gli esempi della pagina hanno la «Z». Senza, vale ciò che vale per ``dataRicezione``."""
    infocert, _wire = _infocert(_sent(), ok([_notice(dataOraConsegna=told)]), _file(_receipt("RC").content, None))
    [proof] = _run(infocert.fetch_evidence("0123AB"))
    assert proof.at is not None and proof.at.astimezone(UTC).hour == hour


def test_before_sdi_speaks_there_is_nothing():
    """Il file è stato preso e una fattura non c'è ancora, o SdI non ha risposto."""
    infocert, wire = _infocert(ok({"datiProcesso": {"requestId": "0123AB", "stato": "PRESO_IN_CARICO"}}))
    assert _run(infocert.fetch_evidence("0123AB")) == [] and len(wire.seen) == 1
    assert _run(_infocert(_sent(), ok([]))[0].fetch_evidence("0123AB")) == []


@pytest.mark.parametrize(("replies", "error"), [
    ([ok({"code": "NotFound", "message": "Boh"}, 404)], ProviderError),
    ([_sent(), ok({"message": "Forbidden"}, 403)], CredentialsRejected),
    ([_sent(), ok({"message": "Boh"})], ProviderError), ([_sent(), ok([{"nomeFile": "x.xml"}])], ProviderError),
    ([_sent(), ok([_notice()]), ok({"attachment": "", "nome": "x"})], ProviderError),
    ([_sent(), ok([_notice()]), *[lost()] * 3], ProviderUnreachable), ([_sent(), *[lost()] * 3], ProviderUnreachable),
    ([lost()] * 3, ProviderUnreachable)])
def test_a_refusal_is_not_an_invoice_without_receipts(replies, error):
    with pytest.raises(error):
        _run(_infocert(*replies)[0].fetch_evidence("0123AB"))


# ── l'esito committente (POST /documents/invoices/{invoiceId}/outcome) ─────


@pytest.mark.parametrize(("response", "given", "body"), [
    ("accepted", {}, {"esito": "accettato"}),
    ("refused", {"note": "Manca il CIG"}, {"esito": "rifiutato", "descrizione": "Manca il CIG"}),
    ("refused", {"reason": "Manca il CIG"}, {"esito": "rifiutato", "descrizione": "Manca il CIG"}),
    ("refused", {"reason": "CIG", "note": "Manca il CIG"}, {"esito": "rifiutato", "descrizione": "CIG; Manca il CIG"})])
def test_the_outcome_is_sent_as_the_page_says(response, given, body):
    """``requestNotice``. ``daConservare`` vale falso se manca, e la conservazione è un'altra scelta."""
    infocert, wire = _infocert(httpx.Response(200, content=b""))
    assert _run(infocert.send_response("123456", response, **given)) is None
    [sent] = wire.seen
    assert _address(sent) == ("POST", f"{LIVE}/documents/invoices/123456/outcome")
    assert json.loads(sent.content) == body and sent.headers["x-api-key"] == "chiave"


def test_an_outcome_that_cannot_be_given_is_said():
    infocert, wire = _infocert(ok({"code": "InvalidOutcome", "message": "The provided outcome cannot be accepted"}, 422),
                               lost())
    with pytest.raises(NotSupported):
        _run(infocert.send_response("123456", "paid"))
    assert not wire.seen
    with pytest.raises(ProviderError, match="cannot be accepted"):
        _run(infocert.send_response("123456", "accepted"))
    with pytest.raises(ProviderUnreachable):
        _run(infocert.send_response("123456", "accepted"))
    assert len(wire.seen) == 2, "un esito mandato non si ripete da solo"


# ── chi scrive come nella 0.12, chi porta la sua forma ─────────────────────


def _old(*replies: Any, base_url: str | None = None, **extra: Any) -> tuple[Any, ScriptedWire]:
    wire = ScriptedWire(*replies)
    return get_transport("hub", TransportConfig(KEY, api_key="chiave", base_url=base_url, sandbox=False, extra=extra,
                                                wire=wire)), wire


def test_the_older_form_receives_too():
    transport, wire = _old(_page(_entry()))
    assert type(transport) is InfocertTransport and len(_run(transport.list_received())) == 1
    assert wire.calls == ["GET /einvoicing/sdigate/v1/documents/invoices/passive"]
    assert type(_old(base_url="https://gw.example")[0]) is GenericHubTransport


def test_the_older_form_sends_as_before():
    """L'invio è quello del preset: la stessa richiesta, con e senza l'adattatore."""
    document, invoice = sale()
    answer = ok({"requestId": "0123AB"})
    ours, wire = _old(answer)
    result = _run(ours.transmit(document, invoice))
    [sent] = wire.seen
    assert result.provider_id == "0123AB" and _address(sent) == ("POST", f"{LIVE}/documents/invoices")
    assert json.loads(sent.content)["attachment"] == {
        "attachment": base64.b64encode(document.content).decode(), "nome": document.filename}


def test_a_shape_of_ones_own_is_left_alone():
    entry = {"id": "7", "arrivata": "2026-12-20T09:00:00Z"}
    transport, wire = _old(ok({"data": [entry]}), httpx.Response(200, content=XML), _file(_receipt("RC").content),
                           inbox={"path": "/arrivate", "file_path": "/arrivate/{id}", "at_field": "arrivata"},
                           evidence={"path": "/prove/{id}", "file_field": "attachment"})
    [found] = _run(_all(transport.received()))
    [proof] = _run(transport.fetch_evidence("7"))
    assert wire.calls == ["GET /einvoicing/sdigate/v1/arrivate", "GET /einvoicing/sdigate/v1/arrivate/7",
                          "GET /einvoicing/sdigate/v1/prove/7"]
    assert found.content == XML and found.received_at == datetime(2026, 12, 20, 9, 0, tzinfo=UTC)
    assert proof.content == _receipt("RC").content


# ── di fronte al servizio simulato ─────────────────────────────────────────

MONDAY = datetime(2026, 12, 21, 9, 0, tzinfo=UTC)
HOST = "https://api.infocert.digital.simulator.invalid/einvoicing/sdigate/v1"


def _simulated(company_id: str = "", clock: MockClock | None = None) -> tuple[Any, Any]:
    wire = simulated_wire(KEY, clock=clock or MockClock(MONDAY), company_id=company_id)
    return transport_for_provider(KEY, environment="simulator", wire=wire, company_id=company_id), wire


def _two_in_one(first: bytes) -> bytes:
    """Un lotto: lo stesso file con due corpi, il secondo con un altro numero."""
    start, end = first.index(b"<FatturaElettronicaBody>"), first.index(b"</FatturaElettronicaBody>") + 25
    body = first[start:end]
    return first[:end] + body.replace(b"<Numero>LOTTO/1<", b"<Numero>LOTTO/2<") + first[end:]


def test_the_whole_reading_in_the_simulator():
    infocert, wire = _simulated()
    found = _run(_all(infocert.received(since=date(2026, 12, 16))))
    assert [document.provider_id for document in found] == [
        "SIM-IN-20261216", "SIM-IN-20261217", "SIM-IN-20261218", "SIM-IN-20261221"]
    assert all(document.invoices() and document.received_at for document in found)
    told = infocert.parse_received(wire.arrival_webhooks()[-1].payload)
    again = _run(infocert.fetch_received(told.provider_id))
    assert (again.content, again.received_at) == (found[-1].content, found[-1].received_at)


def test_the_simulator_gives_a_lot_as_infocert_does():
    infocert, wire = _simulated()
    signed = sign_cades(_two_in_one(sale("LOTTO/1", on=date(2026, 12, 21))[0].content), _make_p12()[0], PASSPHRASE)
    wire.arrive(signed)
    entries = [entry for entry in _run(infocert.list_received(since=date(2026, 12, 21))) if entry.number != "1221/2026"]
    assert [entry.number for entry in entries] == ["LOTTO/1", "LOTTO/2"]
    assert len({entry.sdi_id for entry in entries}) == 1 and len({entry.provider_id for entry in entries}) == 2
    [lot] = [found for found in _run(_all(infocert.received(since=date(2026, 12, 21)))) if found.content == signed]
    assert [invoice.number for invoice in lot.invoices()] == ["LOTTO/1", "LOTTO/2"]
    assert _run(infocert.fetch_received(entries[1].provider_id)).content == signed


def test_the_simulator_keeps_the_companies_apart():
    infocert, wire = _simulated(MINE)
    wire.arrive(sale("ALTRUI/1", on=date(2026, 12, 21))[0].content.replace(MINE.encode(), b"11111111115"))
    everything = _run(_all(transport_for_provider(KEY, environment="simulator", wire=wire).received()))
    mine = _run(_all(infocert.received()))
    assert len(everything) == len(mine) + 1 and "ALTRUI/1" not in [found.number for found in mine]


def test_the_receipts_in_the_simulator():
    clock = MockClock(MONDAY)
    infocert, _ = _simulated(clock=clock)
    sent = _run(infocert.transmit(*sale(on=date(2026, 12, 21))))
    clock.advance(days=20)
    proofs = _run(infocert.fetch_evidence(sent.provider_id))
    assert proofs and all(proof.sdi_receipt().kind == proof.raw["tipologia"]["codice"] for proof in proofs)
    with pytest.raises(ProviderError):
        _run(infocert.fetch_received(sent.provider_id))
    with pytest.raises(ProviderError):
        _run(infocert.fetch_evidence("sconosciuta"))


def test_the_outcome_in_the_simulator():
    infocert, wire = _simulated()
    _run(infocert.send_response("SIM-IN-20261221", "refused", note="Manca il CIG"))
    assert wire.arrivals[-1].responses == [{"word": "rifiutato", "note": "Manca il CIG"}]


@pytest.mark.parametrize(("path", "status"), [
    ("/documents/invoices/passive?data_inizio_ricezione=ieri", 400),
    ("/documents/invoices/passive?indice_pagina=x", 400), ("/documents/invoices/SIM-IN-20261221.2", 404),
    ("/documents/invoices/SIM-IN-20261221/content?contentType=docx", 400), ("/documents/invoices/7/notices", 404),
    ("/documents/notices/7/content", 403)])
def test_the_simulator_refuses_with_their_shape(path, status):
    _, wire = _simulated()
    answer = wire.provider.handle(SimRequest.build("GET", f"{HOST}{path}", {"x-api-key": "chiave"}))
    assert answer.status == status and set(answer.json()) == {"code", "message"}


def test_the_local_server_answers_the_same_way():
    with SimulatorServer(KEY) as server:
        infocert = transport_for_provider(KEY, environment="simulator", sandbox_base_url=server.url)
        found = _run(_all(infocert.received()))
    assert found and all(document.content for document in found)
