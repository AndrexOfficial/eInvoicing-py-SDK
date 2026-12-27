"""Fattura per tutti dà le fatture ricevute, e il file di quelle inviate com'è da loro.

Una chiamata sola, ``listadocumenti``, contro la «Documentazione API di fatturapertutti V1.3.20»
(https://fatturapertutti.it/Portals/1/Demo%20api%20fxt%20V1_3_21.html), letta il 2026-12-26. La pagina descrive
i campi e non ha esempi con i valori.
"""
from __future__ import annotations

import base64
import json
from datetime import UTC, date, datetime
from typing import Any

import httpx
import pytest
from test_adapter_fattura_per_tutti import BASE, CONTENT, WRITTEN, YES, _error, _fxt, run

from einvoice.errors import ProviderError
from einvoice.signer import sign_cades
from einvoice.transport.adapters.fattura_per_tutti import FatturaPerTuttiTransport
from test_signer import PASSPHRASE, _make_p12
from wire_tools import ok


def _bought(code: str, created: str, **changes: Any) -> dict[str, Any]:
    """Una voce di ``listadocumenti``, coi campi della pagina."""
    return {"tipo": "TD01", "tipoDocumento": "Fattura", "data": created[:10], "numero": "12",
            "dataDocumento": "2026-12-20", "numeroDocumento": "88/B", "partitaIva": "IT09876543217",
            "soggetto": "Fornitore Srl", "importo": 122.0, "imponibile": 100.0, "totaleIva": 22.0,
            "stato": "consegnato", "dataStato": created, "identificativoSdi": "11223344999", "note": "",
            "descrizione": "", "notifica": None, "statoFxt": "", "nomeFileXml": "IT09876543217_00088.xml",
            "dimensioneFileXml": len(CONTENT), "fileXml": "", "code": code, "dataCreazione": created, **changes}


def _list(*items: dict[str, Any]) -> httpx.Response:
    return ok({**YES, "totaleDocumenti": len(items), "dimensioneFiles": 0, "documento": list(items),
               "dataCreazione": items[-1]["dataCreazione"] if items else None})


# ── ciò che arriva ─────────────────────────────────────────────────────────


@pytest.fixture
def today(monkeypatch):
    """Il 26 dicembre 2026, alle 18 in Italia."""
    monkeypatch.setattr(FatturaPerTuttiTransport, "_now", lambda _self: datetime(2026, 12, 26, 17, 0, tzinfo=UTC))


def test_the_purchases_are_listed_as_the_page_says(today):
    """``ciclo`` A = Acquisto; «Il periodo richiesto non può essere superiore a 12 mesi»."""
    transport, wire = _fxt(_list(_bought("c-1", "2026-12-21T09:15:00")))
    page = run(transport.list_received(since=date(2026, 12, 20)))
    (asked,) = wire.seen
    assert (asked.method, str(asked.url)) == ("POST", f"{BASE}/listadocumenti/{WRITTEN}")
    assert json.loads(asked.content) == {
        "ciclo": "A", "dataDal": "2025-12-27T00:00:00", "dataAl": "2026-12-26T23:59:59", "ordineDocumenti": 0,
        "totaleDocumenti": 100, "fileXml": False, "dataCreazione": "2026-12-19T21:00:00"}
    (found,) = page.documents
    assert (found.provider_id, found.number, found.sender, found.sdi_id, found.issued_on, found.filename) == (
        "2026-12-21T09:15:00/c-1", "88/B", "IT09876543217", "11223344999", date(2026, 12, 20),
        "IT09876543217_00088.xml")
    assert found.received_at == datetime(2026, 12, 21, 8, 15, tzinfo=UTC) and found.confirmed is None
    assert page.next is None and not page.message


@pytest.mark.parametrize("closed", [True, False], ids=["estremo compreso", "estremo escluso"])
def test_a_page_starts_where_the_last_one_ended(today, closed):
    """Se ``dataCreazione`` comprenda l'istante chiesto la pagina non lo dice: nei due casi ogni fattura
    esce una volta."""
    stored = [_bought(f"c-{n}", when) for n, when in enumerate((
        "2026-12-01T08:00:00", "2026-12-02T08:00:00", "2026-12-02T08:00:00", "2026-12-02T08:00:01",
        "2026-12-03T08:00:00"))]

    def answer(request: httpx.Request) -> httpx.Response:
        asked = json.loads(request.content)
        since = asked.get("dataCreazione", "")
        found = [item for item in stored if item["dataCreazione"] > since or (closed and item["dataCreazione"] == since)]
        return _list(*found[:asked["totaleDocumenti"]]) if found else _error(-28)

    transport, _wire = _fxt(*[answer] * 9)
    seen, mark = [], None
    while True:
        page = run(transport.list_received(after=mark, limit=2))
        seen += [document.provider_id.partition("/")[2] for document in page]
        mark = page.next
        if mark is None:
            break
    assert seen == ["c-0", "c-1", "c-2", "c-3", "c-4"]


def test_nothing_received_is_an_empty_list(today):
    for answer in (_error(-28), _list()):
        transport, _wire = _fxt(answer)
        assert run(transport.list_received()).documents == []


def test_a_list_that_cannot_be_read_is_not_an_empty_one(today):
    for answer in (ok(YES), ok({**YES, "documento": [{"numero": "1"}]}), ok({**YES, "documento": "niente"})):
        transport, _wire = _fxt(answer)
        with pytest.raises(ProviderError, match="elenco"):
            run(transport.list_received())


def test_who_asks_further_back_is_told(today):
    transport, _wire = _fxt(_list())
    assert "27/12/2025" in run(transport.list_received(since=date(2024, 1, 1))).message
    with pytest.raises(ProviderError, match="next"):
        run(transport.list_received(after="domani"))


@pytest.mark.parametrize("written", [
    base64.b64encode(CONTENT).decode(), "data:text/xml;base64," + base64.b64encode(CONTENT).decode(),
    CONTENT.decode()], ids=["base64", "base64 col prefisso dell'invio", "testo"])
def test_the_file_comes_from_the_same_list(written):
    others = [_bought(f"x-{n}", "2026-12-21T09:15:00") for n in range(9)]
    transport, wire = _fxt(_list(*others, _bought("x-9", "2026-12-21T09:15:00")),
                           _list(*others, _bought("c-1", "2026-12-21T09:15:00", fileXml=written)))
    found = run(transport.fetch_received("2026-12-21T09:15:00/c-1"))
    assert found.content == CONTENT and found.invoices()[0].number == "2026/0007"
    assert "fileXml" not in found.raw and CONTENT.decode() not in repr(found.raw)
    assert json.loads(wire.seen[0].content) == {
        "ciclo": "A", "dataDal": "2025-12-22T00:00:00", "dataAl": "2026-12-21T23:59:59", "ordineDocumenti": 0,
        "totaleDocumenti": 10, "dataCreazione": "2026-12-21T09:14:59", "fileXml": True, "base64": True}
    assert wire.body()["totaleDocumenti"] == 100, "non era fra le prime dieci: se ne chiedono di più"


def test_a_signed_file_is_kept_with_its_signature():
    """L'originale è la busta: la fattura si legge dentro."""
    signed = sign_cades(CONTENT, _make_p12()[0], PASSPHRASE)
    transport, _wire = _fxt(_list(_bought("c-1", "2026-12-21T09:15:00", nomeFileXml="IT09876543217_00088.xml.p7m",
                                          fileXml=base64.b64encode(signed).decode())))
    found = run(transport.fetch_received("2026-12-21T09:15:00/c-1"))
    assert (found.content, found.xml, found.filename) == (signed, CONTENT, "IT09876543217_00088.xml.p7m")


def test_a_file_that_is_not_there():
    transport, _wire = _fxt(_list(_bought("c-1", "2026-12-21T09:15:00")), _error(-28))
    with pytest.raises(ProviderError, match="non porta il file"):
        run(transport.fetch_received("2026-12-21T09:15:00/c-1"))
    with pytest.raises(ProviderError, match="non è fra quelle"):
        run(transport.fetch_received("2026-12-21T09:15:00/c-1"))
    with pytest.raises(ProviderError, match="istante"):
        run(transport.fetch_received("c-1"))


# ── la fattura inviata, com'è da loro ──────────────────────────────────────

SENT = "2026-12-26/7/A"
#: «interpreta, converte, controlla i dati ricevuti e compone una fattura elettronica perfetta».
REWRITTEN = CONTENT.replace(b"<FormatoTrasmissione>", b"<!-- riscritta --><FormatoTrasmissione>")


def _sold(**changes: Any) -> dict[str, Any]:
    """Una voce del ciclo V: ``soggetto`` è il cliente, e il protocollo ha una data sua."""
    return {**_bought("v-1", "2026-12-26T18:00:00"),
            "data": "2026-12-28", "numero": "31", "dataDocumento": "2026-12-26", "numeroDocumento": "7/A",
            "dataStato": "2026-12-28T10:05:00", "nomeFileXml": "IT01234567897_00031.xml",
            "fileXml": base64.b64encode(REWRITTEN).decode(), **changes}


def test_the_invoice_to_keep_is_the_one_they_sent():
    transport, wire = _fxt(_list(_sold()))
    (kept,) = run(transport.fetch_evidence(SENT))
    (asked,) = wire.seen
    assert (asked.method, str(asked.url)) == ("POST", f"{BASE}/listadocumenti/{WRITTEN}")
    assert json.loads(asked.content) == {
        "ciclo": "V", "dataDal": "2026-12-26T00:00:00", "dataAl": "2027-12-25T23:59:59", "numero": "7/A",
        "fileXml": True, "base64": True}
    assert (kept.kind, kept.content, kept.filename, kept.provider_id, kept.environment) == (
        "original", REWRITTEN, "IT01234567897_00031.xml", SENT, "production") and kept.content != CONTENT
    assert kept.at == datetime(2026, 12, 28, 9, 5, tzinfo=UTC)
    assert kept.raw["identificativoSdi"] == "11223344999" and "fileXml" not in kept.raw


@pytest.mark.parametrize("state", [
    {"identificativoSdi": "", "stato": "firmato"}, {"identificativoSdi": None, "stato": "aperto"},
    {"stato": "scartato"}])
def test_an_invoice_that_is_not_at_sdi_has_no_original(state):
    transport, _wire = _fxt(_list(_sold(**state)))
    assert run(transport.fetch_evidence(SENT)) == []


def test_after_a_refusal_the_original_is_the_invoice_that_followed():
    """Stessa data e stesso numero: la scartata e quella corretta."""
    refused = _sold(code="v-0", stato="scartato", dataStato="2026-12-27T10:00:00", fileXml="")
    for listed in ((refused, _sold()), (_sold(), refused)):
        transport, _wire = _fxt(_list(*listed))
        (kept,) = run(transport.fetch_evidence(SENT))
        assert kept.raw["code"] == "v-1" and kept.content == REWRITTEN


@pytest.mark.parametrize("answer", [
    _error(-28), _list(_sold(numeroDocumento="7/B")), _list(_sold(dataDocumento="2027-01-07")),
    _list(_sold(fileXml="")), _list(_sold(fileXml="<html>Errore</html>")), ok(YES)])
def test_another_invoice_is_never_taken_for_this_one(answer):
    transport, _wire = _fxt(answer)
    with pytest.raises(ProviderError):
        run(transport.fetch_evidence(SENT))


def test_an_identifier_of_something_else_has_no_original():
    transport, wire = _fxt()
    with pytest.raises(ProviderError, match="della data e del numero"):
        run(transport.fetch_evidence("11223344999"))
    assert wire.seen == []
