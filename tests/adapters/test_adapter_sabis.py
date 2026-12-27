"""SABIS, contro la specifica della «Universali sąsaja».

Tutto si apre da https://sabis.nbfc.lt/universali-sasaja/, letta il 2026-12-26: la specifica
SABIS_TS_ISA-P17 v7.00 del 16/1/2026, con la sua OpenAPI, e la v7.01 del 16/12/2026, da cui vengono i codici
d'errore dell'invio (§2.2.2.5). La fattura è quella d'esempio del §2.5, coi suoi codici e il suo contratto.
"""
from __future__ import annotations

import asyncio
import base64
import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx
import pytest

from einvoice import (
    Address,
    DocumentReference,
    DocumentType,
    Invoice,
    LineItem,
    Party,
    Payment,
    get_renderer,
)
from einvoice.errors import (
    CredentialsRejected,
    DocumentRejected,
    OutcomeUnknown,
    ProviderError,
    ProviderUnreachable,
    RateLimited,
    ValidationError,
)
from einvoice.transport import TransportConfig, transport_for_provider
from einvoice.transport.adapters.sabis import SabisTransport
from wire_tools import ScriptedWire, lost, ok, sale

API = "https://api.sabis-mok.nbfc.lt/api"
#: Le 13 a Vilnius.
NOON = datetime(2026, 12, 26, 11, 0, tzinfo=UTC)
#: §2.1.2: la risposta d'esempio, con un token più corto.
TOKEN = ok({"access_token": "eyJhbGciOiJSUzI1NiJ9", "token_type": "Bearer", "expires_in": 299})
CREDENTIALS = {"username": "ext-system-id", "password": "kodas"}
UID = "0e6f7e5c-3b1d-4b7e-9a53-1f0c5d2a7b10"
SELLER = Party(name="Novian pro, UAB", vat_number="LT100001321717", country_code="LT", registration_number="300064148",
               address=Address("Gynėjų g. 14", "LT-01109", "Vilnius", country="LT"))
BUYER = Party(name="Nacionalinis bendrųjų funkcijų centras", vat_number="LT111222333", country_code="LT",
              registration_number="304768872", address=Address("G. Vilko g. 12", "LT-03163", "Vilnius", country="LT"))


class _Wire(ScriptedWire):
    """Un filo con l'orologio fermo."""

    @staticmethod
    def now() -> datetime:
        return NOON


def run(work: Any) -> Any:
    return asyncio.run(work)


def bill(renderer: str = "ubl", *, buyer: Party = BUYER, **changes: Any) -> Any:
    """La fattura d'esempio e il suo file: gli argomenti di ``transmit``."""
    invoice = Invoice(**{"number": "A-2024/124", "date": date(2024, 7, 1), "seller": SELLER, "buyer": buyer,
                         "lines": [LineItem("Prekės/ paslaugos pavadinimas", 7, 400, 21)],
                         "references": [DocumentReference("contract", "8-104")],
                         "payments": [Payment(due_date=date(2024, 8, 1))], **changes})
    return get_renderer(renderer).render(invoice), invoice


def sabis(*replies: Any, environment: str | None = "sandbox", token: bool = True, **given: Any) -> Any:
    return transport_for_provider("sabis", wire=_Wire(*([TOKEN] if token else []), *replies),
                                  environment=environment, **{**CREDENTIALS, **given})


def _wire(transport: Any) -> ScriptedWire:
    """Il filo con le risposte scritte, sotto i controlli del pacchetto."""
    return transport._gate.inner


def _asked(transport: Any, index: int = -1) -> str:
    request = _wire(transport).seen[index]
    return f"{request.method} {request.url}"


def _sent(transport: Any, index: int = -1) -> Any:
    return json.loads(_wire(transport).seen[index].content)


def _state(state: str, when: str = "2024-07-02T10:00:00.000000+03:00", note: str = "") -> dict[str, Any]:
    """``State`` (§2.3): la data come nell'esempio, la nota dove c'è."""
    return {"date": when, "state": state, "system": "SABIS", **({"note": note} if note else {})}


def _entry(*states: dict[str, Any], uid: str = UID, document: Any = None) -> dict[str, Any]:
    """``Data`` (§2.3): la fattura, la sua storia, il suo identificativo."""
    rendered = (document or bill())[0]
    return {"dataInvoice": {"eInvoice": rendered.content.decode(), "invoiceUID": uid},
            "dataStates": list(states) or [_state("PROVIDED")], "invoiceUID": uid}


def _no(*errors: tuple[str, str], status: int = 400) -> httpx.Response:
    """``Array of: Error``: il codice manca negli errori delle regole EN 16931 e Peppol."""
    return ok([{**({"code": code} if code else {}), "errorText": text} for code, text in errors], status)


# ── l'accesso e l'invio ────────────────────────────────────────────────────


@pytest.mark.parametrize("environment, host", [
    ("sandbox", "https://api.sabis-mok.nbfc.lt/api"), ("production", "https://api.sabis.nbfc.lt/api")])
def test_an_invoice_is_presented(environment, host):
    """``auth`` (§2.1.2): ID e codice in ``Basic``, nessun corpo. ``postInvoice`` (§2.2.2.5): l'XML dentro il JSON."""
    rendered, invoice = bill()
    transport = sabis(ok({"invoiceUID": UID}), environment=environment)
    assert isinstance(transport, SabisTransport)
    result = run(transport.transmit(rendered, invoice))
    login, request = _wire(transport).seen
    assert (login.method, str(login.url), login.content) == ("POST", f"{host}/auth", b"")
    assert base64.b64decode(login.headers["authorization"].removeprefix("Basic ")) == b"ext-system-id:kodas"
    assert login.headers["accept"] == "application/json"
    assert (request.method, str(request.url)) == ("POST", f"{host}/invoices")
    assert request.headers["authorization"] == "Bearer eyJhbGciOiJSUzI1NiJ9"
    assert json.loads(request.content) == {"eInvoice": rendered.content.decode()}
    assert (result.status, result.provider_id) == ("submitted", UID)
    assert "Attenzione" not in result.message


def test_the_file_has_what_the_specification_asks():
    """§2.5: gli elementi obbligatori dell'esempio, scritti dal formato ``ubl``."""
    written = bill()[0].content.decode()
    for element in ("<cbc:DueDate>2024-08-01</cbc:DueDate>", "<cbc:InvoiceTypeCode>380</cbc:InvoiceTypeCode>",
                    "<cbc:DocumentCurrencyCode>EUR</cbc:DocumentCurrencyCode>", "<cbc:ID>8-104</cbc:ID>",
                    "<cbc:CompanyID>300064148</cbc:CompanyID>", "<cbc:CompanyID>304768872</cbc:CompanyID>",
                    "urn:cen.eu:en16931:2017#compliant#urn:fdc:peppol.eu:2017:poacc:billing:3.0"):
        assert element in written, element


def test_a_token_serves_until_it_expires(monkeypatch):
    """Dura 299 secondi: si rinnova poco prima, non a ogni chiamata."""
    clock = [1000.0]
    monkeypatch.setattr("einvoice.transport.adapters.sabis.time.monotonic", lambda: clock[0])
    monkeypatch.setattr("einvoice.transport._tokens.time.monotonic", lambda: clock[0])
    told = ok(_entry())
    transport = sabis(told, told, TOKEN, told)
    for seconds in (0, 200, 90):
        clock[0] += seconds
        run(transport.fetch_status(UID))
    assert [request.url.path for request in _wire(transport).seen] == [
        "/api/auth", f"/api/invoices/{UID}", f"/api/invoices/{UID}", "/api/auth", f"/api/invoices/{UID}"]


def test_an_expired_token_is_renewed_and_the_invoice_leaves_once():
    """Un 401 vuol dire che la fattura non è stata presa: si rientra e si rimanda."""
    transport = sabis(_no(("", "Unauthorized"), status=401), TOKEN, ok({"invoiceUID": UID}))
    assert run(transport.transmit(*bill())).provider_id == UID
    assert _wire(transport).calls == ["POST /api/auth", "POST /api/invoices", "POST /api/auth", "POST /api/invoices"]


@pytest.mark.parametrize("reply, kind", [
    (ok({}, 401), CredentialsRejected), (ok({"klaida": "?"}), ProviderError), (lost(), ProviderUnreachable)])
def test_without_access_nothing_leaves(reply, kind):
    transport = sabis(reply, token=False)
    with pytest.raises(kind) as refused:
        run(transport.transmit(*bill()))
    assert not isinstance(refused.value, OutcomeUnknown)
    assert _wire(transport).calls == ["POST /api/auth"]


def test_the_credentials_are_tried_with_the_access_alone():
    transport = sabis()
    assert run(transport.check()).ready
    assert _wire(transport).calls == ["POST /api/auth"]


@pytest.mark.parametrize("environment, kind", [("sandbox", ValidationError), (None, ProviderError)])
@pytest.mark.parametrize("renderer", ["cii", "fatturapa"])
def test_only_a_ubl_invoice_leaves(renderer, environment, kind):
    """«Pagal Peppol BIS Billing 3.0 standarto Invoice arba Credit Note specifikacijas». Chi scrive come nella 0.12
    riceve un errore del fornitore."""
    transport = sabis(environment=environment)
    with pytest.raises(kind):
        run(transport.transmit(*sale(renderer=renderer)))
    assert _wire(transport).seen == []


# ── i rifiuti ──────────────────────────────────────────────────────────────


def test_a_refusal_says_the_code_and_what_it_means():
    """§2.2.2.5: il testo di SABIS è in lituano e porta codici di aziende; qui il codice noto si dice in italiano."""
    text = ('Sistemoje nėra užregistruota sutartis, kurios pirkėjo arba tiekėjo sutarties numeris "8-104", tiekėjas '
            '"300064148", pirkėjas "304768872" ir būsena yra "Sudaryta".')
    transport = sabis(_no(("SB103BR031012B", text), ("SB103BR031019B", "Sąskaitoje nurodyta daugiau nei 300 eilučių.")))
    with pytest.raises(DocumentRejected) as refused:
        run(transport.transmit(*bill()))
    assert refused.value.code == "SB103BR031012B"
    told = str(refused.value)
    assert "non c'è un contratto concluso con quel numero" in told and "più di 300 righe (SB103BR031019B)" in told
    assert "304768872" not in told


def test_a_rule_of_the_standard_has_no_code():
    """«Užpildomas tik laukas „errorText“, kur klaidos pranešimo pradžioje, po „content=“ yra klaidos kodas»."""
    transport = sabis(_no(("", "content=[BR-CO-25]-In case the Amount due for payment (BT-115) is positive…")))
    with pytest.raises(DocumentRejected, match="BR-CO-25") as refused:
        run(transport.transmit(*bill()))
    assert refused.value.code is None


@pytest.mark.parametrize("body", [
    httpx.Response(400, text="<html>Bad Request</html>"), ok({"errorText": "?"}, 400), ok([{"klaida": 1}], 400),
    ok(["?"], 400), httpx.Response(400)])
def test_a_refusal_written_another_way_is_still_a_refusal(body):
    with pytest.raises(DocumentRejected):
        run(sabis(body).transmit(*bill()))


@pytest.mark.parametrize("path, ask, minutes", [
    ("invoice-states", lambda t: t.fetch_statuses(since=date(2026, 12, 26)), 5),
    ("invoices/changes", lambda t: t.list_received(since=date(2026, 12, 26)), 10),
    ("invoices/changes", lambda t: t.recover(*bill()), 10)])
def test_a_list_asked_too_soon_says_how_long_to_wait(path, ask, minutes):
    """«Jei metodas bus pakviestas per dažnai, SABIS gražins klaidą su kodu 459 (Too Many Requests)»."""
    transport = sabis(httpx.Response(459, text="Too Many Requests"))
    with pytest.raises(RateLimited, match=f"una volta ogni {minutes} minuti") as refused:
        run(ask(transport))
    assert refused.value.retry_after == minutes * 60
    assert f"/api/{path}?" in _asked(transport) and len(_wire(transport).seen) == 2


# ── una risposta persa ─────────────────────────────────────────────────────


@pytest.mark.parametrize("reply", [
    lost(), ok({}, 502), ok({"rezultatas": "ok"}), httpx.Response(200, text="<html>Prisijungimas</html>")])
def test_a_lost_answer_never_reads_as_a_refusal(reply):
    transport = sabis(reply)
    with pytest.raises(OutcomeUnknown) as unknown:
        run(transport.transmit(*bill()))
    assert unknown.value.raw["sent_at"] == NOON.isoformat()
    assert len(_wire(transport).seen) == 2, "una fattura non si rimanda da sola"


SENT_AT = {"sent_at": NOON.isoformat()}


def test_an_invoice_is_found_again_among_those_presented():
    """``getInvoicesChanges`` (§2.2.2.2), dal lato di chi emette e dal giorno dell'invio."""
    document = bill()
    transport = sabis(ok([_entry(uid="altra", document=bill(number="A-2024/125")),
                          _entry(_state("PROVIDED", "2026-12-26T13:00:02.1+02:00"), document=document)]))
    found = run(transport.recover(*document, raw=SENT_AT))
    assert _asked(transport) == (f"GET {API}/invoices/changes?date=2026-12-26&state=PROVIDED&partyType=SUPPLIER"
                                 "&noDimensions=true&noSteps=true")
    assert (found.state, found.result.provider_id, found.result.filename) == ("received", UID, document[0].filename)


def test_an_invoice_that_is_not_there_can_leave_again():
    transport = sabis(ok([_entry(uid="altra", document=bill(number="A-2024/125"))]), ok({"invoiceUID": UID}))
    assert run(transport.resend(*bill(), raw=SENT_AT)).provider_id == UID
    assert _wire(transport).calls[-2:] == ["GET /api/invoices/changes", "POST /api/invoices"]


def test_the_day_after_midnight_in_vilnius_is_still_searched():
    """Alle 22:05 di Greenwich a Vilnius è il giorno dopo: si riparte da dieci minuti prima, che è ancora oggi."""
    transport = sabis(ok([]))
    run(transport.recover(*bill(), raw={"sent_at": "2026-12-26T22:05:00+00:00"}))
    assert "date=2026-12-26&" in _asked(transport)


@pytest.mark.parametrize("changes", [
    {"number": "A-2024/125"}, {"date": date(2024, 7, 2)}, {"buyer": replace(BUYER, registration_number="188659752")}])
def test_a_similar_invoice_is_not_this_one(changes):
    found = run(sabis(ok([_entry(document=bill(**changes))])).recover(*bill()))
    assert (found.state, found.safe_to_resend) == ("not_received", True)


def test_a_rejected_twin_is_for_a_person():
    """Il numero di una fattura respinta si può usare di nuovo: senza l'ora dell'invio non si sa quale sia."""
    twin = _entry(_state("PROVIDED", "2026-12-26T12:59:00+02:00"), _state("REJECTED", "2026-12-26T13:20:00+02:00"))
    found = run(sabis(ok([twin])).recover(*bill()))
    assert (found.state, found.safe_to_resend) == ("unknown", False)
    # Con l'ora: è quella appena mandata, e l'hanno già respinta.
    assert run(sabis(ok([twin])).recover(*bill(), raw=SENT_AT)).result.provider_id == UID
    # Con l'ora: è di stamattina, e la nuova non è arrivata.
    old = _entry(_state("PROVIDED", "2026-12-26T09:00:00+02:00"), _state("REJECTED", "2026-12-26T09:30:00+02:00"))
    assert run(sabis(ok([old])).recover(*bill(), raw=SENT_AT)).state == "not_received"


def test_an_invoice_whose_file_does_not_read_is_not_a_match():
    broken = {**_entry(), "dataInvoice": {"eInvoice": "<Invoice", "invoiceUID": "rotta"}}
    assert run(sabis(ok([broken])).recover(*bill())).state == "not_received"


# ── la forma della 0.12, e chi descrive da sé ──────────────────────────────


@pytest.mark.parametrize("given, host", [({}, API), ({"sandbox": False}, "https://api.sabis.nbfc.lt/api")])
def test_the_older_form_still_builds_and_sends(given, host):
    transport = sabis(ok({"invoiceUID": UID}), environment=None, **given)
    assert run(transport.transmit(*bill())).provider_id == UID
    assert _asked(transport) == f"POST {host}/invoices"


def test_in_the_older_form_a_missing_credential_stops_the_first_call():
    """Costruire non rifiuta mai: il problema esce quando la fattura dovrebbe partire."""
    wire = _Wire()
    transport = SabisTransport(TransportConfig(name="sabis", username="ext-system-id", wire=wire))
    with pytest.raises(ProviderError):
        run(transport.transmit(*bill()))
    assert wire.seen == []


def test_an_inbox_written_by_the_caller_is_used():
    """Chi descrive l'elenco da sé in ``extra["inbox"]`` tiene la strada dell'hub configurabile."""
    from einvoice.transport.presets.facts import InboxShape

    transport = sabis(ok({"voci": [{"uid": "1"}]}), extra={"inbox": InboxShape(
        path="/mano", items="voci", id_field="uid", file_path="/mano/{id}")})
    assert [one.provider_id for one in run(transport.list_received(since=NOON - timedelta(days=1))).documents] == ["1"]
    assert "/api/mano" in _asked(transport)


def test_a_credit_note_is_presented_like_an_invoice():
    document = bill(document_type=DocumentType.CREDIT_NOTE, references=[
        DocumentReference("contract", "8-104"), DocumentReference("invoice", "A-2024/123")])
    transport = sabis(ok({"invoiceUID": UID}))
    assert run(transport.transmit(*document)).provider_id == UID
    assert "<CreditNote " in _sent(transport)["eInvoice"]
