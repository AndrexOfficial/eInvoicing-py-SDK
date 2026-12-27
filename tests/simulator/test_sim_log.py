"""Il registro degli scambi: senza credenziali sempre, senza dati personali quando esce."""
from __future__ import annotations

import base64
import json
import re
from datetime import timedelta

import pytest
from sim_tools import PROVIDERS, START, adapter, run, sale_for, send, simulated

from einvoice.errors import RateLimited, ValidationError
from einvoice.mock import MockClock
from einvoice.simulator import ExchangeLog, compare_logs, is_simulated_id, load_log, simulated_wire
from einvoice.simulator.model import SimRequest, SimResponse
from einvoice.simulator.privacy import MASK, Anonymizer, clean_body, clean_headers, is_secret
from einvoice.transport import TransportConfig, get_transport, transport_for_provider
from einvoice.transport.presets import PROVIDER_PRESETS
from einvoice.transport.presets.model import _hub as hub_preset

every_provider = pytest.mark.parametrize("key", PROVIDERS)
LATER = START.replace(year=2090)
#: Credenziali che non sono parole d'accesso.
NOT_SECRET = {"username", "company_id", "client_id", "smtp_host", "imap_host", "client_cert", "client_key",
              "country_code", "country_mandate", "customer_id"}


def _credentials(key: str) -> dict[str, str]:
    """Un valore riconoscibile per ogni credenziale che il preset chiede."""
    usual = {"username": "utente@pec.example.it", "company_id": "5265877635",
             "smtp_host": "smtp.example.it", "imap_host": "imap.example.it"}
    return {name: usual.get(name, f"Segreto-{name}-0987654321") for name in PROVIDER_PRESETS[key].credentials
            if name not in ("client_cert", "client_key")}


def _talk(key: str, scenario="auto", *, clock=None, ids=None, **options):
    """Un accesso, un invio e una lettura, con credenziali riconoscibili."""
    given = _credentials(key)
    fields = {name: given.pop(name) for name in ("api_key", "username", "password", "company_id") if name in given}
    wire = simulated_wire(key, scenario=scenario, clock=clock, ids=ids)
    transport = adapter(key, wire=wire, extra={**given, **options.pop("extra", {})}, **fields, **options)
    result = send(transport, key)
    run(transport.fetch_status(result.provider_id or "x"))
    return wire


def _everything(wire) -> str:
    """Tutto ciò che il registro ha in memoria, e ciò che scriverebbe tenendo i dati personali."""
    kept = "".join(f"{e.path}{e.query}{e.request_headers}{e.response_headers}" for e in wire.log)
    bodies = b"".join(e.request_body + e.response_body for e in wire.log).decode("utf-8", "replace")
    return kept + bodies + json.dumps(wire.log.to_dict(personal_data=True), ensure_ascii=False)


# ── i segreti ──────────────────────────────────────────────────────────────


@every_provider
def test_no_credential_enters_the_log(key):
    wire = _talk(key)
    assert len(wire.log) >= 1
    seen = _everything(wire)
    for name, value in _credentials(key).items():
        if name in NOT_SECRET:
            continue
        for written in (value, base64.b64encode(value.encode()).decode().rstrip("=")):
            assert written not in seen, name
    # Nemmeno i token che il simulatore dà, qualunque sia il campo: Saphety lo mette in «Data».
    assert re.search(r"SIM-[0-9A-Za-z]+-[0-9A-Z]{20}-", seen) is None


@pytest.mark.parametrize("name", [
    "Authorization", "X-API-Key", "apiKey", "api_key", "password", "PASSWORD", "client_secret", "access_token",
    "refreshToken", "X-APP-KEY", "Cookie", "Set-Cookie", "X-Signature", "vendor_api_key", "encryptedToken"])
def test_the_name_of_a_secret_is_recognised(name):
    assert is_secret(name)
    assert clean_headers({name: "valore"}) == {name.lower(): MASK}
    assert b"valore" not in clean_body(json.dumps({"a": [{name: "valore"}]}).encode(), "application/json")
    assert b"valore" not in clean_body(f"a=1&{name}=valore".encode(), "application/x-www-form-urlencoded")


@pytest.mark.parametrize("name", ["token_type", "keyword", "filename", "monkey", "authorId", "passenger"])
def test_a_name_that_only_looks_like_one_is_left_alone(name):
    assert not is_secret(name)


def test_a_secret_in_the_address_or_in_a_form_is_masked_too():
    wire = simulated_wire("hub")

    async def call() -> None:
        async with wire.http() as client:
            await client.post("https://hub.example/invoices?api_key=segreto1&lang=it",
                              files={"password": (None, "segreto2"), "file": ("a.xml", b"<a/>")})
    run(call())
    exchange, = wire.log
    assert exchange.query == {"api_key": MASK, "lang": "it"}
    assert b"segreto2" not in exchange.request_body and b"<a/>" in exchange.request_body


# ── i dati personali ───────────────────────────────────────────────────────


@every_provider
def test_a_saved_log_names_nobody(key, tmp_path):
    wire = _talk(key)
    _, invoice = sale_for(key)
    text = wire.log.save(tmp_path / "registro.json").read_text(encoding="utf-8")
    personal = {invoice.number, *_credentials(key).values()}
    for party in (invoice.seller, invoice.buyer):
        personal |= {party.name, party.vat_number, party.tax_code, party.address and party.address.street,
                     (party.vat_number or "").lstrip("ABCDEFGHIJKLMNOPQRSTUVWXYZ")}
    for value in filter(None, personal):
        assert value not in text, value
    assert load_log(tmp_path / "registro.json")["simulated"] is True


def test_an_error_is_told_and_a_name_with_the_same_label_is_not():
    """``Descrizione`` è il testo di un errore, il nome di un cliente, la riga di una fattura."""
    kept = Anonymizer().body(
        b"<R><Destinatario><Codice>ABCDEFG</Codice><Descrizione>Mario Rossi</Descrizione></Destinatario>"
        b"<ListaErrori><Errore><Codice>00404</Codice><Descrizione>Fattura duplicata</Descrizione></Errore>"
        b"</ListaErrori></R>", "application/xml")
    assert "Fattura duplicata" in kept and "Mario Rossi" not in kept and "ABCDEFG" not in kept
    kept = Anonymizer().tree({"errors": [{"code": "E12", "description": "Valore errato"}],
                              "items": [{"code": "ART-1", "description": "Cena aziendale"}]})
    assert kept["errors"] == [{"code": "E12", "description": "Valore errato"}]
    assert "Cena" not in str(kept) and "ART-1" not in str(kept)


def test_an_error_that_quotes_somebody_loses_the_quote():
    text = Anonymizer().text("Partita IVA 07643520567 di «Mario Rossi» non valida", "message")
    assert text == "Partita IVA … di «…» non valida"


def test_a_saved_identifier_is_still_a_simulated_one():
    transport, _ = simulated("storecove")
    given = send(transport, "storecove").provider_id
    _, invoice = sale_for("storecove")
    assert invoice.buyer.vat_number in given
    kept = Anonymizer().text(given)
    assert is_simulated_id(kept) and invoice.buyer.vat_number not in kept
    # La stessa cosa dentro un indirizzo.
    assert Anonymizer().path(f"/documents/{given}") == f"/documents/{kept}"


def test_an_identifier_inside_a_question_is_kept_too():
    """Un filtro OData, e il percorso di una voce sola: una parola dell'API e l'identificativo."""
    transport, _ = simulated("storecove")
    given = send(transport, "storecove").provider_id
    kept = Anonymizer().text(given)
    assert kept != given
    assert Anonymizer().tree({"$filter": f"InvoiceID eq guid'{given}'"}) == {"$filter": f"InvoiceID eq guid'{kept}'"}
    assert Anonymizer().path(f"/v1/Invoices(guid'{given}')") == f"/v1/Invoices(guid'{kept}')"
    assert Anonymizer().text("ID eq guid'6f9619ff-8b86-d011-b42d-00c04fc964ff'") == "«testo 1, 48 caratteri»"


def test_a_long_number_without_quotes_is_a_text_like_the_others():
    told = Anonymizer().tree({"phone": 393331234567, "vat": 7643520567, "total": 1220, "id": 912345678901234, "ok": True})
    assert told == {"phone": "«testo 1, 12 caratteri»", "vat": "«testo 2, 10 caratteri»", "total": 1220,
                    "id": 912345678901234, "ok": True}


def test_the_company_in_the_address_is_not_a_word_of_the_api(monkeypatch):
    """«rossi-srl» sembra un pezzo di percorso come «invoices»: lo dice il preset che non lo è."""
    preset = hub_preset("prova", "Prova", "IT", base_url="https://api.prova.example", renderer="fatturapa", extra={
        "upload_path": "/companies/{company_id}/invoices", "status_path": "/companies/{company_id}/invoices/{id}"})
    monkeypatch.setitem(PROVIDER_PRESETS, "prova", preset)
    wire = simulated_wire(preset)
    transport = transport_for_provider("prova", api_key="k", company_id="rossi-srl", wire=wire)
    run(transport.fetch_status(send(transport, "invoicetronic").provider_id))
    assert [e.path.split("/")[2] for e in wire.log] == ["rossi-srl"] * 2, "in memoria si vede"
    saved = json.dumps(wire.log.to_dict(), ensure_ascii=False)
    assert "rossi-srl" not in saved
    assert "/companies/«testo 1, 9 caratteri»/invoices" in saved


def test_the_same_name_keeps_the_same_number():
    """Si vede ancora che il nome mandato è quello restituito, senza vedere il nome."""
    wire = _talk("ksef", clock=MockClock(LATER))
    text = json.dumps(wire.log.to_dict(), ensure_ascii=False)
    assert "«testo 1, " in text


def test_a_secret_in_an_xml_or_in_an_answer_is_masked_too():
    body = b'<s:Login xmlns:s="urn:x"><s:User>anna</s:User><s:Password lang="it">valore</s:Password></s:Login>'
    assert clean_body(body, "text/xml; charset=utf-8") == body.replace(b"valore", MASK.encode())
    exchange = ExchangeLog("prova").add(START, "send", SimRequest("GET", "/x"), SimResponse(
        200, {"Set-Cookie": "id=valore", "Content-Type": "application/json"}, b'{"access_token": "valore"}'))
    assert "valore" not in str(exchange.to_dict()) and exchange.response_headers["set-cookie"] == MASK


def test_who_asks_for_the_personal_data_gets_them(tmp_path):
    wire = _talk("sdi_pec")
    saved = wire.log.save(tmp_path / "intero.json", personal_data=True).read_text(encoding="utf-8")
    assert "utente@pec.example.it" in saved
    assert "Segreto-password" not in saved


def test_what_is_not_a_log_is_refused(tmp_path):
    for content in ("{", "[]", '{"format": "altro"}'):
        (tmp_path / "x.json").write_text(content, encoding="utf-8")
        with pytest.raises(ValidationError):
            load_log(tmp_path / "x.json")


# ── il confronto ───────────────────────────────────────────────────────────


@every_provider
def test_two_equal_runs_have_no_differences(key, tmp_path):
    """Istanti, identificativi e parti cifrate cambiano da sé e non contano.

    Fra i due giri passano settimane intere: le fatture d'esempio arrivano solo nei giorni feriali, e
    Basware dà arrivi ed esiti nella stessa coda.
    """
    before = _talk(key, clock=MockClock(LATER))
    after = _talk(key, clock=MockClock(LATER + timedelta(weeks=6, minutes=7)), ids="altro seme")
    assert [str(d) for d in compare_logs(before.log, after.log)] == []
    saved = load_log(before.log.save(tmp_path / "prima.json"))
    assert compare_logs(saved, after.log) == []


def _hub(wire, **options):
    return get_transport("hub", TransportConfig(
        name="hub", wire=wire, base_url="https://hub.example", api_key="x", **options))


@pytest.mark.parametrize(("options", "where"), [
    ({"extra": {"filename_field": "nomeFile"}}, "request_body.nomeFile"),
    ({"extra": {"upload_path": "/altro"}}, "path"),
    ({"extra": {"extra_fields": {"tipo": "B2B"}}}, "request_body.tipo"),
    ({"extra": {"headers": {"X-Versione": "2"}}}, "request_headers.x-versione"),
])
def test_a_changed_request_is_seen(options, where):
    def log(**changed):
        wire = simulated_wire("hub", extra=changed.get("extra"))
        send(_hub(wire, **changed), "hub")
        return wire.log

    found = compare_logs(log(), log(**options))
    assert f"exchanges[0].{where}" in {difference.where for difference in found}


def _posted(body: bytes, content_type: str):
    wire = simulated_wire("hub")

    async def call() -> None:
        async with wire.http() as client:
            await client.post("https://hub.example/invoices", content=body, headers={"Content-Type": content_type})
    run(call())
    return wire.log


def test_a_changed_content_type_is_seen_and_a_boundary_is_not():
    assert compare_logs(_posted(b"{}", "application/json"), _posted(b"{}", "text/json"))[0].where == (
        "exchanges[0].request_headers.content-type")
    first, second = (f"multipart/form-data; boundary={mark}" for mark in ("9d3a77", '"altro segno"'))
    body = "--{0}\r\nContent-Disposition: form-data; name=\"tipo\"\r\n\r\nB2B\r\n--{0}--\r\n"
    assert compare_logs(_posted(body.format("9d3a77").encode(), first),
                        _posted(body.format("altro segno").encode(), second)) == []


def test_a_field_of_a_form_is_compared_by_name_and_value():
    def log(**fields: str):
        wire = simulated_wire("hub")

        async def call() -> None:
            async with wire.http() as client:
                await client.post("https://hub.example/invoices", data=fields,
                                  files={"file": ("fattura.xml", b"<a/>", "application/xml")})
        run(call())
        return wire.log

    assert compare_logs(log(modo="test"), log(modo="test")) == []
    assert len(compare_logs(log(modo="test"), log(modo="cert"))) == 1
    assert compare_logs(log(modo="test"), log(mode="test"))


def test_a_missing_exchange_is_a_difference():
    one, two = _talk("aruba"), _talk("aruba")
    run(adapter("aruba", wire=two, username="u", password="p").fetch_status(two.documents[0].key))
    found = compare_logs(one.log, two.log)
    assert found and found[0].before is None


# ── come si legge ──────────────────────────────────────────────────────────


def test_an_exchange_says_in_one_line_what_happened():
    transport, wire = simulated("aruba", "rate_limited:7*always@send")
    with pytest.raises(RateLimited):
        send(transport, "aruba")
    lines = [str(exchange) for exchange in wire.log]
    assert lines[0].startswith("#1 auth: POST ") and lines[0].endswith("→ 200")
    assert lines[-1].endswith("→ 429 [rate_limited]")
    assert wire.log.of("auth")[0].request_headers["content-type"].startswith("application/x-www-form-urlencoded")


def test_the_log_forgets_the_oldest_and_can_be_emptied():
    wire = simulated_wire("hub")

    async def many() -> None:
        async with wire.http() as client:
            for _ in range(1005):
                await client.get("https://hub.example/niente")
    run(many())
    assert len(wire.log) == 1000 and wire.log.exchanges[-1].number == 1005
    wire.log.clear()
    assert len(wire.log) == 0
