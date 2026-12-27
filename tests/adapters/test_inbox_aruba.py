"""Aruba riceve: fatture dei fornitori, notifiche di SdI, esito committente.

Richieste e risposte sono quelle di https://fatturazioneelettronica.aruba.it/apidoc/docs.html
(1.25.0), lette il 2026-12-26; accanto a ognuna c'è il paragrafo. In fondo, lo stesso
adattatore di fronte ad Aruba simulata.
"""
from __future__ import annotations

import asyncio
import base64
import json
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, parse_qsl

import httpx
import pytest
from lxml import etree

from einvoice.errors import (
    CredentialsRejected,
    NotSupported,
    ProviderConfigError,
    ProviderError,
    ProviderUnreachable,
    RateLimited,
)
from einvoice.mock import MockClock
from einvoice.notifications import parse_sdi_receipt
from einvoice.signer import sign_cades
from einvoice.simulator import is_simulated_id, simulated_wire
from einvoice.simulator.model import SimRequest
from einvoice.transport import PROVIDER_PRESETS, TransportConfig, _http, get_transport, transport_for_provider
from einvoice.transport.aruba import ArubaTransport
from test_fatturapa_schema import SCHEMA
from test_signer import PASSPHRASE, _make_p12
from wire_tools import ScriptedWire, lost, ok, sale

LIVE = "https://ws.fatturazioneelettronica.aruba.it"
DEMO = "https://demows.fatturazioneelettronica.aruba.it"
SIGN_IN = ok({"access_token": "NLOGDVXLVaF3tzmnVPkTwpkuh7dG0i09uSCcog3u+rE=", "token_type": "bearer",
              "expires_in": 1800, "refresh_token": "rinnovo"})
NAME = "IT01879020517_jtlk1.xml.p7m"
XML = sale()[0].content

_COMPANIES = {
    "sender": {"description": "Aruba SPA", "countryCode": "IT", "vatCode": "22222222", "fiscalCode": "11111111111"},
    "receiver": {"description": "Aruba SPA", "countryCode": "IT", "vatCode": "4444444", "fiscalCode": "333333333"}}


def _entry(nth: int, **changed: Any) -> dict[str, Any]:
    """Una voce dell'esempio di §9.1: la seconda è quella di §9.2."""
    at = "2026-11-26T09:18:48.211+0000" if nth == 1 else "2026-11-26T09:18:48.218+0000"
    return {"errorCode": None, "errorDescription": None, "id": str(nth), **_COMPANIES, "invoiceType": "FPR12",
            "docType": "in", "file": None, "filename": f"IT01879020517_jtlk{nth - 1}.xml.p7m",
            "invoices": [{"invoiceDate": at.replace("+0000", "Z"), "number": f"2026/000{nth}", "status": "Inviata",
                          "statusDescription": ""}],
            "username": "Utente", "lastUpdate": at, "creationDate": at, "idSdi": str(11109 + nth),
            "pddAvailable": True, **changed}


def _page(*entries: dict[str, Any], **changed: Any) -> dict[str, Any]:
    return {"errorCode": "0000", "errorDescription": None, "content": list(entries), "last": True,
            "totalElements": len(entries), "totalPages": 1, "size": 10, "number": 1, "first": True,
            "numberOfElements": len(entries), **changed}


#: §11.2, le notifiche di una fattura inviata.
RECEIPTS = {"count": 1, "notifications": [{
    "date": "2026-11-26T09:18:53.888Z", "docType": "RC", "file": "ZEdWemRBPT0=",
    "filename": "IT01879020517_33825_RC_001.xml", "invoiceId": "1", "notificationDate": "2026-11-26T09:18:53.888Z",
    "number": None, "result": None, "errorCode": "0000", "errorDescription": None}],
    "errorCode": "0000", "errorDescription": None}
#: §10.1, l'esito preso.
TAKEN = {"errorCode": "000", "errorDescription": "Operazione effettuata",
         "esitoFileName": "IT01879020517_jtlk1_EC_001.xml"}
PUBLIC = _entry(2, invoiceType="FPA12", idSdi="1263")


def _aruba(*replies: Any, environment: str = "production", **options: Any) -> tuple[ArubaTransport, ScriptedWire]:
    """L'adattatore, che per prima cosa accede."""
    wire = ScriptedWire(SIGN_IN, *replies)
    return transport_for_provider("aruba", environment=environment, username="utente", password="parola", wire=wire,
                                  **options), wire


def _run(work: Any) -> Any:
    return asyncio.run(work)


def _query(request: httpx.Request) -> dict[str, str]:
    return dict(parse_qsl(request.url.query.decode(), keep_blank_values=True))


def _address(request: httpx.Request) -> tuple[str, str]:
    return request.method, str(request.url).partition("?")[0]


async def _all(documents: Any) -> list[Any]:
    return [document async for document in documents]


# ── l'elenco (§9.1) ────────────────────────────────────────────────────────


def test_the_list_is_asked_as_the_page_says():
    transport, wire = _aruba(ok(_page(*map(_entry, range(1, 5)))), company_id="IT01879020517")
    page = _run(transport.list_received(since=datetime(2026, 11, 1, 6, 30, tzinfo=UTC)))
    asked = wire.seen[1]
    assert _address(asked) == ("GET", f"{LIVE}/services/invoice/in/findByUsername") and asked.content == b""
    assert asked.headers["authorization"] == "Bearer NLOGDVXLVaF3tzmnVPkTwpkuh7dG0i09uSCcog3u+rE="
    assert asked.headers["accept"] == "application/json"
    assert _query(asked) == {
        "username": "utente", "page": "1", "size": "100", "startDate": "2026-11-01T06:30:00Z",
        "countryReceiver": "IT", "vatcodeReceiver": "01879020517"}
    assert [document.provider_id for document in page] == [f"IT01879020517_jtlk{nth}.xml.p7m" for nth in range(4)]
    assert page.next is None and page.environment == "production"
    first = page.documents[0]
    assert first.received_at == datetime(2026, 11, 26, 9, 18, 48, 211000, tzinfo=UTC), "quando Aruba l'ha recepita"
    assert (first.sdi_id, first.number, first.sender, first.issued_on, first.filename) == (
        "11110", "2026/0001", "22222222", date(2026, 11, 26), "IT01879020517_jtlk0.xml.p7m")
    assert first.content is None and first.confirmed is None, "Aruba non sa quali sono già state lette"
    assert first.raw["creationDate"] == "2026-11-26T09:18:48.211+0000"


def test_without_a_day_the_whole_list_is_asked():
    transport, wire = _aruba(ok(_page()))
    assert list(_run(transport.list_received(limit=5000))) == []
    assert _query(wire.seen[1]) == {"username": "utente", "page": "1", "size": "100"}, "al più 100 voci"


def test_the_next_page_keeps_the_period_and_the_size():
    """La data di oggi cambia fra una pagina e l'altra: il segno porta con sé l'inizio."""
    transport, wire = _aruba(ok(_page(_entry(1), _entry(2), last=False)), ok(_page(_entry(3))))
    first = _run(transport.list_received(since=date(2026, 11, 26), limit=2))
    second = _run(transport.list_received(after=first.next, since=date(2020, 1, 1), limit=50))
    one, two = map(_query, wire.seen[1:])
    assert two == {**one, "page": "2"} and one["size"] == "2" and one["startDate"].startswith("2026-11-2")
    assert [document.number for document in second] == ["2026/0003"] and second.next is None


@pytest.mark.parametrize("mark", ["2", "~0~100", "~1~101", "ieri~1~100", "~uno~100", "~1~100~1"])
def test_a_mark_of_somebody_else_is_refused_before_leaving(mark):
    transport, wire = _aruba()
    with pytest.raises(ValueError, match="after"):
        _run(transport.list_received(after=mark))
    assert wire.seen == []


@pytest.mark.parametrize(("company", "fields"), [
    ("01879020517", {"countryReceiver": "IT", "vatcodeReceiver": "01879020517"}),
    ("it 0187.902.0517", {"countryReceiver": "IT", "vatcodeReceiver": "01879020517"}),
    ("DE136695976", {"countryReceiver": "DE", "vatcodeReceiver": "136695976"}),
    ("RSSMRA80A01H501U", {"countryReceiver": "IT", "fiscalcodeReceiver": "RSSMRA80A01H501U"}), ("", {})])
def test_who_receives_is_said_with_the_names_of_aruba(company, fields):
    transport, wire = _aruba(ok(_page()), company_id=company)
    _run(transport.list_received())
    assert {name: value for name, value in _query(wire.seen[1]).items() if name.endswith("Receiver")} == fields


def test_a_premium_user_is_told_what_is_missing():
    """``countryReceiver`` e ``vatcodeReceiver`` sono obbligatori per un'utenza Premium."""
    refused = ok({"errorCode": "0001", "errorDescription": "Parametri non validi"}, 400)
    with pytest.raises(ProviderError, match="company_id, la partita IVA di chi riceve"):
        _run(_aruba(refused)[0].list_received())
    with pytest.raises(ProviderError) as caught:
        _run(_aruba(refused, company_id="01879020517")[0].list_received())
    assert "company_id" not in str(caught.value), "l'ha già detto"


@pytest.mark.parametrize(("code", "error"), [("0012", CredentialsRejected), ("0093", CredentialsRejected),
                                             ("0001", ProviderError)])
def test_an_error_inside_a_200_is_an_error(code, error):
    """Un elenco vuoto direbbe che non è arrivato niente."""
    transport, _ = _aruba(ok({"errorCode": code, "errorDescription": "Non si può", "content": []}))
    with pytest.raises(error, match=code) as caught:
        _run(transport.list_received())
    assert type(caught.value) is error and caught.value.code == code


@pytest.mark.parametrize("answer", [{"errorCode": "0000"}, _page({"idSdi": "11110"}), {"content": None}])
def test_an_answer_that_is_not_a_list_is_an_error(answer):
    with pytest.raises(ProviderError):
        _run(_aruba(ok(answer))[0].list_received())


def test_midnight_in_italy_is_the_day_it_says():
    """§9.1 scrive la data della fattura come istante: la mezzanotte italiana è il giorno prima."""
    dated = _entry(1, invoices=[{"invoiceDate": "2026-07-14T22:00:00.000Z", "number": "7"}])
    winter = _entry(2, invoices=[{"invoiceDate": "2026-12-14T23:00:00.000Z", "number": "8"}])
    page = _run(_aruba(ok(_page(dated, winter)))[0].list_received())
    assert [document.issued_on for document in page] == [date(2026, 7, 15), date(2026, 12, 15)]


# ── il file (§9.2) ─────────────────────────────────────────────────────────


def _with_file(content: bytes, **changed: Any) -> httpx.Response:
    return ok({**_entry(2), "file": base64.b64encode(content).decode(), "pdfFile": "ZEdWemRGQmtaZz09", **changed})


def test_the_file_is_asked_by_name_and_comes_as_it_arrived():
    signed = sign_cades(XML, _make_p12()[0], PASSPHRASE)
    transport, wire = _aruba(_with_file(signed))
    found = _run(transport.fetch_received(NAME))
    assert _address(wire.seen[1]) == ("GET", f"{LIVE}/services/invoice/in/getByFilename")
    assert _query(wire.seen[1]) == {"filename": NAME, "includePdf": "false"}
    assert found.content == signed and found.xml == XML and found.filename == NAME
    assert found.invoices()[0].number == sale()[1].number
    assert found.received_at == datetime(2026, 11, 26, 9, 18, 48, 218000, tzinfo=UTC)
    assert (found.provider_id, found.sdi_id, found.number) == (NAME, "11111", "2026/0002")
    assert not {"file", "pdfFile"} & set(found.raw), "i file non si tengono due volte"


@pytest.mark.parametrize("file", [None, "", "non è base64!", 7])
def test_an_answer_without_the_file_is_not_an_empty_invoice(file):
    transport, _ = _aruba(ok(_entry(2, file=file)))
    with pytest.raises(ProviderError, match="non porta il file") as caught:
        _run(transport.fetch_received(NAME))
    assert NAME not in str(caught.value)


def test_everything_that_arrived_with_its_file():
    transport, wire = _aruba(ok(_page(_entry(1), _entry(2))), _with_file(XML, filename="IT01879020517_jtlk0.xml.p7m"),
                             _with_file(XML))
    found = _run(_all(transport.received(since=date(2026, 11, 1))))
    assert [document.provider_id for document in found] == ["IT01879020517_jtlk0.xml.p7m", NAME]
    assert all(document.content == XML and not document.problem for document in found)
    assert [_query(request).get("filename") for request in wire.seen[2:]] == ["IT01879020517_jtlk0.xml.p7m", NAME]


# ── accesso, limiti, risposte perse ────────────────────────────────────────


def test_an_expired_token_is_renewed_once():
    transport, wire = _aruba(ok({}, 401), ok({"access_token": "nuovo", "expires_in": 1800}), ok(_page(_entry(1))))
    assert len(_run(transport.list_received())) == 1
    assert [_address(request)[1].rpartition("/")[2] for request in wire.seen] == [
        "signin", "findByUsername", "signin", "findByUsername"]
    assert wire.seen[3].headers["authorization"] == "Bearer nuovo"
    assert parse_qs(wire.seen[2].content.decode())["grant_type"] == ["refresh_token"]


@pytest.mark.parametrize("call", [
    lambda transport: transport.list_received(), lambda transport: transport.fetch_received(NAME),
    lambda transport: transport.fetch_evidence(NAME), lambda transport: transport.send_response(NAME, "accepted")])
def test_a_search_over_the_limit_waits_a_minute(call):
    """§3: 12 ricerche al minuto. La quota oraria conta solo gli invii (§7.3.4)."""
    transport, wire = _aruba(ok({}, 429))
    with pytest.raises(RateLimited, match="12 ricerche al minuto") as caught:
        _run(call(transport))
    assert caught.value.retry_after == 60 and len(wire.seen) == 2, "un 429 non si ripete da soli"


def test_reading_them_all_waits_its_turn(no_waiting):
    """Un file è una ricerca: da dodici fatture in su il limite arriva a ogni lettura, e chi ripartisse
    da capo riscaricherebbe sempre le prime."""
    encoded = base64.b64encode(XML).decode()
    transport, wire = _aruba(ok(_page(_entry(1), _entry(2))), ok(_entry(1, file=encoded)), ok({}, 429),
                             ok(_entry(2, file=encoded)))
    found = _run(_all(transport.received()))
    assert [document.content for document in found] == [XML, XML] and no_waiting == [60.0]
    assert _address(wire.seen[3]) == _address(wire.seen[4]), "la ricerca rifiutata, un'altra volta"


def test_the_next_page_waits_its_turn_too(no_waiting):
    encoded = base64.b64encode(XML).decode()
    transport, wire = _aruba(ok(_page(_entry(1), last=False)), ok(_entry(1, file=encoded)), ok({}, 429),
                             ok(_page(_entry(2))), ok(_entry(2, file=encoded)))
    assert len(_run(_all(transport.received()))) == 2 and no_waiting == [60.0]
    assert [parse_qs(request.url.query.decode())["page"] for request in (wire.seen[3], wire.seen[4])] == [["2"], ["2"]]


@pytest.mark.parametrize(("replies", "waited"), [
    ([ok({}, 429), ok({}, 429)], [60.0]), ([ok({}, 429, Retry_After="3600")], [])])
def test_a_limit_that_does_not_pass_stops_the_reading(no_waiting, replies, waited):
    """Un altro programma sullo stesso indirizzo IP, o un limite più lungo del minuto."""
    transport, wire = _aruba(ok(_page(_entry(1))), *replies)
    with pytest.raises(RateLimited):
        _run(_all(transport.received()))
    assert no_waiting == waited and len(wire.seen) == 2 + len(replies)


def test_an_upload_over_the_quota_still_waits_an_hour():
    document, invoice = sale(transmitter=ArubaTransport.transmitter)
    with pytest.raises(RateLimited) as caught:
        _run(_aruba(ok({}, 429))[0].transmit(document, invoice))
    assert caught.value.retry_after == 3600


@pytest.mark.parametrize("call", [
    lambda transport: transport.list_received(), lambda transport: transport.fetch_received(NAME),
    lambda transport: transport.fetch_evidence(NAME), lambda transport: transport.fetch_received_notifications(NAME)])
def test_a_lost_answer_changes_nothing(call):
    transport, wire = _aruba(*[lost()] * 3)
    with pytest.raises(ProviderUnreachable):
        _run(call(transport))
    assert {request.method for request in wire.seen[1:]} == {"GET"}


# ── le notifiche di SdI (§11.2, §12.2) ─────────────────────────────────────


@pytest.mark.parametrize(("side", "call"), [("out", ArubaTransport.fetch_evidence),
                                            ("in", ArubaTransport.fetch_received_notifications)])
def test_the_receipts_are_asked_by_the_name_of_the_invoice(side, call):
    transport, wire = _aruba(ok(RECEIPTS))
    [receipt] = _run(call(transport, NAME))
    assert _address(wire.seen[1]) == ("GET", f"{LIVE}/services/notification/{side}/getByInvoiceFilename")
    assert _query(wire.seen[1]) == {"invoiceFilename": NAME}
    assert (receipt.kind, receipt.content, receipt.filename) == (
        "receipt", b"dGVzdA==", "IT01879020517_33825_RC_001.xml")
    assert receipt.at == datetime(2026, 11, 26, 9, 18, 53, 888000, tzinfo=UTC)
    assert receipt.provider_id == NAME and receipt.environment == "production" and receipt.raw["docType"] == "RC"
    assert "file" not in receipt.raw


@pytest.mark.parametrize("empty", [{"count": 0, "notifications": []}, {"count": 0, "notifications": None}])
def test_no_receipts_yet_is_an_empty_list(empty):
    assert _run(_aruba(ok({**empty, "errorCode": "0000"}))[0].fetch_evidence(NAME)) == []


@pytest.mark.parametrize("answer", [{}, {"notifications": "RC"},
                                    {**RECEIPTS, "notifications": [{"docType": "RC", "file": None}]}])
def test_a_receipt_without_its_file_is_an_error(answer):
    with pytest.raises(ProviderError):
        _run(_aruba(ok(answer))[0].fetch_evidence(NAME))


# ── l'esito committente (§10) ──────────────────────────────────────────────


def test_an_outcome_is_the_documented_body():
    transport, wire = _aruba(ok(PUBLIC), ok(TAKEN))
    name = _run(transport.send_outcome(NAME, "EC01", description="Desc", number="1", year=2018, position=1,
                                       message_id="7865"))
    assert name == "IT01879020517_jtlk1_EC_001.xml"
    assert _query(wire.seen[1]) == {"filename": NAME, "includeFile": "false", "includePdf": "false"}
    sent = wire.seen[2]
    assert _address(sent) == ("POST", f"{LIVE}/services/invoice/in/sendEsitoCommittente")
    assert sent.headers["content-type"] == "application/json"
    assert json.loads(sent.content) == {
        "filename": NAME, "sdiId": 1263, "esito": "EC01", "numero": "1", "anno": 2018, "posizione": 1,
        "descrizione": "Desc", "messageId": "7865"}


@pytest.mark.parametrize(("response", "said", "expected"), [
    ("accepted", {}, {"esito": "EC01"}),
    ("refused", {"reason": "Importo errato"}, {"esito": "EC02", "descrizione": "Importo errato"}),
    ("refused", {"reason": "PREZZO", "note": "Manca lo sconto"}, {"esito": "EC02", "descrizione": "Manca lo sconto"})])
def test_a_response_is_an_outcome_on_the_whole_file(response, said, expected):
    transport, wire = _aruba(ok(PUBLIC), ok(TAKEN))
    assert _run(transport.send_response(NAME, response, **said)) is None
    assert json.loads(wire.seen[2].content) == {"filename": NAME, "sdiId": 1263, **expected}


@pytest.mark.parametrize(("code", "text", "error"), [
    ("001", "Fattura precedente a 15 giorni", ProviderError), ("002", "Fattura non FPA12", ProviderError),
    ("003", "Deleghe non trovate", CredentialsRejected),
    ("004", "Fattura non trovata o precedente a 30 giorni", ProviderError), ("999", "Errore generico", ProviderError)])
def test_a_refused_outcome_says_why(code, text, error):
    transport, _ = _aruba(ok(PUBLIC), ok({"errorCode": code, "errorDescription": text, "esitoFileName": None}))
    with pytest.raises(error, match=text) as caught:
        _run(transport.send_response(NAME, "accepted"))
    assert type(caught.value) is error and caught.value.code == code


def test_a_private_invoice_has_no_outcome():
    transport, wire = _aruba(ok(_entry(2)))
    with pytest.raises(NotSupported, match="FPR12"):
        _run(transport.send_response(NAME, "refused"))
    assert [request.method for request in wire.seen[1:]] == ["GET"], "l'esito non è partito"


@pytest.mark.parametrize(("response", "error"), [("paid", NotSupported), ("under_query", NotSupported),
                                                 ("boh", ValueError)])
def test_a_word_that_sdi_does_not_know_stops_here(response, error):
    transport, wire = _aruba()
    with pytest.raises(error):
        _run(transport.send_response(NAME, response))
    assert wire.seen == []


def test_an_outcome_whose_answer_is_lost_is_not_repeated():
    transport, wire = _aruba(ok(PUBLIC), lost())
    with pytest.raises(ProviderUnreachable):
        _run(transport.send_response(NAME, "accepted"))
    assert [request.method for request in wire.seen] == ["POST", "GET", "POST"]


def test_how_an_outcome_ended():
    """§10.2."""
    told = {"filename": "IT01879020517_jtlk1_EC_001.xml", "sdiId": 1263, "esito": "EC01", "numero": "1", "anno": 2026,
            "posizione": 1, "descrizione": "Fattura accettata", "messageId": "7865", "status": "OK",
            "errorDescription": None}
    transport, wire = _aruba(ok(told))
    assert _run(transport.outcome_status("IT01879020517_jtlk1_EC_001.xml")) == told
    assert _address(wire.seen[1]) == (
        "GET", f"{LIVE}/services/invoice/in/sendEsitoCommittente/IT01879020517_jtlk1_EC_001.xml")


# ── le callback (§13) ──────────────────────────────────────────────────────

CREATED = {"username": "Utente", "countryCode": "IT", "vatCode": "01879020517", "fiscalCode": "01879020517",
           "sdiIdentification": "11111", "sdiInvoiceFileName": "IT01234567897_00001.xml",
           "invoiceXmlBase64": base64.b64encode(XML).decode(), "sdiMetadataFileName": "IT01234567897_00001_MT_001.xml",
           "metadataXmlBase64": "PG10Lz4="}


def test_the_callback_brings_the_invoice_itself():
    transport, wire = _aruba()
    found = transport.parse_received(CREATED)
    assert found.content == XML and found.provider_id == "IT01234567897_00001.xml" and found.sdi_id == "11111"
    assert found.received_at is None, "la callback non lo dice, e adesso non è quando è arrivata"
    assert found.raw["metadataXmlBase64"] == "PG10Lz4=" and "invoiceXmlBase64" not in found.raw
    assert found.environment == "production" and wire.seen == []
    assert transport.parse_notification(CREATED) is None, "non parla di una fattura inviata"


@pytest.mark.parametrize("payload", [
    {}, {**CREATED, "invoiceXmlBase64": None}, {**CREATED, "sdiInvoiceFileName": ""},
    {"username": "Utente", "inOut": "OUT", "notifyType": "RC", "sdiIdentification": "11111",
     "notifyFileName": "IT01234567897_00001_RC_001.xml", "notifyXmlBase64": "PG10Lz4="}])
def test_the_other_callbacks_do_not_announce_an_invoice(payload):
    assert _aruba()[0].parse_received(payload) is None


# ── la Demo (§14.1) ────────────────────────────────────────────────────────


def test_a_received_invoice_can_be_simulated_in_demo():
    asked = {"countryReceiver": "IT", "vatcodeReceiver": "01879020517", "fiscalcodeReceiver": None}
    transport, wire = _aruba(ok({**asked, "invoiceFileName": "IT55586781434_ICCqO.xml"}, 201), environment="sandbox")
    assert _run(transport.simulate_received_invoice("01879020517")) == "IT55586781434_ICCqO.xml"
    assert _address(wire.seen[1]) == ("POST", f"{DEMO}/services/sdisimulator/invoiceIn")
    assert json.loads(wire.seen[1].content) == asked


def test_production_has_no_simulator():
    transport, wire = _aruba(company_id="01879020517")
    with pytest.raises(ProviderConfigError, match="Demo"):
        _run(transport.simulate_received_invoice())
    assert wire.seen == []
    with pytest.raises(ProviderConfigError, match="company_id"):
        _run(_aruba(environment="sandbox")[0].simulate_received_invoice())


# ── chi scrive come nella 0.12, e ciò che dichiara ─────────────────────────


@pytest.mark.parametrize(("sandbox", "host"), [(True, DEMO), (False, LIVE)])
def test_the_former_way_of_building_it_receives_too(sandbox, host):
    wire = ScriptedWire(SIGN_IN, ok(_page(_entry(1))))
    transport = get_transport("aruba", TransportConfig("aruba", username="utente", password="parola", wire=wire,
                                                       sandbox=sandbox))
    assert _run(transport.list_received()).documents[0].sdi_id == "11110"
    assert str(wire.seen[1].url).startswith(host)


def test_what_it_declares_is_what_it_does():
    transport, _ = _aruba()
    assert {"receive", "evidence", "respond"} <= transport.operations and "confirm" not in transport.operations
    assert "receive" in PROVIDER_PRESETS["aruba"].supports


# ── di fronte ad Aruba simulata ────────────────────────────────────────────

#: Un lunedì mattina: gli esempi vanno da quello prima a oggi.
MONDAY = datetime(2026, 12, 7, 9, 0, tzinfo=UTC)


def _simulated(**options: Any) -> tuple[ArubaTransport, Any]:
    wire = simulated_wire("aruba", clock=MockClock(MONDAY), **options)
    return transport_for_provider("aruba", environment="simulator", wire=wire), wire


def _by_hand(wire: Any, method: str, path: str, body: Any = None) -> Any:
    """Una chiamata che l'adattatore non farebbe mai."""
    signed_in = wire.provider.handle(SimRequest.build(
        "POST", "https://auth.fatturazioneelettronica.aruba.it/auth/signin",
        {"Content-Type": "application/x-www-form-urlencoded"}, b"grant_type=password&username=u&password=p"))
    answer = wire.provider.handle(SimRequest.build(
        method, f"{LIVE}/services/{path}", {"Authorization": f"Bearer {signed_in.json()['access_token']}",
                                            "Content-Type": "application/json"},
        b"" if body is None else json.dumps(body).encode()))
    return answer


def test_a_public_office_answers_and_a_company_does_not():
    transport, wire = _simulated()
    public, private = _run(_all(transport.received()))[:2]
    assert is_simulated_id(public.provider_id) and public.real is False
    _run(transport.send_response(public.provider_id, "refused", reason="Importo errato"))
    assert wire.arrivals[0].responses == [{"word": "EC02", "reason": "Importo errato"}]
    name = _run(transport.send_outcome(public.provider_id, "EC01"))
    assert _run(transport.outcome_status(name))["status"] == "OK"
    with pytest.raises(NotSupported, match="FPR12"):
        _run(transport.send_response(private.provider_id, "accepted"))


@pytest.mark.parametrize(("change", "code"), [
    ({}, "000"), ({"sdiId": 7}, "004"), ({"filename": "IT00000000000_SIMIN20261201.xml"}, "004"),
    ({"filename": "sconosciuto.xml"}, "004")])
def test_the_simulator_checks_an_outcome(change, code):
    transport, wire = _simulated()
    public = _run(transport.list_received()).documents[0]
    body = {"filename": public.provider_id, "sdiId": int(public.sdi_id), "esito": "EC01", **change}
    assert _by_hand(wire, "POST", "invoice/in/sendEsitoCommittente", body).json()["errorCode"] == code


def test_a_late_outcome_and_one_on_a_private_invoice_are_refused():
    transport, wire = _simulated()
    public, private = _run(transport.list_received()).documents[:2]
    asked = {"filename": private.provider_id, "sdiId": int(private.sdi_id), "esito": "EC01"}
    assert _by_hand(wire, "POST", "invoice/in/sendEsitoCommittente", asked).json()["errorCode"] == "002"
    wire.advance(days=8)
    with pytest.raises(ProviderError, match="15 giorni") as caught:
        _run(transport.send_response(public.provider_id, "accepted"))
    assert caught.value.code == "001"


@pytest.mark.parametrize("body", [{}, {"filename": "x", "sdiId": "1263", "esito": "EC01"},
                                  {"filename": "x", "sdiId": 1263, "esito": "accettata"}])
def test_an_outcome_out_of_form_is_a_wrong_request(body):
    assert _by_hand(_simulated()[1], "POST", "invoice/in/sendEsitoCommittente", body).status == 400


def test_the_simulated_list_filters_as_documented():
    transport, _ = _simulated()
    recent = _run(transport.list_received(since=MONDAY - timedelta(days=4)))
    assert [document.issued_on.day for document in recent] == [4, 7]
    stranger = transport_for_provider("aruba", environment="simulator", company_id="99999999990",
                                      wire=simulated_wire("aruba", clock=MockClock(MONDAY)))
    _run(stranger.simulate_received_invoice())
    assert {document.sdi_id for document in _run(stranger.list_received())} == {
        document.sdi_id for document in _run(stranger.list_received(since=MONDAY))}, "solo la sua"


def test_the_twelfth_search_in_a_minute_is_the_last():
    transport, wire = _simulated(provider_limits=True)
    for _ in range(12):
        _run(transport.list_received())
    with pytest.raises(RateLimited) as caught:
        _run(transport.list_received())
    assert caught.value.retry_after == 60
    wire.advance(minutes=1)
    assert len(_run(transport.list_received())) == 6


def test_forty_invoices_are_read_under_the_limit(monkeypatch):
    transport, wire = _simulated(provider_limits=True, samples=False)
    for number in range(40):
        wire.arrive(XML, filename=f"IT01234567897_{number:05}.xml")
    waited: list[float] = []

    async def pause(seconds: float) -> None:
        waited.append(seconds)
        wire.advance(seconds=seconds)

    monkeypatch.setattr(_http, "_sleep", pause)
    found = _run(_all(transport.received()))
    assert len({document.provider_id for document in found}) == 40 and not any(one.problem for one in found)
    assert waited == [60.0] * 3, "una ricerca per l'elenco e quaranta per i file, dodici al minuto"


def test_an_invoice_put_there_arrives_with_its_name_and_its_metadata():
    transport, wire = _simulated(samples=False)
    signed = sign_cades(XML, _make_p12()[0], PASSPHRASE)
    wire.arrive(signed, filename="IT01234567897_00007.xml.p7m")
    [found] = _run(_all(transport.received()))
    assert found.provider_id == "IT01234567897_00007.xml.p7m" and found.content == signed and found.xml == XML
    [metadata] = _run(transport.fetch_received_notifications(found.provider_id))
    receipt = parse_sdi_receipt(metadata.content)
    assert receipt.kind == "MT" and receipt.sdi_id == found.sdi_id
    [hook] = wire.arrival_webhooks()
    announced = transport.parse_received(hook.payload)
    assert announced.content == signed and announced.provider_id == found.provider_id
    assert announced.sdi_id == found.sdi_id


def test_the_receipts_of_a_sent_invoice_are_files_of_sdi():
    transport, wire = _simulated()
    document, invoice = sale(on=MONDAY.date(), transmitter=ArubaTransport.transmitter)
    sent = _run(transport.transmit(document, invoice))
    wire.advance(days=1)
    receipts = _run(transport.fetch_evidence(sent.provider_id))
    assert [parse_sdi_receipt(receipt.content).kind for receipt in receipts] == ["MC"], "chi compra non ha un codice"
    assert all(receipt.real is False and receipt.filename.startswith("IT") for receipt in receipts)
    with pytest.raises(ProviderError):
        _run(transport.fetch_evidence("IT01879020517_mai1.xml"))


def test_the_sample_for_a_public_office_is_a_valid_file():
    transport, _ = _simulated()
    public, private = _run(_all(transport.received()))[:2]
    assert [document.raw["invoiceType"] for document in (public, private)] == ["FPA12", "FPR12"]
    for document in (public, private):
        SCHEMA.assertValid(etree.fromstring(document.xml))
    assert public.invoices()[0].recipient_code == "UFABCD"
