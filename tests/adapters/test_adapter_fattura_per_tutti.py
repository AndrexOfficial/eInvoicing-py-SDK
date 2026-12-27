"""Fattura per tutti, contro la «Documentazione API di fatturapertutti V1.3.20».

https://fatturapertutti.it/Portals/1/Demo%20api%20fxt%20V1_3_21.html e
https://fatturapertutti.it/supporto/le-api-di-fatturapertutti, lette il 2026-12-26: «I parametri apiKey e
password sono sempre richiesti nel path di tutte le chiamate». La pagina descrive i campi e non ha esempi
con i valori: quelli qui sotto seguono i formati che indica.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import traceback
from typing import Any

import httpx
import pytest

from einvoice.errors import (
    CredentialsRejected,
    DocumentRejected,
    OutcomeUnknown,
    ProviderConfigError,
    ProviderError,
    ProviderUnreachable,
    RateLimited,
    SandboxUnavailable,
    ValidationError,
)
from einvoice.transport import TransportConfig, get_transport, transport_for_provider
from einvoice.transport.adapters.fattura_per_tutti import FatturaPerTuttiTransport
from wire_tools import ScriptedWire, lost, ok, sale

BASE = "https://api.fatturapertutti.it"
TEST = "https://prova.fornitore.example"
#: Con i segni che in un percorso vanno scritti in un altro modo.
KEY, PASSWORD = "Chiave-9f3c/2b", "Pa ss%word#1"
WRITTEN = "Chiave-9f3c%2F2b/Pa%20ss%25word%231"
YES = {"errorCode": 0, "errorMessage": ""}
CONTENT = sale()[0].content


def _fxt(*replies: Any, environment: str = "production", **given: Any) -> tuple[Any, ScriptedWire]:
    wire = ScriptedWire(*replies)
    where = {"sandbox_base_url": TEST} if environment == "sandbox" else {}
    return transport_for_provider("fattura_per_tutti", wire=wire, environment=environment, **{
        "api_key": KEY, "password": PASSWORD, **where, **given}), wire


def run(work: Any) -> Any:
    return asyncio.run(work)


async def _all(documents: Any) -> list[Any]:
    return [document async for document in documents]


def _state(*states: dict[str, Any]) -> httpx.Response:
    """La risposta di ``statodocumento``, coi campi della pagina."""
    told = [{"id": "8841", "data": "2026-12-26", "numero": "2026/0007", "stato": "consegnato",
             "dataStato": "2026-12-26T18:05:00", "identificativoSdi": "11223344556", "note": "", **state}
            for state in states]
    return ok({**YES, "count": len(told), "statoDoc": told})


def _error(code: int, message: str = "Errore", status: int = 200) -> httpx.Response:
    return ok({"errorCode": code, "errorMessage": message}, status)


# ── l'invio ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("environment", ["production", "sandbox"])
def test_the_upload_is_the_one_of_the_page(environment):
    """«POST: /upload/{apiKey}/{password}/{processo}», processo 2: «convalida e approva»."""
    transport, wire = _fxt(ok(YES), environment=environment)
    rendered, invoice = sale()
    result = run(transport.transmit(rendered, invoice))
    (sent,) = wire.seen
    where = BASE if environment == "production" else TEST
    assert (sent.method, str(sent.url)) == ("POST", f"{where}/upload/{WRITTEN}/2")
    assert json.loads(sent.content) == {
        "fileName": rendered.filename,
        "fileXml": "data:text/xml;base64," + base64.b64encode(rendered.content).decode()}
    assert sent.headers["content-type"] == "application/json" and "authorization" not in sent.headers
    assert (result.status, result.provider_id, result.environment) == (
        "submitted", "2026-12-26/2026/0007", environment)
    assert result.raw == YES


def test_an_answer_that_says_nothing_is_an_unknown_outcome():
    """La pagina non descrive la risposta all'invio: senza ``errorCode`` nessuno sa com'è andata."""
    for answer in (ok({}), ok({"esito": "ok"}), ok({"errorCode": None}), httpx.Response(200, text="<html></html>")):
        transport, _wire = _fxt(answer)
        with pytest.raises(OutcomeUnknown):
            run(transport.transmit(*sale()))


@pytest.mark.parametrize(("code", "kind"), [
    (-1, RateLimited), (-2, DocumentRejected), (-3, ProviderUnreachable), (-5, CredentialsRejected),
    (-6, CredentialsRejected), (-7, CredentialsRejected), (-9, CredentialsRejected), (-15, DocumentRejected),
    (-16, DocumentRejected), (-25, ProviderError), (-26, ProviderError), (-31, ProviderUnreachable),
    (-34, CredentialsRejected)])
def test_every_code_of_the_table_says_what_happened(code, kind):
    transport, _wire = _fxt(_error(code, "Accesso negato!"))
    with pytest.raises(ProviderError) as caught:
        run(transport.transmit(*sale()))
    assert type(caught.value) is kind and caught.value.code == code
    assert "Accesso negato!" in str(caught.value) and caught.value.raw["errorCode"] == code
    assert caught.value.retry_after == (60 if code == -1 else None), "«100 accessi al minuto»"


def test_a_code_written_as_a_text_is_still_a_code():
    transport, _wire = _fxt(ok({"errorCode": "0", "errorMessage": ""}), ok({"errorCode": "-5"}))
    assert run(transport.transmit(*sale())).status == "submitted"
    with pytest.raises(CredentialsRejected):
        run(transport.transmit(*sale()))


def test_a_file_it_cannot_take_does_not_leave():
    """«Il file xml può contenere un solo documento ed avere una dimensione massima di 5mb»; la firma
    la mette lui."""
    from dataclasses import replace

    from einvoice.signer import sign_cades
    from test_signer import PASSPHRASE, _make_p12

    transport, wire = _fxt()
    rendered, invoice = sale()
    signed = replace(rendered, content=sign_cades(rendered.content, _make_p12()[0], PASSPHRASE))
    heavy = replace(rendered, content=rendered.content + b" " * (5 * 1024 * 1024))
    for wrong, why in ((signed, "firma"), (heavy, "5 MB")):
        with pytest.raises(ValidationError, match=why):
            run(transport.transmit(wrong, invoice))
    assert wire.seen == []


# ── lo stato ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize(("word", "status"), [
    ("aperto", "pending"), ("chiuso", "pending"), ("firmato", "pending"), ("consegnato", "delivered"),
    ("scartato", "rejected"), ("accettato", "accepted"), ("decorrenza termine", "accepted"),
    ("Consegnato", "delivered"), ("in volo", "unknown")])
def test_the_status_is_asked_with_date_and_number(word, status):
    transport, wire = _fxt(_state({"stato": word, "note": "00404 Fattura duplicata"}))
    found = run(transport.fetch_status("2026-12-26/2026/0007"))
    (asked,) = wire.seen
    assert (asked.method, str(asked.url)) == ("POST", f"{BASE}/statodocumento/{WRITTEN}")
    assert json.loads(asked.content) == {"data": "2026-12-26", "numero": "2026/0007"}
    assert (found.status, found.sdi_status, found.sdi_id) == (status, word, "11223344556")
    assert found.message == "00404 Fattura duplicata" and found.provider_id == "2026-12-26/2026/0007"


def test_after_a_correction_the_last_one_counts():
    """Una fattura scartata si rimanda con la stessa data e lo stesso numero."""
    refused = {"stato": "scartato", "dataStato": "2026-12-26T10:00:00", "note": "00404"}
    taken = {"stato": "consegnato", "dataStato": "2026-12-26T12:00:00", "note": ""}
    for order in ((refused, taken), (taken, refused)):
        transport, _wire = _fxt(_state(*order))
        assert run(transport.fetch_status("2026-12-26/7")).status == "delivered"


def test_an_identifier_of_another_kind_is_not_asked():
    transport, wire = _fxt()
    for wrong in ("8841", "2026-12-26", "2026-12-26/", "ieri/7", ""):
        with pytest.raises(ProviderError, match="data e del numero"):
            run(transport.fetch_status(wrong))
    assert wire.seen == []


def test_a_reading_is_repeated_and_a_sending_is_not(no_waiting):
    transport, wire = _fxt(ok({}, 503), lost(), _state({}))
    assert run(transport.fetch_status("2026-12-26/7")).status == "delivered"
    assert len(wire.seen) == 3 and no_waiting == [0.5, 1.5]
    transport, wire = _fxt(ok({}, 503))
    with pytest.raises(ProviderUnreachable):
        run(transport.transmit(*sale()))
    assert len(wire.seen) == 1


def test_who_asks_to_wait_some_minutes_is_not_asked_again_at_once(no_waiting):
    """-3 e -31: «attendere qualche minuto e riprovare»."""
    transport, wire = _fxt(_error(-31))
    with pytest.raises(ProviderUnreachable):
        run(transport.fetch_status("2026-12-26/7"))
    assert len(wire.seen) == 1 and no_waiting == []


# ── l'esito sconosciuto ────────────────────────────────────────────────────


def test_after_a_lost_answer_the_invoice_is_looked_for():
    transport, wire = _fxt(lost(), _state({"stato": "firmato"}))
    with pytest.raises(OutcomeUnknown) as caught:
        run(transport.transmit(*sale()))
    found = run(transport.recover(*sale(), raw=caught.value.raw))
    assert found.state == "received" and found.result.provider_id == "2026-12-26/2026/0007"
    assert wire.calls == [f"POST /upload/{WRITTEN}/2", f"POST /statodocumento/{WRITTEN}"]


def test_not_found_is_an_answer_and_another_error_is_not():
    """-28: «Nessun documento trovato con i parametri indicati!»"""
    transport, _wire = _fxt(_error(-28))
    found = run(transport.recover(*sale()))
    assert found.state == "not_received" and found.safe_to_resend
    for answer in (_error(-27), _error(-5), ok({}), httpx.Response(200, text="<html></html>")):
        transport, _wire = _fxt(answer)
        with pytest.raises(ProviderError):
            run(transport.recover(*sale()))


def test_a_refused_invoice_with_the_same_number_can_be_an_older_one():
    transport, _wire = _fxt(_state({"stato": "scartato"}))
    found = run(transport.recover(*sale()))
    assert found.state == "unknown" and found.safe_to_resend and "scartata" in found.message


# ── le credenziali restano fuori ───────────────────────────────────────────


def _told(exc: BaseException) -> str:
    """Tutto ciò che un errore racconta, con ciò da cui nasce."""
    parts: list[str] = ["".join(traceback.format_exception(exc))]
    seen: BaseException | None = exc
    while seen is not None:
        request = getattr(seen, "_request", None)
        parts += [str(seen), repr(seen), repr(getattr(seen, "raw", "")), repr(request)]
        seen = seen.__cause__ or seen.__context__
    return " ".join(parts)


def _refuse_with_the_address(request: httpx.Request) -> httpx.Response:
    """La pagina d'errore di un server web, che ripete l'indirizzo com'è e decodificato."""
    from urllib.parse import unquote

    return httpx.Response(500, text=f"<p>{request.url}</p><p>{unquote(str(request.url))}</p>")


def _broken(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadError(f"connessione chiusa: {request.url}", request=request)


def _moved(request: httpx.Request) -> httpx.Response:
    return httpx.Response(307, headers={"Location": f"https://altrove.example{request.url.raw_path.decode()}"})


def _echoed(request: httpx.Request) -> httpx.Response:
    return ok({"errorCode": -2, "errorMessage": f"{request.url.raw_path.decode()} con {KEY} e {PASSWORD}"})


def _accepted(request: httpx.Request) -> httpx.Response:
    return ok({**YES, "indirizzo": str(request.url)})


@pytest.mark.parametrize("reply", [_refuse_with_the_address, _broken, _moved, _echoed, _accepted, lost(),
                                   lost(httpx.ConnectError)])
def test_the_credentials_are_nowhere_to_be_read(reply, caplog):
    events: list[Any] = []
    transport, wire = _fxt(reply, reply, reply, reply, on_request=events.append)
    told = [repr(transport), repr(transport.addresses()), repr(transport.config)]
    with caplog.at_level(logging.DEBUG):
        for work in (lambda: transport.transmit(*sale()), lambda: transport.fetch_status("2026-12-26/7")):
            try:
                told.append(repr(run(work())))
            except ProviderError as exc:
                told.append(_told(exc))
    told += [record.getMessage() for record in caplog.records] + [repr(event) for event in events]
    everything = " ".join(told)
    assert WRITTEN in str(wire.seen[0].url), "sono partite davvero"
    answered = any(event.status for event in events)
    assert ("httpx" in {record.name for record in caplog.records}) is answered, "httpx scrive la sua riga"
    for secret in (KEY, PASSWORD, *WRITTEN.split("/")):
        assert secret not in everything
    assert {event.path for event in events} == {"/upload/apiKey/password/{…}", "/statodocumento/apiKey/password"}


def test_two_calls_at_once_do_not_lose_the_mask(caplog):
    """La maschera della riga di httpx vale per la sua chiamata."""
    async def both() -> None:
        ours, _wire = _fxt(ok(YES))
        other, _other = _fxt(ok(YES), api_key="Altra-chiave", password="Altra-parola")
        await asyncio.gather(ours.transmit(*sale()), other.transmit(*sale()))

    with caplog.at_level(logging.INFO):
        run(both())
        logging.getLogger("httpx").info("una riga di altri: %s", "resta")
    lines = [record.getMessage() for record in caplog.records if record.name == "httpx"]
    assert len(lines) == 3 and lines[-1] == "una riga di altri: resta"
    assert not [line for line in lines if "Chiave" in line or "chiave" in line or "parola" in line]


def test_the_credentials_do_not_travel_in_the_clear():
    with pytest.raises(ProviderConfigError, match="TLS"):
        _fxt(ok(YES), base_url="http://ponte.example")
    wire = ScriptedWire(ok(YES))
    before = get_transport("hub", TransportConfig(name="fattura_per_tutti", api_key=KEY, password=PASSWORD, wire=wire,
                                                  base_url="http://ponte.example"))
    with pytest.raises(ProviderConfigError, match="TLS"):
        run(before.transmit(*sale()))
    assert wire.seen == []


# ── come si costruisce ─────────────────────────────────────────────────────


def test_both_credentials_are_needed():
    for missing in ("api_key", "password"):
        with pytest.raises(ProviderConfigError, match=missing):
            _fxt(**{missing: ""})
    with pytest.raises(SandboxUnavailable):
        transport_for_provider("fattura_per_tutti", environment="sandbox", api_key=KEY, password=PASSWORD,
                               wire=ScriptedWire())


def test_the_access_is_tried_without_sending():
    transport, wire = _fxt(_error(-28), _error(-5))
    assert run(transport.check()).access == "accepted", "nessuna fattura inviata non è un rifiuto"
    assert wire.body()["ciclo"] == "V" and wire.body()["totaleDocumenti"] == 1
    assert run(transport.check()).access == "refused"


@pytest.mark.filterwarnings("ignore::einvoice.errors.SandboxNotApplied")
def test_written_as_in_0_12():
    """Il costruttore non rifiuta: lo dice la prima chiamata. A un indirizzo di chi chiama va la
    richiesta di allora."""
    config = {"name": "fattura_per_tutti", "api_key": KEY}
    wire = ScriptedWire(ok({"id": "7"}))
    late = get_transport("hub", TransportConfig(**config, wire=wire))
    assert isinstance(late, FatturaPerTuttiTransport)
    with pytest.raises(ProviderError, match="password"):
        run(late.transmit(*sale()))
    assert wire.seen == []
    mine = get_transport("hub", TransportConfig(**config, base_url="https://ponte.example/api", wire=wire))
    assert not isinstance(mine, FatturaPerTuttiTransport)
    assert run(mine.transmit(*sale())).provider_id == "7" and wire.calls == ["POST /api/invoices"]
